"""In-container agent runtime driven by `claude -p` (subscription auth).

This is a third run mode alongside the Codex runtime and the API-key Claude
Code runtime. It reuses every piece of the existing adapter layer unchanged --
the restricted tool executor, the observation bridge, the prompt builders and
the decision protocol -- and swaps only the model transport: instead of the
Agent SDK talking to the Anthropic API with ``ANTHROPIC_API_KEY``, a
long-lived ``claude -p`` process is driven over stream-json and authenticates
from the Claude Code CLI's own subscription credentials.

The result contract written to ``TW_MM_RESULT_FILE`` is identical to the
API-key runtime's, so the host-side episode runner cannot tell the two apart.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from tw_mm_agent.bridge import ObservationBridge, result_for_model
from tw_mm_agent.claude_cli_transport import (
    ClaudeCliError,
    ClaudeCliSession,
    resolve_cli_path,
)
from tw_mm_agent.claude_inputs import observation_content
from tw_mm_agent.claude_media import (
    DEFAULT_MESSAGE_BYTE_BUDGET,
    MEDIA_BYTE_CAP_FIRST_PARTY,
    MEDIA_BYTE_CAP_OTHER,
    MEDIA_ITEM_LIMIT_1M,
    MediaLedger,
    rejection_note,
    stripped_note,
)
from tw_mm_agent.claude_prompts import CLAUDE_CODE_INSTRUCTIONS
from tw_mm_agent.session_store import (
    SessionMirror,
    restore,
    resuming_session,
    session_directory,
)
from tw_mm_agent.cli_executor import RestrictedCliExecutor
from tw_mm_agent.prompts import (
    compose_agent_instructions,
    initial_prompt,
    load_resume_note,
    tool_result_prompt,
    validation_error_prompt,
)
from tw_mm_agent.protocol import (
    AgentDecision,
    DEFAULT_MAX_TURNS,
    budget_exhausted_reason,
    budget_exhausted_status,
    check_unanswered_requests,
    decision_output_schema,
    invalid_response_fields,
    parse_decision,
)


DEFAULT_CONFIG_DIR = "/home/agent/.claude"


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


def _text_content(prompt: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": prompt}]


def _resolve_authentication(config_dir: str) -> str:
    """Return which credential the CLI will use, or fail with a clear reason.

    Failing here rather than letting the CLI fail keeps the diagnosis in the
    agent result file instead of buried in a subprocess's stderr.
    """
    if os.environ.get("ANTHROPIC_BASE_URL") and os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return f"provider_token:{os.environ.get('TW_MM_CLAUDE_PROVIDER') or 'anthropic-compatible'}"
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "oauth_token"
    if (Path(config_dir) / ".credentials.json").is_file():
        return "config_dir_credentials"
    raise RuntimeError(
        "No Claude Code subscription credential is available. Provide "
        "CLAUDE_CODE_OAUTH_TOKEN (create one with `claude setup-token`) or "
        f"mount a logged-in .credentials.json into {config_dir}. This run "
        "mode never falls back to ANTHROPIC_API_KEY."
    )


def _media_item_limit(model_usage: dict[str, Any] | None, current: int) -> int:
    """600 images per request for a native 1M-context model, as the CLI does.

    The CLI reports each model's context window with its usage; until a turn
    has reported one the smaller limit stands.
    """
    for entry in (model_usage or {}).values():
        if isinstance(entry, dict) and (entry.get("contextWindow") or 0) >= 1_000_000:
            return MEDIA_ITEM_LIMIT_1M
    return current


def _decision_from_turn(turn: Any) -> tuple[AgentDecision, str]:
    """Turn one CLI result into a validated decision.

    ``--json-schema`` normally makes ``structured_output`` authoritative; the
    raw result text is parsed as a fallback so a turn that answers in plain
    JSON is still usable. A turn whose answer the CLI reported as an error
    (schema retries exhausted, output-token ceiling) is an invalid decision:
    the model replied, so it costs a turn and is asked again.
    """
    answer_error = getattr(turn, "answer_error", None)
    if answer_error:
        raise ValueError(answer_error)
    if turn.structured_output is not None:
        decision = AgentDecision.model_validate(turn.structured_output)
        return decision, json.dumps(turn.structured_output, ensure_ascii=False)
    raw = turn.result_text or ""
    return parse_decision(raw), raw


def run_claude_cli_agent() -> dict[str, Any]:
    task_id = _required_environment("TW_MM_TASK_ID")
    instruction_path = Path(_required_environment("TW_MM_INSTRUCTION_FILE"))
    result_path = Path(_required_environment("TW_MM_RESULT_FILE"))
    server_url = _required_environment("TW_MM_SERVER")
    model = os.environ.get("TW_MM_CLAUDE_MODEL") or None
    effort = os.environ.get("TW_MM_CLAUDE_EFFORT") or None
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or DEFAULT_CONFIG_DIR
    max_turns = int(os.environ.get("TW_MM_MAX_TURNS", str(DEFAULT_MAX_TURNS)))
    max_steps = int(os.environ.get("TW_MM_MAX_STEPS", "0"))
    # 0 disables either budget; with both off the loop runs until the agent
    # calls finish.
    step_limit = max_steps if max_steps > 0 else None
    turn_timeout = float(os.environ.get("TW_MM_CLAUDE_TURN_TIMEOUT", "7200"))
    video_delivery = os.environ.get("TW_MM_VIDEO_DELIVERY", "frames")
    video_frame_budget = int(os.environ.get("TW_MM_VIDEO_FRAME_BUDGET", "64"))
    artifact_roots = tuple(
        Path(path)
        for path in json.loads(_required_environment("TW_MM_ARTIFACT_ROOTS"))
    )
    trace_path = result_path.parent / "agent_trace.jsonl"
    instruction = instruction_path.read_text(encoding="utf-8")

    auth_source = _resolve_authentication(config_dir)
    cli_path = resolve_cli_path()

    executor = RestrictedCliExecutor(server_url=server_url)
    bridge = ObservationBridge(
        allowed_roots=artifact_roots,
        video_delivery=video_delivery,
        video_frame_budget=video_frame_budget,
    )
    media = MediaLedger(
        # The CLI applies the smaller cap only against the first-party API.
        byte_cap=(
            MEDIA_BYTE_CAP_OTHER
            if os.environ.get("ANTHROPIC_BASE_URL")
            else MEDIA_BYTE_CAP_FIRST_PARTY
        ),
        message_byte_budget=int(
            os.environ.get(
                "TW_MM_CLAUDE_MEDIA_MESSAGE_BYTES", str(DEFAULT_MESSAGE_BYTE_BUDGET)
            )
        ),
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
    if tools_result.get("ok") is not True or not isinstance(available_tools, list):
        raise RuntimeError(
            "TerminalWorld tool catalog request failed: "
            f"{tools_result.get('error', tools_result)}"
        )
    enabled_tool_names = [tool.get("name") for tool in available_tools]
    if not enabled_tool_names or not all(
        isinstance(name, str) and name for name in enabled_tool_names
    ):
        raise RuntimeError("TerminalWorld tool catalog contains invalid names")
    system_prompt = compose_agent_instructions(
        CLAUDE_CODE_INSTRUCTIONS,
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
    _append_jsonl(
        trace_path,
        {
            "event": "claude_cli_start",
            "timestamp": time.time(),
            "cli_path": str(cli_path),
            "auth_source": auth_source,
            "model": model,
        },
    )

    started_at = time.time()
    steps = 0
    turns = 0
    finish_called = False
    session_id: str | None = None
    last_response: str | None = None
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    model_usage: dict[str, Any] | None = None
    note = load_resume_note()
    # A session directory means the conversation is mirrored for a possible
    # resume (session_store). Resuming one continues the saved transcript:
    # the model keeps its whole history and the controller's note is the
    # next thing it reads.
    session_dir = session_directory()
    mirror: SessionMirror | None = None
    step_offset = 0
    resume = session_dir is not None and resuming_session()
    if resume:
        assert session_dir is not None
        manifest, mirror = restore(session_dir, Path(config_dir), provider="claude_cli")
        session_id = str(manifest["conversation_id"])
        step_offset = int(manifest.get("steps") or 0)
        media.load_state(manifest.get("media") or {})
        turn_input: list[dict[str, Any]] = _text_content(note or "")
    else:
        if session_dir is not None:
            session_id = str(uuid.uuid4())
            mirror = SessionMirror(
                session_dir,
                provider="claude_cli",
                conversation_id=session_id,
                home=Path(config_dir),
                pattern="projects/*/*.jsonl",
            )
        turn_input = _text_content(
            initial_prompt(task_id, instruction, available_tools, resume_note=note)
        )

    def _outcome(status: str, error: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": status,
            "finish_called": finish_called,
            "steps": steps,
            "turns": turns,
            "started_at": started_at,
            "finished_at": time.time(),
            "model": model,
            "thread_id": session_id,
            "final_response": last_response,
            "metadata": {
                "trace_path": str(trace_path),
                "claude_session_id": session_id,
                "claude_cli_path": str(cli_path),
                "claude_auth_source": auth_source,
                "transport": "claude_cli_print",
                "effort": effort,
                "total_cost_usd": total_cost_usd,
                "usage": usage,
                "model_usage": model_usage,
            },
        }
        if error is not None:
            payload["error"] = error
        return payload

    # The transport can fail at any turn -- an expired credential, a session
    # or usage limit, a turn timeout. Catching it here rather than in main()
    # keeps the real progress: steps, finish_called, session id, cost and
    # usage are all closed over by _outcome, and would otherwise be replaced
    # by a zeroed placeholder that makes a 36-step episode look like a
    # no-op.
    try:
        with ClaudeCliSession(
            system_prompt=system_prompt,
            json_schema=decision_output_schema(enabled_tool_names),
            model=model,
            effort=effort,
            config_dir=config_dir,
            turn_timeout_seconds=turn_timeout,
            session_id=session_id if mirror is not None else None,
            resume=resume,
        ) as session:
            for turn_index in itertools.count():
                if max_turns and turns >= max_turns:
                    break
                check_unanswered_requests(turn_index, turns)
                turn = session.send(turn_input)
                session_id = turn.session_id or session_id
                total_cost_usd = turn.total_cost_usd
                usage = turn.usage
                model_usage = turn.model_usage
                media.item_limit = _media_item_limit(model_usage, media.item_limit)
                if mirror is not None:
                    mirror.sync({"steps": step_offset + steps, "media": media.state()})
                _append_jsonl(
                    trace_path,
                    {
                        "event": "claude_turn",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "session_id": session_id,
                        "duration_ms": turn.duration_ms,
                        "duration_api_ms": turn.duration_api_ms,
                        "num_turns": turn.num_turns,
                        "total_cost_usd": total_cost_usd,
                        "usage": usage,
                        "model_usage": model_usage,
                    },
                )

                try:
                    decision, last_response = _decision_from_turn(turn)
                    validated_arguments = decision.validated_arguments()
                except (ValueError, TypeError) as exc:
                    turns += 1
                    _append_jsonl(
                        trace_path,
                        {
                            "event": "invalid_decision",
                            "timestamp": time.time(),
                            "turn": turn_index,
                            "error": str(exc),
                            **invalid_response_fields(
                                turn.structured_output
                                if turn.structured_output is not None
                                else turn.result_text
                            ),
                        },
                    )
                    turn_input = _text_content(validation_error_prompt(str(exc)))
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

                if decision.tool == "finish" and result.get("ok") is True:
                    finish_called = True
                    return _outcome("completed")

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
                        },
                    )
                # Claude Code drops images past its per-request media cap
                # without telling the model (claude_media). An observation
                # too large to survive its own request goes out without its
                # images and says why; one that pushes older images out says
                # which steps the model can no longer see.
                image_paths = [a.path for a in observation.image_attachments]
                rejection = media.oversized(image_paths)
                if rejection is not None:
                    observation = dataclasses.replace(
                        observation, image_attachments=()
                    )
                    _append_jsonl(
                        trace_path,
                        {
                            "event": "observation_rejected",
                            "timestamp": time.time(),
                            "turn": turn_index,
                            "step": steps,
                            "tool": decision.tool,
                            **rejection,
                        },
                    )
                prompt = tool_result_prompt(
                    tool_name=decision.tool,
                    result=result_for_model(result, observation.delivery),
                    attached_images=len(observation.image_attachments),
                    delivery=observation.delivery,
                )
                if rejection is not None:
                    prompt += rejection_note(rejection)
                gone = media.record(
                    step_offset + steps,
                    [a.path for a in observation.image_attachments],
                )
                if gone:
                    prompt += stripped_note(gone, media)
                    _append_jsonl(
                        trace_path,
                        {
                            "event": "media_stripped",
                            "timestamp": time.time(),
                            "turn": turn_index,
                            "step": steps,
                            "stripped_steps": gone,
                            "stripped_images_total": len(media.stripped),
                            "images_total": len(media.sizes),
                        },
                    )
                turn_input = observation_content(prompt, observation)
    except Exception as exc:
        detail = str(exc)
        if isinstance(exc, ClaudeCliError):
            detail = f"claude -p transport failure: {detail}"
        error = f"{type(exc).__name__}: {detail}"
        _append_jsonl(
            trace_path,
            {
                "event": "agent_error",
                "timestamp": time.time(),
                "steps": steps,
                "error": error,
            },
        )
        return _outcome("failed", error)

    return _outcome(
        budget_exhausted_status(turns=turns, max_turns=max_turns),
        budget_exhausted_reason(
            steps=steps, max_steps=max_steps, turns=turns, max_turns=max_turns
        ),
    )


def main() -> int:
    result_path_value = os.environ.get("TW_MM_RESULT_FILE")
    if not result_path_value:
        raise RuntimeError("TW_MM_RESULT_FILE is required")
    result_path = Path(result_path_value)
    started_at = time.time()
    try:
        result = run_claude_cli_agent()
    except Exception as exc:
        # Only setup failures reach here -- a missing environment variable, a
        # tool-server preflight that never came up, an unusable credential.
        # Once the session loop starts, run_claude_cli_agent reports its own
        # failures so the step count and usage survive; steps really is 0 in
        # this branch.
        detail = str(exc)
        if isinstance(exc, ClaudeCliError):
            detail = f"claude -p transport failure: {detail}"
        result = {
            "status": "failed",
            "finish_called": False,
            "steps": 0,
            "started_at": started_at,
            "finished_at": time.time(),
            "error": f"{type(exc).__name__}: {detail}",
            "metadata": {"transport": "claude_cli_print"},
        }
    _write_result(result_path, result)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
