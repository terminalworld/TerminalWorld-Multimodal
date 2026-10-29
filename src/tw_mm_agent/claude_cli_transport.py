"""Drive the Claude Code CLI in `claude -p` headless mode.

This is the transport half of the subscription-authenticated agent runtime.
It exists so an episode can be driven by a logged-in Claude Code CLI instead
of an Anthropic API key, without changing the API-key runtime that already
ships in :mod:`tw_mm_agent.claude_code_runtime`.

One `claude -p` process is kept alive for the whole episode and spoken to in
stream-json on both directions:

* ``--input-format stream-json`` is what lets an observation carry image
  content blocks. The plain ``-p "<text>"`` form is text-only, which would
  make a visual benchmark unusable.
* ``--output-format stream-json`` reports one ``result`` message per turn,
  carrying ``structured_output`` when ``--json-schema`` is supplied. That is
  the same validated decision object the Agent SDK exposes as
  ``ResultMessage.structured_output``, so both runtimes share
  :mod:`tw_mm_agent.protocol` unchanged.
* Keeping a single process alive preserves conversation state across turns,
  the way ``ClaudeSDKClient`` does; every turn reports the same session id.

Authentication is deliberately not handled here. The CLI resolves it from
``CLAUDE_CODE_OAUTH_TOKEN`` or from the credentials in ``CLAUDE_CONFIG_DIR``,
and this module simply never puts ``ANTHROPIC_API_KEY`` in the child
environment.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from typing import Any


DEFAULT_TURN_TIMEOUT_SECONDS = 7200.0
DEFAULT_EXIT_TIMEOUT_SECONDS = 20.0
_STDERR_TAIL_LINES = 40

# Built-in tools are disabled wholesale rather than denied one at a time: the
# agent's only legal action is a TerminalWorld tool call, which the runtime
# performs itself through the restricted CLI.
_NO_BUILTIN_TOOLS = ""


def _summarise_types(types: list[str]) -> str:
    """Collapse a message-type sequence into ``type x count`` pairs."""
    if not types:
        return "none"
    counts: dict[str, int] = {}
    for name in types:
        counts[name] = counts.get(name, 0) + 1
    return ", ".join(f"{name} x{count}" for name, count in counts.items())


class ClaudeCliError(RuntimeError):
    """The `claude -p` subprocess failed or produced an unusable turn."""


# Result errors that are the model's own answer going wrong, not the request
# failing: the model replied, but outside the decision schema until the CLI
# stopped retrying, or past the output-token ceiling. The turn happened and
# the session can take the next message, so they come back as a turn with
# ``answer_error`` set instead of ending the session.
_MODEL_ANSWER_ERRORS = (
    "error_max_structured_output_retries",
    "output token maximum",
)


@dataclass(frozen=True)
class ClaudeCliTurn:
    """One completed `claude -p` turn, as reported by its result message."""

    structured_output: dict[str, Any] | None
    result_text: str | None
    session_id: str | None
    subtype: str | None = None
    duration_ms: int | None = None
    duration_api_ms: int | None = None
    num_turns: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    model_usage: dict[str, Any] | None = None
    message_types: tuple[str, ...] = field(default_factory=tuple)
    answer_error: str | None = None


def resolve_cli_path(explicit: str | Path | None = None) -> Path:
    """Locate the Claude Code CLI binary.

    The agent image installs ``claude-agent-sdk``, whose wheel ships a native
    CLI at ``claude_agent_sdk/_bundled/claude``. Preferring that binary keeps
    the API-key runtime and this one on exactly the same CLI build, and means
    the image needs no Node.js or npm install.
    """
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    from_env = os.environ.get("TW_MM_CLAUDE_CLI", "")
    if from_env:
        candidates.append(Path(from_env))

    spec = find_spec("claude_agent_sdk")
    if spec is not None and spec.origin:
        candidates.append(Path(spec.origin).parent / "_bundled" / "claude")

    on_path = shutil.which("claude")
    if on_path:
        candidates.append(Path(on_path))

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate

    checked = ", ".join(str(path) for path in candidates) or "<none>"
    raise ClaudeCliError(
        "Could not find an executable Claude Code CLI. Checked: " f"{checked}"
    )


# Effort levels the Claude Code CLI accepts for --effort.
EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})


def build_command(
    *,
    cli_path: Path,
    system_prompt: str,
    json_schema: dict[str, Any],
    model: str | None = None,
    effort: str | None = None,
    session_id: str | None = None,
    resume: bool = False,
) -> list[str]:
    """Build the locked-down `claude -p` command line.

    With ``session_id`` the CLI keeps its transcript (in the container's
    tmpfs config directory) under that id so the runtime can mirror it for a
    resumed episode; ``resume`` continues that transcript instead of starting
    one. Without it nothing is written.

    ``--verbose`` is required by the CLI whenever ``--print`` is combined with
    ``--output-format stream-json``.
    """
    command = [
        str(cli_path),
        "--print",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--json-schema",
        json.dumps(json_schema),
        "--system-prompt",
        system_prompt,
        # Lockdown: no built-in tools, no MCP servers, no settings files and
        # no skills. Session files are written only with a session id, and
        # only into the container's tmpfs (see below).
        "--tools",
        _NO_BUILTIN_TOOLS,
        "--permission-mode",
        "dontAsk",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--disable-slash-commands",
    ]
    if session_id is None:
        command.append("--no-session-persistence")
    elif resume:
        command.extend(["--resume", session_id])
    else:
        command.extend(["--session-id", session_id])
    if model:
        command.extend(["--model", model])
    if effort:
        if effort not in EFFORT_LEVELS:
            raise ValueError(
                f"effort must be one of {sorted(EFFORT_LEVELS)}, got {effort!r}"
            )
        command.extend(["--effort", effort])
    return command


def child_environment(
    *,
    config_dir: str,
    oauth_token: str | None = None,
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build the CLI's environment.

    ``ANTHROPIC_API_KEY`` is stripped rather than merely left unset: this run
    mode exists precisely to bill a subscription, and a stray key inherited
    from the container environment would silently switch billing back.
    """
    source = dict(os.environ if base is None else base)
    source.pop("ANTHROPIC_API_KEY", None)
    # An Anthropic-compatible third-party endpoint (ANTHROPIC_BASE_URL set by
    # the adapter) authenticates with ANTHROPIC_AUTH_TOKEN; without such an
    # endpoint the token is stripped like the API key.
    if not source.get("ANTHROPIC_BASE_URL"):
        source.pop("ANTHROPIC_AUTH_TOKEN", None)

    source["CLAUDE_CONFIG_DIR"] = config_dir
    # A benchmark run should not self-update mid-episode or spend time on
    # non-essential traffic.
    source.setdefault("DISABLE_AUTOUPDATER", "1")
    source.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    if oauth_token:
        source["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    return source


class ClaudeCliSession:
    """A long-lived `claude -p` conversation driven one turn at a time."""

    def __init__(
        self,
        *,
        system_prompt: str,
        json_schema: dict[str, Any],
        model: str | None = None,
        effort: str | None = None,
        cli_path: str | Path | None = None,
        cwd: str | Path = "/workspace",
        config_dir: str = "/home/agent/.claude",
        oauth_token: str | None = None,
        environment: dict[str, str] | None = None,
        turn_timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
        session_id: str | None = None,
        resume: bool = False,
    ) -> None:
        self.cli_path = resolve_cli_path(cli_path)
        self.command = build_command(
            cli_path=self.cli_path,
            system_prompt=system_prompt,
            json_schema=json_schema,
            model=model,
            effort=effort,
            session_id=session_id,
            resume=resume,
        )
        self.cwd = str(cwd)
        self.environment = child_environment(
            config_dir=config_dir,
            oauth_token=oauth_token,
            base=environment,
        )
        self.turn_timeout_seconds = float(turn_timeout_seconds)
        self.session_id: str | None = None

        self._process: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: list[str] = []
        self._readers: list[threading.Thread] = []
        self._decode_errors: list[str] = []

    # -- lifecycle ------------------------------------------------------

    def __enter__(self) -> "ClaudeCliSession":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def start(self) -> None:
        if self._process is not None:
            raise ClaudeCliError("Session is already started")
        self._process = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=self.environment,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._readers = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for reader in self._readers:
            reader.start()

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=DEFAULT_EXIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=DEFAULT_EXIT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        self._process = None

    # -- plumbing -------------------------------------------------------

    def _pump_stdout(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            for line in process.stdout:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError:
                    # The CLI only emits JSON lines on stdout in this mode;
                    # keep anything else for the failure message.
                    self._decode_errors.append(stripped[:500])
                    continue
                if isinstance(payload, dict):
                    self._messages.put(payload)
        finally:
            self._messages.put(None)

    def _pump_stderr(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        for line in process.stderr:
            self._stderr.append(line.rstrip())
            if len(self._stderr) > _STDERR_TAIL_LINES:
                del self._stderr[:-_STDERR_TAIL_LINES]

    def _failure_detail(self) -> str:
        parts: list[str] = []
        if self._stderr:
            parts.append("stderr: " + " | ".join(self._stderr[-10:]))
        if self._decode_errors:
            parts.append("non-JSON stdout: " + " | ".join(self._decode_errors[-3:]))
        process = self._process
        if process is not None and process.poll() is not None:
            parts.append(f"exit code {process.returncode}")
        return "; ".join(parts) or "no diagnostic output"

    # -- conversation ---------------------------------------------------

    def send(self, content: list[dict[str, Any]]) -> ClaudeCliTurn:
        """Send one user message and read the turn it produces."""
        process = self._process
        if process is None or process.stdin is None:
            raise ClaudeCliError("Session is not started")
        if process.poll() is not None:
            raise ClaudeCliError(
                f"Claude CLI exited before the turn: {self._failure_detail()}"
            )

        message = {
            "type": "user",
            "message": {"role": "user", "content": content},
            "parent_tool_use_id": None,
        }
        try:
            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ClaudeCliError(
                f"Claude CLI closed its input: {self._failure_detail()}"
            ) from exc

        return self._await_result()

    def _await_result(self) -> ClaudeCliTurn:
        deadline = time.monotonic() + self.turn_timeout_seconds
        seen: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Say what the CLI was doing so a timeout can be told apart
                # from a hang: a long list of assistant messages is a model
                # still thinking, an empty one is a request that never came
                # back.
                raise ClaudeCliError(
                    "Claude CLI did not return a result within "
                    f"{self.turn_timeout_seconds:g}s "
                    f"(messages seen this turn: {_summarise_types(seen)}; "
                    f"{self._failure_detail()})"
                )
            try:
                payload = self._messages.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue

            if payload is None:
                raise ClaudeCliError(
                    f"Claude CLI stream ended mid-turn: {self._failure_detail()}"
                )

            message_type = str(payload.get("type", ""))
            seen.append(message_type)
            if message_type != "result":
                # system/init, assistant, user and rate_limit_event messages
                # are informational for this runtime.
                continue

            answer_error = None
            if payload.get("is_error"):
                detail = payload.get("result") or payload.get("subtype")
                marks = f"{payload.get('subtype') or ''} {detail}"
                if not any(marker in marks for marker in _MODEL_ANSWER_ERRORS):
                    raise ClaudeCliError(f"Claude CLI turn failed: {detail}")
                answer_error = f"Claude CLI turn failed: {detail}"

            session_id = payload.get("session_id")
            if isinstance(session_id, str) and session_id:
                self.session_id = session_id

            structured = payload.get("structured_output")
            result_text = payload.get("result")
            return ClaudeCliTurn(
                structured_output=structured if isinstance(structured, dict) else None,
                result_text=result_text if isinstance(result_text, str) else None,
                session_id=self.session_id,
                subtype=payload.get("subtype"),
                duration_ms=payload.get("duration_ms"),
                duration_api_ms=payload.get("duration_api_ms"),
                num_turns=payload.get("num_turns"),
                total_cost_usd=payload.get("total_cost_usd"),
                usage=payload.get("usage"),
                # The CLI reports per-model usage in camelCase, unlike the SDK.
                model_usage=payload.get("modelUsage") or payload.get("model_usage"),
                message_types=tuple(seen),
                answer_error=answer_error,
            )
