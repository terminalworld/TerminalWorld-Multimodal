"""In-container agent runtime for DeepSeek Harness (``dsh``).

This is the DeepSeek sibling of :mod:`tw_mm_agent.codex_runtime`,
:mod:`tw_mm_agent.claude_code_runtime` and
:mod:`tw_mm_agent.antigravity_runtime`. All four drive an official vendor
agent through that vendor's own SDK, keep every built-in tool switched off,
and let the model act only by returning one validated TerminalWorld-MM
decision per turn, which the runtime executes through the restricted tw-mm
CLI.

DeepSeek Harness is reached through the official ``deepseek-harness-sdk``
Python package, which launches the bundled ``dsh`` executable with the
``sdk-minimal`` profile and speaks JSON-RPC to it over stdio::

    with DeepSeekHarness(profile="sdk-minimal", patches=(PATCH,), ...) as harness:
        result = harness.run(content_blocks, session_id=...)

Three properties of that SDK make the shared protocol work unchanged:

* a prompt is a list of content blocks and accepts inline base64 images,
  so screenshots and ordered video frames reach the model exactly as they
  do for the other three runtimes;
* one ``session_id`` reused across ``run()`` calls threads the conversation,
  the harness owning the durable history;
* the profile is composed from plugin rows, and a ``--patch`` overlay can
  disable rows outright. :mod:`tw_mm_agent.deepseek_profile` uses that to
  remove the shell tool and the services it stands on, which is how tool
  containment is enforced here (there is no ``tools=[]`` request field to
  send; the request simply carries no tools).

What the SDK does not offer is a JSON-schema response format. Every turn's
text goes through the shared JSON parser followed by a DeepSeek-only DSML
fallback. Both produce the same validated decision; an unrecoverable reply
is answered with the unchanged shared validation prompt.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import itertools
import json
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from tw_mm_agent.bridge import ObservationBridge, result_for_model
from tw_mm_agent.cli_executor import RestrictedCliExecutor
from tw_mm_agent.deepseek_inputs import observation_content, text_block
from tw_mm_agent.deepseek_protocol import parse_deepseek_decision
from tw_mm_agent.deepseek_profile import (
    DEFAULT_MODEL,
    HARNESS_IMAGES_PER_MESSAGE,
    HARNESS_VERSION,
    model_supports_images,
    render_profile_patch,
)
from tw_mm_agent.deepseek_prompts import DEEPSEEK_INSTRUCTIONS, instructions_with_schema
from tw_mm_agent.grok_media_cap import count_rejection, count_rejection_note
from tw_mm_agent.prompts import (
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
)
from tw_mm_agent.session_store import (
    Locate,
    TreeMirror,
    load_manifest,
    restore_tree,
    resuming_session,
    session_directory,
)


DEFAULT_DSH_HOME = "/home/agent/.dsh"
DEFAULT_WORKSPACE = "/workspace"
PROFILE = "sdk-minimal"
PROVIDER = "deepseek-official"
PATCH_FILENAME = "tw-mm.patch.yml"

# Reasoning efforts the DeepSeek adapter accepts.
EFFORT_LEVELS = frozenset({"off", "low", "high", "max"})

# Tools whose results the runtime turns into image blocks. Kept in step
# with tw_mm.agents.base.PIXEL_CHANNEL_TOOLS; that module is controller
# code and is not shipped in the agent image, so the set is restated here.
PIXEL_OBSERVATION_TOOLS: frozenset[str] = frozenset(
    {"current_shot", "last_k_frames", "view_image", "view_video"}
)

# Turn-end kinds reported by the harness (``turn/end`` ``reason.kind``).
_TURN_COMPLETED = "completed"
_TURN_MAX_TOKENS = "max-tokens"
_TURN_ERROR = "error"
# Failure codes the harness itself retries; a turn that still ends with one
# of these is worth one more attempt from here after a longer pause.
_TRANSIENT_ERROR_CODES = frozenset(
    {"RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT", "EMPTY_RESPONSE", "STREAM_CLOSED"}
)
# The conversation grew past the model's context window. The harness keeps
# the whole history, so this is the agent's budget running out, scored like a
# time-out rather than retried or left without a verdict.
_CONTEXT_ERROR_CODES = frozenset(
    {"CONTEXT_LENGTH", "CONTEXT_LENGTH_EXCEEDED", "CONTEXT_WINDOW_EXCEEDED", "CONTEXT_OVERFLOW"}
)
_CONTEXT_ERROR_MESSAGE = re.compile(
    r"context[ _-]?(length|window)|maximum context|exceed[s]? .{0,40}context|"
    r"too many tokens|prompt is too long|input is too long",
    re.IGNORECASE,
)
# Wall-clock ceiling for one model turn. Session.run() blocks without a
# timeout of its own, so the runtime waits on it from a thread and closes
# the harness if the turn never ends.
_TURN_TIMEOUT_SECONDS = float(os.environ.get("TW_MM_DEEPSEEK_TURN_TIMEOUT", "1800"))
_TURN_RETRY_SECONDS = float(os.environ.get("TW_MM_DEEPSEEK_TURN_RETRY", "1800"))
_TURN_RETRY_BACKOFF_SECONDS = (30.0, 60.0, 120.0, 300.0)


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


class DeepSeekTurnTimeout(RuntimeError):
    """A model turn did not end within the runtime's ceiling."""


@dataclass(frozen=True)
class TurnSummary:
    """What one ``Session.run()`` produced, distilled from its events."""

    final_response: str
    finish_reason: str | None
    error: dict[str, Any] | None
    usage: dict[str, Any] | None
    tool_calls: tuple[str, ...]
    duration_seconds: float
    event_types: tuple[str, ...] = field(default_factory=tuple)
    # The model's thinking as the harness streamed it, in full (empty when
    # the model streamed none).
    thinking_text: str = ""


def sanitize_input_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy of the turn input fit for the trace: text verbatim, images by hash.

    Inline base64 image payloads are replaced by their sha256 and byte size
    so the trace stays small while still identifying exactly which frame the
    model saw (the frames themselves are kept in the run directory).
    """
    sanitized: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "image" and "data" in block:
            copy = {k: v for k, v in block.items() if k != "data"}
            try:
                raw = base64.b64decode(block["data"])
                copy["sha256"] = hashlib.sha256(raw).hexdigest()
                copy["bytes"] = len(raw)
            except Exception:
                copy["sha256"] = None
            sanitized.append(copy)
        else:
            sanitized.append(dict(block))
    return sanitized


def assert_model_can_observe(
    model: str,
    enabled_tools: list[str],
    *,
    vision: bool,
) -> None:
    """Refuse a text-only model when the episode exposes pixel observations.

    The DeepSeek adapter does not reject images for a text-only model; it
    replaces each one with a line of text. A pixels-only episode would then
    run blind without any error, so the pairing is refused up front.
    """
    pixel_tools = sorted(PIXEL_OBSERVATION_TOOLS & set(enabled_tools))
    if pixel_tools and not vision:
        raise RuntimeError(
            f"DeepSeek model {model!r} is text-only but the episode enables "
            f"image observation tools {pixel_tools}. Use a vision model such as "
            "'deepseek-flash', run with --observation text, or set "
            "TW_MM_DEEPSEEK_VISION=true if the model does accept images."
        )


def _resolve_vision(model: str) -> bool:
    override = os.environ.get("TW_MM_DEEPSEEK_VISION", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    return model_supports_images(model)


def _tokened_run_command(token: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Give the restricted CLI its agent token without leaving it in os.environ.

    The harness subprocess inherits this process's environment, so the
    token is removed from it at startup and handed to each ``tw-mm``
    invocation here instead. The harness has no tool that could read its
    environment, but a credential it never receives cannot leak.
    """

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs.pop("env", None) or os.environ)
        env["TW_MM_AGENT_TOKEN"] = token
        return subprocess.run(argv, env=env, **kwargs)

    return run


# Error codes the attachment store raises when it refuses a prompt's image
# batch. The refusal happens before any request is built and commits nothing
# to the session, so the turn can be re-sent without the images.
_IMAGE_BATCH_REJECTION_CODES = frozenset({"TOO_MANY_IMAGES", "IMAGES_TOO_LARGE"})


def is_image_batch_rejection(exc: BaseException) -> bool:
    """True when the harness refused the turn's images rather than the turn.

    Matched structurally rather than by SDK class so the check also works
    where ``deepseek_harness`` is not importable (unit tests, the controller).
    """
    if type(exc).__name__ != "JsonRpcError":
        return False
    data = getattr(exc, "data", None)
    code = data.get("code") if isinstance(data, dict) else None
    if code in _IMAGE_BATCH_REJECTION_CODES:
        return True
    return str(exc).startswith("Image batch exceeds")


def strip_image_blocks(
    blocks: list[dict[str, Any]], *, note: str
) -> list[dict[str, Any]]:
    """Drop every image block (and its label) and append ``note`` as text.

    The tool-result text stays, so the model keeps the call's outcome and
    learns why the frames it asked for are not attached.
    """
    stripped: list[dict[str, Any]] = []
    pending_label: dict[str, Any] | None = None
    for block in blocks:
        if block.get("type") == "image":
            pending_label = None
            continue
        if pending_label is not None:
            stripped.append(pending_label)
        # A text block directly before an image is that image's label.
        pending_label = block
    if pending_label is not None:
        stripped.append(pending_label)
    stripped.append(text_block(note))
    return stripped


def summarize_run(result: Any, *, duration_seconds: float) -> TurnSummary:
    """Distil a ``RunResult`` into the facts the loop and trace need."""
    events = list(getattr(result, "events", None) or [])
    usage: dict[str, Any] | None = None
    tool_calls: list[str] = []
    error: dict[str, Any] | None = None
    thoughts: list[str] = []
    for event in events:
        kind = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "assistant/message":
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "reasoning" and isinstance(block.get("text"), str):
                    thoughts.append(block["text"])
        if kind == "assistant/message" and isinstance(data.get("usage"), dict):
            usage = dict(data["usage"])
        elif kind == "tool/call":
            tool_calls.append(str(data.get("name")))
        elif kind == "turn/end":
            reason = data.get("reason")
            if isinstance(reason, dict) and isinstance(reason.get("error"), dict):
                error = dict(reason["error"])
    return TurnSummary(
        final_response=str(getattr(result, "final_response", "") or ""),
        finish_reason=getattr(result, "finish_reason", None),
        error=error,
        usage=usage,
        tool_calls=tuple(tool_calls),
        duration_seconds=duration_seconds,
        event_types=tuple(str(event.get("type")) for event in events),
        thinking_text="\n\n".join(thoughts),
    )


def turn_failure(summary: TurnSummary) -> str | None:
    """Return why a turn cannot be used, or None when it completed normally.

    A native tool call is refused outright: the profile grants no tools, so
    one appearing means containment failed and the episode must not go on.
    """
    if summary.tool_calls:
        return (
            "DeepSeek Harness executed native tool call(s) "
            f"{list(summary.tool_calls)}, but this run grants no tools. "
            "Refusing to continue."
        )
    if summary.finish_reason == _TURN_COMPLETED:
        return None
    if summary.finish_reason == _TURN_ERROR and summary.error is not None:
        return (
            f"DeepSeek turn failed: {summary.error.get('message')!s} "
            f"(code={summary.error.get('code')!r})"
        )
    return f"DeepSeek turn ended with reason {summary.finish_reason!r}"


def is_transient_failure(summary: TurnSummary) -> bool:
    return (
        summary.finish_reason == _TURN_ERROR
        and summary.error is not None
        and str(summary.error.get("code")) in _TRANSIENT_ERROR_CODES
    )


def is_context_exhausted(summary: TurnSummary) -> bool:
    """True when the turn failed because the history no longer fits the model."""
    if summary.finish_reason != _TURN_ERROR or summary.error is None:
        return False
    if str(summary.error.get("code")) in _CONTEXT_ERROR_CODES:
        return True
    return bool(_CONTEXT_ERROR_MESSAGE.search(str(summary.error.get("message") or "")))


def run_turn_with_timeout(
    session: Any,
    blocks: list[dict[str, Any]],
    *,
    timeout: float,
    on_timeout: Callable[[], None],
) -> Any:
    """Run one turn, failing it if the harness never reports the session idle.

    ``Session.run()`` waits on a notification queue without a deadline. It
    is driven from a worker thread here; if the deadline passes,
    ``on_timeout`` (closing the harness, which fails every waiter) unblocks
    the worker and the turn is reported as timed out.
    """
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["result"] = session.run(blocks)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="dsh-turn", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        on_timeout()
        thread.join(30)
        raise DeepSeekTurnTimeout(
            f"DeepSeek Harness turn exceeded {timeout:.0f} seconds"
        )
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def dsh_session_paths(session_id: str) -> Locate:
    """Where dsh keeps one session under its home, for the session mirror.

    ``sessions/<working-directory slug>/<session id>/session.v<N>.jsonl`` is
    the session's append-only event log (its ``session.lock`` is left behind:
    it belongs to the process that held the session), and
    ``attachments/v1/objects/`` holds the normalized copy of every image the
    log names by content hash. ``Session.resume_session`` rebuilds the
    conversation from these two alone in a fresh home (checked at image
    build); the composed profile, the patch and everything holding the key
    are written afresh and never copied. The working directory is always
    ``/workspace``, so the slug is the same in every episode's container.
    """

    def locate(home: Path) -> list[Path]:
        if not session_id:
            return []
        found = sorted(
            path
            for path in (home / "sessions").glob(f"*/{session_id}/session.v*.jsonl")
            if path.is_file()
        )
        objects = home / "attachments" / "v1" / "objects"
        if objects.is_dir():
            found.append(objects)
        return found

    return locate


def _sdk_version() -> str | None:
    try:
        from importlib import metadata as _metadata

        return _metadata.version("deepseek-harness-sdk")
    except Exception:
        return None


def run_deepseek_agent() -> dict[str, Any]:
    from deepseek_harness import DeepSeekHarness

    # Credentials leave the environment before the harness subprocess, which
    # inherits it, exists. The SDK re-injects the key into that one child.
    api_key = os.environ.pop("DEEPSEEK_API_KEY", "")
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is required")
    base_url = os.environ.pop("DEEPSEEK_BASE_URL", "") or None
    agent_token = os.environ.pop("TW_MM_AGENT_TOKEN", "")
    if not agent_token:
        raise RuntimeError("TW_MM_AGENT_TOKEN is required")

    task_id = _required_environment("TW_MM_TASK_ID")
    instruction_path = Path(_required_environment("TW_MM_INSTRUCTION_FILE"))
    result_path = Path(_required_environment("TW_MM_RESULT_FILE"))
    model = os.environ.get("TW_MM_DEEPSEEK_MODEL") or DEFAULT_MODEL
    effort = os.environ.get("TW_MM_DEEPSEEK_EFFORT") or None
    if effort is not None and effort not in EFFORT_LEVELS:
        raise RuntimeError(
            f"TW_MM_DEEPSEEK_EFFORT must be one of {sorted(EFFORT_LEVELS)}, got {effort!r}"
        )
    max_tokens_value = os.environ.get("TW_MM_DEEPSEEK_MAX_TOKENS", "")
    max_tokens = int(max_tokens_value) if max_tokens_value else None
    dsh_home = Path(os.environ.get("DSH_HOME") or DEFAULT_DSH_HOME)
    workspace = Path(os.environ.get("TW_MM_DEEPSEEK_WORKSPACE") or DEFAULT_WORKSPACE)
    max_turns = int(os.environ.get("TW_MM_MAX_TURNS", str(DEFAULT_MAX_TURNS)))
    max_steps = int(os.environ.get("TW_MM_MAX_STEPS", "0"))
    # 0 disables either budget; with both off the loop runs until the agent
    # calls finish.
    step_limit = max_steps if max_steps > 0 else None
    video_delivery = os.environ.get("TW_MM_VIDEO_DELIVERY", "frames")
    frame_budget_setting = int(os.environ.get("TW_MM_VIDEO_FRAME_BUDGET", "64"))
    # The attachment store refuses a prompt with more images than its own
    # per-message limit, which is left as DeepSeek ships it; one turn carries
    # one observation, so a clip is sampled down to fit it.
    video_frame_budget = min(frame_budget_setting, HARNESS_IMAGES_PER_MESSAGE)
    artifact_roots = tuple(
        Path(path)
        for path in json.loads(_required_environment("TW_MM_ARTIFACT_ROOTS"))
    )
    trace_path = result_path.parent / "agent_trace.jsonl"
    instruction = instruction_path.read_text(encoding="utf-8")

    executor = RestrictedCliExecutor(
        server_url=_required_environment("TW_MM_SERVER"),
        run_command=_tokened_run_command(agent_token),
    )
    bridge = ObservationBridge(
        allowed_roots=artifact_roots,
        video_delivery=video_delivery,
        video_frame_budget=video_frame_budget,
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
    # The SDK cannot enforce the decision schema, so it travels in the system
    # prompt as text; the tool catalogue in the first user prompt carries the
    # per-tool argument schemas as it does for every runtime.
    output_schema = decision_output_schema(enabled_tool_names)
    system_prompt = instructions_with_schema(
        compose_agent_instructions(DEEPSEEK_INSTRUCTIONS, enabled_tool_names),
        output_schema,
    )
    _append_jsonl(
        trace_path,
        {
            "event": "tool_catalog",
            "timestamp": time.time(),
            "tools": enabled_tool_names,
        },
    )

    vision = _resolve_vision(model)
    assert_model_can_observe(model, enabled_tool_names, vision=vision)

    dsh_home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    patch_path = dsh_home / PATCH_FILENAME
    patch_text = render_profile_patch(
        system_prompt=system_prompt,
        model=model,
        vision=vision,
    )
    patch_path.write_text(patch_text, encoding="utf-8")

    # A session directory means the conversation is mirrored for a possible
    # resume (session_store). Resuming one puts the saved session log and
    # its images back under this home before the harness starts, and the
    # harness then reopens that session instead of creating one.
    note = load_resume_note()
    session_dir = session_directory()
    mirror: TreeMirror | None = None
    step_offset = 0
    resumed_session_id: str | None = None
    if session_dir is not None and resuming_session():
        saved = load_manifest(session_dir) or {}
        manifest, mirror = restore_tree(
            session_dir,
            dsh_home,
            provider="deepseek",
            locate=dsh_session_paths(str(saved.get("conversation_id") or "")),
        )
        resumed_session_id = str(manifest["conversation_id"])
        step_offset = int(manifest.get("steps") or 0)

    session_id = resumed_session_id or f"tw-mm-{uuid.uuid4().hex}"
    run_config: dict[str, Any] = {
        "provider": PROVIDER,
        "model": model,
        "vision": vision,
        "reasoning_effort": effort,
        "max_tokens": max_tokens,
        "profile": PROFILE,
        "patch_path": str(patch_path),
        "patch_sha256": hashlib.sha256(patch_text.encode("utf-8")).hexdigest(),
        "dsh_home": str(dsh_home),
        "base_url": base_url,
        "session_id": session_id,
        "turn_timeout_seconds": _TURN_TIMEOUT_SECONDS,
        "turn_retry_seconds": _TURN_RETRY_SECONDS,
        "max_steps": max_steps,
        "video_delivery": video_delivery,
        "video_frame_budget": video_frame_budget,
        "video_frame_budget_setting": frame_budget_setting,
        "images_per_message": HARNESS_IMAGES_PER_MESSAGE,
        "resumed_session": resumed_session_id is not None,
        "system_prompt_sha256": hashlib.sha256(
            system_prompt.encode("utf-8")
        ).hexdigest(),
        "system_prompt": system_prompt,
        "output_schema": output_schema,
        "deepseek_harness_sdk_version": _sdk_version(),
        "deepseek_harness_version_verified": HARNESS_VERSION,
    }
    _append_jsonl(
        trace_path,
        {"event": "config", "timestamp": time.time(), **run_config},
    )

    started_at = time.time()
    steps = 0
    turns = 0
    finish_called = False
    last_response: str | None = None
    usage: dict[str, Any] | None = None
    usage_totals: dict[str, int] = {}
    if resumed_session_id is not None:
        # The model keeps its whole history; the controller's note is the
        # next thing it reads.
        turn_input: list[dict[str, Any]] = [text_block(note or "")]
    else:
        turn_input = [
            text_block(
                initial_prompt(task_id, instruction, available_tools, resume_note=note)
            )
        ]

    def _sync_session() -> None:
        nonlocal mirror
        if session_dir is None:
            return
        if mirror is None:
            mirror = TreeMirror(
                session_dir,
                provider="deepseek",
                conversation_id=session_id,
                home=dsh_home,
                locate=dsh_session_paths(session_id),
            )
        mirror.sync({"steps": step_offset + steps})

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
                "transport": "deepseek_harness_sdk",
                "session_id": session_id,
                "usage": usage,
                "usage_totals": usage_totals,
                "config": {
                    k: v
                    for k, v in run_config.items()
                    if k not in {"system_prompt", "output_schema"}
                },
            },
        }
        if error is not None:
            payload["error"] = error
        return payload

    harness = DeepSeekHarness(
        provider=PROVIDER,
        model=model,
        reasoning_effort=effort,
        max_tokens=max_tokens,
        cwd=str(workspace),
        runtime_cwd=str(workspace),
        profile=PROFILE,
        patches=(str(patch_path),),
        dsh_home=str(dsh_home),
        env={"DSH_HOME": str(dsh_home)},
        api_key=api_key,
        base_url=base_url,
    )

    try:
        harness.start()
        _append_jsonl(
            trace_path,
            {
                "event": "harness_started",
                "timestamp": time.time(),
                "session_id": session_id,
                "resumed_session": resumed_session_id is not None,
            },
        )
        if resumed_session_id is not None:
            # Restores the persisted history without sending anything; a
            # missing or unreadable session raises rather than starting a
            # new one.
            session = harness.resume_session(session_id)
        else:
            session = harness.start_session(session_id)
        retry_deadline: float | None = None
        retry_attempt = 0

        for turn_index in itertools.count():
            if max_turns and turns >= max_turns:
                break
            check_unanswered_requests(turn_index, turns)
            request_input = sanitize_input_blocks(turn_input)
            turn_started = time.time()
            try:
                result = run_turn_with_timeout(
                    session,
                    turn_input,
                    timeout=_TURN_TIMEOUT_SECONDS,
                    on_timeout=harness.close,
                )
            except Exception as exc:
                attached = sum(1 for block in turn_input if block.get("type") == "image")
                if not attached or not is_image_batch_rejection(exc):
                    raise
                # The store refused the images before building a request, so
                # nothing was committed: re-send the same turn without them
                # and tell the model why, the way a rejected tool call is
                # reported. The tool itself already ran and counted.
                error = f"{type(exc).__name__}: {exc}"
                _append_jsonl(
                    trace_path,
                    {
                        "event": "observation_rejected",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "attached_images": attached,
                        "error": error,
                        "input": request_input,
                    },
                )
                turn_input = strip_image_blocks(
                    turn_input,
                    note=(
                        f"The runtime could not attach the {attached} image "
                        f"observation(s) of this turn to the model: {error}. "
                        "The tool call itself completed as reported above. "
                        "Request fewer frames (a shorter start_time/end_time "
                        "range or a lower frame_fps), or use another "
                        "observation tool."
                    ),
                )
                continue
            summary = summarize_run(
                result,
                duration_seconds=time.time() - turn_started,
            )
            _sync_session()
            last_response = summary.final_response
            if summary.usage is not None:
                usage = summary.usage
                for key, value in summary.usage.items():
                    if isinstance(value, int) and not isinstance(value, bool):
                        usage_totals[key] = usage_totals.get(key, 0) + value
            _append_jsonl(
                trace_path,
                {
                    "event": "deepseek_turn",
                    "timestamp": time.time(),
                    "turn": turn_index,
                    "session_id": session_id,
                    "input": request_input,
                    "output_text": summary.final_response,
                    "thinking_text": summary.thinking_text,
                    "finish_reason": summary.finish_reason,
                    "error": summary.error,
                    "usage": summary.usage,
                    "duration_seconds": summary.duration_seconds,
                    # Any native tool call means the profile patch failed to
                    # seal the harness; kept in the trace so reviewers can
                    # audit it, and refused below.
                    "tool_calls": list(summary.tool_calls),
                    "event_types": list(summary.event_types),
                },
            )

            if summary.finish_reason == _TURN_MAX_TOKENS and not summary.tool_calls:
                # The reply was cut off at the output-token ceiling; a
                # decision object never needs that many tokens, so ask again
                # rather than fail the run.
                turns += 1
                _append_jsonl(
                    trace_path,
                    {
                        "event": "invalid_decision",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "error": "response truncated at the output-token limit",
                        **invalid_response_fields(summary.final_response),
                    },
                )
                turn_input = [
                    text_block(
                        validation_error_prompt(
                            "the reply was cut off at the output-token limit; "
                            "answer with the JSON object only"
                        )
                    )
                ]
                continue

            failure = turn_failure(summary)
            if failure is not None:
                if is_context_exhausted(summary):
                    return _outcome("context_exhausted", failure)
                if is_transient_failure(summary):
                    now = time.time()
                    if retry_deadline is None:
                        retry_deadline = now + _TURN_RETRY_SECONDS
                    if now < retry_deadline:
                        delay = _TURN_RETRY_BACKOFF_SECONDS[
                            min(retry_attempt, len(_TURN_RETRY_BACKOFF_SECONDS) - 1)
                        ]
                        retry_attempt += 1
                        _append_jsonl(
                            trace_path,
                            {
                                "event": "turn_retry",
                                "timestamp": now,
                                "turn": turn_index,
                                "attempt": retry_attempt,
                                "delay_seconds": delay,
                                "error": failure[:500],
                            },
                        )
                        time.sleep(delay)
                        # The failed turn committed no assistant message but
                        # did record the prompt, so the retry only nudges.
                        turn_input = [text_block(validation_error_prompt(
                            "the previous model request failed before an "
                            "answer was produced"
                        ))]
                        continue
                return _outcome("failed", failure)
            retry_deadline = None
            retry_attempt = 0

            try:
                parsed = parse_deepseek_decision(summary.final_response)
                decision = parsed.decision
                validated_arguments = decision.validated_arguments()
            except Exception as exc:
                turns += 1
                _append_jsonl(
                    trace_path,
                    {
                        "event": "invalid_decision",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "error": str(exc),
                        **invalid_response_fields(summary.final_response),
                    },
                )
                turn_input = [text_block(validation_error_prompt(str(exc)))]
                continue

            if parsed.source == "dsml":
                _append_jsonl(
                    trace_path,
                    {
                        "event": "decision_recovered",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "source": parsed.source,
                        "repairs": list(parsed.repairs),
                        "additional_calls_ignored": parsed.additional_calls_ignored,
                        "tool": decision.tool,
                        "arguments": validated_arguments,
                    },
                )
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
            # The attachment store refuses a prompt with more images than its
            # per-message limit (last_k_frames with a large k, say): such an
            # observation goes out without its images and says why, as it does
            # for every agent whose harness has a per-message limit.
            count_refused = count_rejection(
                [attachment.path for attachment in observation.image_attachments],
                HARNESS_IMAGES_PER_MESSAGE,
            )
            if count_refused is not None:
                observation = dataclasses.replace(observation, image_attachments=())
                _append_jsonl(
                    trace_path,
                    {
                        "event": "observation_rejected",
                        "timestamp": time.time(),
                        "turn": turn_index,
                        "step": steps,
                        "tool": decision.tool,
                        **count_refused,
                    },
                )
            prompt = tool_result_prompt(
                tool_name=decision.tool,
                result=result_for_model(result, observation.delivery),
                attached_images=len(observation.image_attachments),
                delivery=observation.delivery,
            )
            if count_refused is not None:
                prompt += count_rejection_note(count_refused)
            turn_input = observation_content(prompt, observation)
    except Exception as exc:
        # The transport can fail at any turn -- an expired key, a hung turn,
        # a runtime crash. Reporting here rather than in main() keeps the
        # real progress (steps, session id, usage) in the result.
        error = f"{type(exc).__name__}: {exc}"
        _append_jsonl(
            trace_path,
            {
                "event": "agent_error",
                "timestamp": time.time(),
                "steps": steps,
                "turns": turns,
                "error": error,
            },
        )
        return _outcome("failed", error)
    finally:
        try:
            harness.close()
        except Exception:
            pass
        # dsh appends the end of a turn to its log a moment after the turn
        # returns, and closing flushes it; this catches what the last sync
        # missed, including a turn the episode's end cut short.
        try:
            _sync_session()
        except OSError:
            pass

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
        result = run_deepseek_agent()
    except Exception as exc:
        # Only setup failures reach here -- a missing environment variable, a
        # tool-server preflight that never came up, a text-only model paired
        # with pixel tools. Once the loop starts, run_deepseek_agent reports
        # its own failures so the step count and usage survive.
        result = {
            "status": "failed",
            "finish_called": False,
            "steps": 0,
            "started_at": started_at,
            "finished_at": time.time(),
            "error": f"{type(exc).__name__}: {exc}",
            # Keep the trace reachable so the controller copies it even for
            # a failed episode; it is the record of what went wrong.
            "metadata": {
                "trace_path": str(result_path.parent / "agent_trace.jsonl"),
                "transport": "deepseek_harness_sdk",
            },
        }
    _write_result(result_path, result)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
