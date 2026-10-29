from __future__ import annotations

import itertools
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from tw_mm_agent.bridge import ObservationBridge, result_for_model
from tw_mm_agent.cli_executor import RestrictedCliExecutor
from tw_mm_agent.prompts import (
    CODEX_RUNTIME_CONFIG,
    DEVELOPER_INSTRUCTIONS,
    compose_agent_instructions,
    initial_prompt,
    load_resume_note,
    tool_result_prompt,
    validation_error_prompt,
)
from tw_mm_agent.protocol import (
    DEFAULT_MAX_TURNS,
    budget_exhausted_reason,
    budget_exhausted_status,
    check_unanswered_requests,
    decision_output_schema,
    invalid_response_fields,
    parse_decision,
)
from tw_mm_agent.session_store import (
    SessionMirror,
    restore,
    resuming_session,
    session_directory,
)


def _required_environment(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")


def _write_result(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


TraceRecorder = Callable[[dict[str, Any]], None]

# When the controller dies, its tool server goes with it and every action
# fails with a transport error. Without a bound the agent would keep acting
# until the step budget runs out -- spending model usage on nothing (twice
# observed: ~350 and ~450 dead steps). A single transport error can be a slow
# tool timing out, so only a run of them ends the episode.
MAX_CONSECUTIVE_TRANSPORT_ERRORS = 5

# A model turn can fail for reasons that have nothing to do with the episode:
# the model is at capacity, the backend is overloaded or a 5xx came back. One
# such failure used to end the whole episode (observed: "Selected model is at
# capacity" after 185 good steps). Those are retried with backoff; anything
# about quota, credentials, the context window or policy is not, because
# waiting cannot fix it and the plan guard owns the quota decision. A 429
# the codex CLI gave up on ("exceeded retry limit, last status: 429 Too Many
# Requests") is a short-term rate limit -- observed with the weekly plan at
# 39% -- and the plan guard re-checks the quota before every retry.
TRANSIENT_TURN_RETRY_DELAYS = (30.0, 60.0, 120.0, 240.0, 300.0)
TRANSIENT_TURN_MARKERS = (
    "at capacity",
    "overloaded",
    "server is busy",
    "temporarily unavailable",
    "try again later",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "stream disconnected",
    "connection reset",
    "too many requests",
)
PERMANENT_TURN_MARKERS = (
    "usage limit",
    "quota",
    "credit",
    "unauthorized",
    "context window",
    "context_length",
    "policy",
)
# The backend's bare 400 body, passed through verbatim by the codex CLI (also
# for remote compaction). Seen on image-heavy science episodes (2026-10-21)
# with no threshold that explains it, so it gets one unchanged retry; a turn
# that fails twice ends the episode as before.
BAD_REQUEST_MARKER = '{"detail":"Bad Request"}'
_sleep = time.sleep


def is_bad_request_turn_error(exc: BaseException) -> bool:
    return BAD_REQUEST_MARKER in str(exc)


def turn_input_stats(turn_input: Any) -> dict[str, int]:
    """Images and image bytes in a pending turn, for failure diagnostics."""
    images = 0
    image_bytes = 0
    for item in turn_input if isinstance(turn_input, list) else ():
        path = getattr(item, "path", None)
        if path is None:
            continue
        images += 1
        try:
            image_bytes += Path(path).stat().st_size
        except OSError:
            pass
    return {"images": images, "image_bytes": image_bytes}


def is_transient_turn_error(exc: BaseException) -> bool:
    """Whether a failed model turn is worth retrying unchanged."""
    message = str(exc).lower()
    if any(marker in message for marker in PERMANENT_TURN_MARKERS):
        return False
    try:
        from openai_codex.errors import is_retryable_error
    except ImportError:  # SDK absent (unit tests): fall back to the message
        is_retryable_error = None
    if is_retryable_error is not None and is_retryable_error(exc):
        return True
    return any(marker in message for marker in TRANSIENT_TURN_MARKERS)


class CodexEpisodeHooks:
    """How one Codex episode authenticates, and what it checks per turn.

    The API-key runtime only logs in. The ChatGPT-plan runtime
    (``codex_cli_runtime``) also proves the plan before every turn.
    """

    def authenticate(self, codex: Any, record: TraceRecorder) -> None:
        raise NotImplementedError

    def before_turn(
        self,
        codex: Any,
        turn_index: int,
        record: TraceRecorder,
    ) -> str | None:
        """Return why the episode must stop before this turn, or ``None``."""
        del codex, turn_index, record
        return None

    def turn_options(self) -> dict[str, Any]:
        """Extra ``Thread.run`` keyword arguments for every turn."""
        return {}

    def metadata(self) -> dict[str, Any]:
        return {}


class _ApiKeyHooks(CodexEpisodeHooks):
    def __init__(self, api_key: str, effort: str | None = None) -> None:
        from tw_mm_agent.codex_cli_runtime import validate_effort

        self._api_key = api_key
        self.effort = validate_effort(effort)

    def authenticate(self, codex: Any, record: TraceRecorder) -> None:
        codex.login_api_key(self._api_key)
        record(
            {
                "event": "codex_auth",
                "timestamp": time.time(),
                "auth": "api-key",
                "effort": self.effort,
            }
        )

    def turn_options(self) -> dict[str, Any]:
        # Sent with every turn; None leaves the model's default in place.
        return {"effort": self.effort} if self.effort else {}

    def metadata(self) -> dict[str, Any]:
        return {"codex_auth": "api-key", "codex_effort": self.effort}


def _ints(raw: Any) -> dict[str, int]:
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        raw = vars(raw) if raw is not None else {}
    return {k: v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


def _usage_dict(usage: Any) -> dict[str, Any] | None:
    """Token usage of one turn as a plain dict of integers.

    The SDK's ThreadTokenUsage carries ``last`` (this turn) and ``total`` (the
    thread so far) breakdowns of input, cached input, output and reasoning
    tokens; the per-turn record is ``last``, with the thread total and the
    model's context window kept alongside.
    """
    if usage is None:
        return None
    raw = usage.model_dump() if hasattr(usage, "model_dump") else usage
    if not isinstance(raw, dict):
        return _ints(raw) or None
    last = _ints(raw.get("last")) if raw.get("last") is not None else {}
    total = _ints(raw.get("total")) if raw.get("total") is not None else {}
    if not last and not total:
        return _ints(raw) or None
    out: dict[str, Any] = dict(last)
    out["thread_total_tokens"] = total.get("total_tokens")
    out["model_context_window"] = raw.get("model_context_window")
    return out


def build_hooks() -> CodexEpisodeHooks:
    """The hooks for the ``codex`` adapter's login (``TW_MM_CODEX_AUTH``).

    ``chatgpt`` is the same plan-guarded login ``codex_cli`` runs under (the
    plan is proven and its usage checked before every turn); ``api-key`` logs
    in with ``OPENAI_API_KEY``. Either way the reasoning effort comes from
    ``TW_MM_CODEX_EFFORT`` and is recorded as ``codex_effort``.
    """
    auth_mode = os.environ.pop("TW_MM_CODEX_AUTH", "api-key")
    if auth_mode == "chatgpt":
        from tw_mm_agent.codex_cli_runtime import build_hooks as build_plan_hooks

        return build_plan_hooks()
    if auth_mode != "api-key":
        raise RuntimeError(f"Unknown TW_MM_CODEX_AUTH {auth_mode!r}")
    api_key = os.environ.pop("OPENAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required")
    return _ApiKeyHooks(api_key, effort=os.environ.get("TW_MM_CODEX_EFFORT") or None)


def run_codex_agent() -> dict[str, Any]:
    return run_codex_episode(build_hooks())


def run_codex_episode(hooks: CodexEpisodeHooks) -> dict[str, Any]:
    from openai_codex import ApprovalMode, Codex, LocalImageInput, Sandbox, TextInput

    task_id = _required_environment("TW_MM_TASK_ID")
    instruction_path = Path(_required_environment("TW_MM_INSTRUCTION_FILE"))
    result_path = Path(_required_environment("TW_MM_RESULT_FILE"))
    model = os.environ.get("TW_MM_CODEX_MODEL") or None
    max_turns = int(os.environ.get("TW_MM_MAX_TURNS", str(DEFAULT_MAX_TURNS)))
    max_steps = int(os.environ.get("TW_MM_MAX_STEPS", "0"))
    # 0 disables either budget; with both off the loop runs until the agent
    # calls finish.
    step_limit = max_steps if max_steps > 0 else None
    video_delivery = os.environ.get("TW_MM_VIDEO_DELIVERY", "frames")
    video_frame_budget = int(
        os.environ.get("TW_MM_VIDEO_FRAME_BUDGET", "64")
    )
    scaled_frame_format = os.environ.get("TW_MM_SCALED_FRAME_FORMAT", "png")
    artifact_roots = tuple(
        Path(path)
        for path in json.loads(_required_environment("TW_MM_ARTIFACT_ROOTS"))
    )
    trace_path = result_path.parent / "agent_trace.jsonl"
    instruction = instruction_path.read_text(encoding="utf-8")

    executor = RestrictedCliExecutor(
        server_url=_required_environment("TW_MM_SERVER"),
    )
    bridge = ObservationBridge(
        allowed_roots=artifact_roots,
        video_delivery=video_delivery,
        video_frame_budget=video_frame_budget,
        scaled_frame_format=scaled_frame_format,
    )

    health = executor.health()
    _append_jsonl(
        trace_path,
        {
            "event": "tool_server_health",
            "timestamp": time.time(),
            "server_url": executor.server_url,
            "result": health,
        },
    )
    if health.get("ok") is not True:
        raise RuntimeError(
            "TerminalWorld tool server preflight failed: "
            f"{health.get('error', health)}"
        )

    tools_result = executor.tools()
    available_tools = tools_result.get("tools")
    if tools_result.get("ok") is not True or not isinstance(
        available_tools,
        list,
    ):
        raise RuntimeError(
            "TerminalWorld tool catalog request failed: "
            f"{tools_result.get('error', tools_result)}"
        )
    enabled_tool_names = [tool.get("name") for tool in available_tools]
    if not enabled_tool_names or not all(
        isinstance(name, str) and name
        for name in enabled_tool_names
    ):
        raise RuntimeError("TerminalWorld tool catalog contains invalid names")
    developer_instructions = compose_agent_instructions(
        DEVELOPER_INSTRUCTIONS,
        enabled_tool_names,
    )
    _append_jsonl(
        trace_path,
        {
            "event": "tool_catalog",
            "timestamp": time.time(),
            "tools": enabled_tool_names,
        },
    )

    started_at = time.time()
    steps = 0
    turns = 0
    finish_called = False
    thread_id: str | None = None
    last_response: str | None = None
    consecutive_transport_errors = 0
    # Token usage per turn: ``usage`` is the last turn, ``usage_totals`` the
    # episode sum. A subscription has no per-token price, so these and the
    # plan usage the hooks record are the cost record of a run.
    usage_totals: dict[str, int] = {}
    last_usage: dict[str, Any] | None = None

    def record(payload: dict[str, Any]) -> None:
        _append_jsonl(trace_path, payload)

    def metadata() -> dict[str, Any]:
        return {
            "trace_path": str(trace_path),
            "usage": last_usage,
            "usage_totals": usage_totals,
            **hooks.metadata(),
        }

    with Codex() as codex:
        hooks.authenticate(codex, record)
        thread_kwargs: dict[str, Any] = {
            # Never escalate out of the read-only sandbox; the SDK default
            # would hand escalations to an auto-reviewer instead.
            "approval_mode": ApprovalMode.deny_all,
            "cwd": "/workspace",
            "config": CODEX_RUNTIME_CONFIG,
            "developer_instructions": developer_instructions,
            "sandbox": Sandbox.read_only,
        }
        if model:
            thread_kwargs["model"] = model
        # A session directory means the conversation is mirrored for a
        # possible resume (session_store), so the thread must keep its
        # rollout (in the tmpfs Codex home). Resuming one continues the saved
        # rollout: the model keeps its whole history, images included, and
        # the controller's note is the next thing it reads.
        note = load_resume_note()
        session_dir = session_directory()
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        mirror: SessionMirror | None = None
        step_offset = 0
        turn_input: Any
        if session_dir is not None and resuming_session():
            manifest, mirror = restore(session_dir, codex_home, provider="codex")
            step_offset = int(manifest.get("steps") or 0)
            thread = codex.thread_resume(str(manifest["conversation_id"]), **thread_kwargs)
            turn_input = note or ""
        else:
            thread = codex.thread_start(ephemeral=session_dir is None, **thread_kwargs)
            turn_input = initial_prompt(
                task_id, instruction, available_tools, resume_note=note
            )
        thread_id = getattr(thread, "id", None)
        if mirror is None and session_dir is not None and thread_id:
            mirror = SessionMirror(
                session_dir,
                provider="codex",
                conversation_id=str(thread_id),
                home=codex_home,
                pattern="sessions/**/*.jsonl",
            )

        for turn_index in itertools.count():
            if max_turns and turns >= max_turns:
                break
            check_unanswered_requests(turn_index, turns)
            stop_reason = hooks.before_turn(codex, turn_index, record)
            if stop_reason is not None:
                return {
                    "status": "failed",
                    "finish_called": False,
                    "steps": steps,
                    "turns": turns,
                    "started_at": started_at,
                    "finished_at": time.time(),
                    "model": model,
                    "thread_id": thread_id,
                    "final_response": last_response,
                    "error": stop_reason,
                    "metadata": metadata(),
                }
            turn = None
            for attempt, delay in enumerate((*TRANSIENT_TURN_RETRY_DELAYS, None)):
                # Timed per attempt: a retry's back-off is not model latency.
                turn_started = time.time()
                try:
                    turn = thread.run(
                        turn_input,
                        output_schema=decision_output_schema(enabled_tool_names),
                        sandbox=Sandbox.read_only,
                        **hooks.turn_options(),
                    )
                    break
                except Exception as exc:
                    transient = is_transient_turn_error(exc)
                    retry_once = (
                        not transient
                        and attempt == 0
                        and is_bad_request_turn_error(exc)
                    )
                    retrying = transient or retry_once
                    record(
                        {
                            "event": "turn_error",
                            "timestamp": time.time(),
                            "turn": turn_index,
                            "attempt": attempt + 1,
                            "error": f"{type(exc).__name__}: {exc}",
                            "transient": transient,
                            "retry_once": retry_once,
                            "retry_in_seconds": delay if retrying else None,
                            "pending_input": turn_input_stats(turn_input),
                            "previous_turn_usage": last_usage,
                        }
                    )
                    if not retrying or delay is None:
                        retried = f" after {attempt} retries" if attempt else ""
                        return {
                            "status": "failed",
                            "finish_called": False,
                            "steps": steps,
                            "turns": turns,
                            "started_at": started_at,
                            "finished_at": time.time(),
                            "model": model,
                            "thread_id": thread_id,
                            "final_response": last_response,
                            "error": f"{type(exc).__name__}: {exc}{retried}",
                            "metadata": metadata(),
                        }
                    _sleep(delay)
                    # A retry is a new model request: it has to clear the
                    # same pre-turn checks (the plan guard) as any turn.
                    stop_reason = hooks.before_turn(codex, turn_index, record)
                    if stop_reason is not None:
                        return {
                            "status": "failed",
                            "finish_called": False,
                            "steps": steps,
                            "turns": turns,
                            "started_at": started_at,
                            "finished_at": time.time(),
                            "model": model,
                            "thread_id": thread_id,
                            "final_response": last_response,
                            "error": stop_reason,
                            "metadata": metadata(),
                        }
            last_response = turn.final_response
            last_usage = _usage_dict(getattr(turn, "usage", None))
            if last_usage:
                for key, value in last_usage.items():
                    if key in ("thread_total_tokens", "model_context_window") or not isinstance(value, int):
                        continue
                    usage_totals[key] = usage_totals.get(key, 0) + value
            record(
                {
                    "event": "codex_turn",
                    "timestamp": time.time(),
                    "turn": turn_index,
                    "duration_seconds": time.time() - turn_started,
                    "usage": last_usage,
                    "output_chars": len(last_response or ""),
                },
            )
            if mirror is not None:
                mirror.sync({"steps": step_offset + steps})
            try:
                decision = parse_decision(last_response)
                validated_arguments = decision.validated_arguments()
            except Exception as exc:
                turns += 1
                _append_jsonl(
                    trace_path,
                    {
                        "event": "invalid_decision",
                        "turn": turn_index,
                        "error": str(exc),
                        **invalid_response_fields(last_response),
                    },
                )
                turn_input = validation_error_prompt(str(exc))
                continue

            result = executor.execute(decision)
            steps += 1
            turns += 1
            _append_jsonl(
                trace_path,
                {
                    "event": "tool_call",
                    "timestamp": time.time(),
                    "turn": turn_index,
                    "step": steps,
                    "tool": decision.tool,
                    "reason": decision.reason,
                    "arguments": validated_arguments,
                    "result": result,
                    "ok": result.get("ok"),
                },
            )

            if result.get("error_type") == "transport_error":
                consecutive_transport_errors += 1
            else:
                consecutive_transport_errors = 0
            if consecutive_transport_errors >= MAX_CONSECUTIVE_TRANSPORT_ERRORS:
                return {
                    "status": "failed",
                    "finish_called": False,
                    "steps": steps,
                    "turns": turns,
                    "started_at": started_at,
                    "finished_at": time.time(),
                    "model": model,
                    "thread_id": thread_id,
                    "final_response": last_response,
                    "error": (
                        "TerminalWorld tool server unreachable: "
                        f"{consecutive_transport_errors} consecutive transport "
                        f"errors (last: {result.get('error')}). Stopped instead "
                        "of spending the remaining step budget."
                    ),
                    "metadata": metadata(),
                }

            if decision.tool == "finish" and result.get("ok") is True:
                finish_called = True
                return {
                    "status": "completed",
                    "finish_called": True,
                    "steps": steps,
                    "turns": turns,
                    "started_at": started_at,
                    "finished_at": time.time(),
                    "model": model,
                    "thread_id": thread_id,
                    "final_response": last_response,
                    "metadata": metadata(),
                }

            if step_limit is not None and steps >= step_limit:
                break

            observation = bridge.from_tool_result(result)
            if observation.delivery is not None:
                _append_jsonl(
                    trace_path,
                    {
                        "event": "observation_delivery",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "step": steps,
                        "tool": decision.tool,
                        "delivery": observation.delivery,
                        # Trace only: the delivery note itself reaches the
                        # model, so the encoding is recorded beside it.
                        "frame_formats": sorted(
                            {
                                attachment.path.suffix.lstrip(".")
                                for attachment in observation.image_attachments
                            }
                        ),
                    },
                )
            prompt = tool_result_prompt(
                tool_name=decision.tool,
                result=result_for_model(result, observation.delivery),
                attached_images=len(observation.image_attachments),
                delivery=observation.delivery,
            )
            turn_input = [TextInput(text=prompt)]
            for attachment in observation.image_attachments:
                if attachment.timestamp_seconds is not None:
                    source_time = attachment.source_timestamp_seconds
                    source_note = (
                        f", source t={source_time:.6f}s"
                        if source_time is not None
                        else ""
                    )
                    turn_input.append(
                        TextInput(
                            text=(
                                f"Ordered video frame {attachment.label}: "
                                f"clip t={attachment.timestamp_seconds:.6f}s"
                                f"{source_note}."
                            )
                        )
                    )
                turn_input.append(LocalImageInput(path=str(attachment.path)))

    return {
        "status": budget_exhausted_status(turns=turns, max_turns=max_turns),
        "finish_called": finish_called,
        "steps": steps,
        "turns": turns,
        "started_at": started_at,
        "finished_at": time.time(),
        "model": model,
        "thread_id": thread_id,
        "final_response": last_response,
        "error": budget_exhausted_reason(
            steps=steps, max_steps=max_steps, turns=turns, max_turns=max_turns
        ),
        "metadata": metadata(),
    }


def run_and_write_result(
    run: Callable[[], dict[str, Any]],
    metadata: Callable[[], dict[str, Any]] | None = None,
) -> int:
    result_path_value = os.environ.get("TW_MM_RESULT_FILE")
    if not result_path_value:
        raise RuntimeError("TW_MM_RESULT_FILE is required")
    result_path = Path(result_path_value)
    try:
        result = run()
    except Exception as exc:
        result = {
            "status": "failed",
            "finish_called": False,
            "steps": 0,
            "started_at": time.time(),
            "finished_at": time.time(),
            "error": f"{type(exc).__name__}: {exc}",
            # What the run had established before failing (e.g. the plan).
            "metadata": metadata() if metadata is not None else {},
        }
    _write_result(result_path, result)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "completed" else 1


def main() -> int:
    built: list[CodexEpisodeHooks] = []

    def run() -> dict[str, Any]:
        built.append(build_hooks())
        return run_codex_episode(built[0])

    # A failure after authentication still reports the login and effort.
    return run_and_write_result(
        run,
        metadata=lambda: built[0].metadata() if built else {},
    )


if __name__ == "__main__":
    raise SystemExit(main())
