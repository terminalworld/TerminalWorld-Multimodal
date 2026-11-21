"""Drive one headless ``agy`` conversation over stream-json.

agy in print mode with ``--input-format stream-json --output-format
stream-json`` keeps one conversation open for as long as stdin is: every
input line ``{"event": "user", "message": {"content": [{"type": "text",
"text": ...}]}}`` runs one turn. On stdout it writes an ``init`` event at
start (with the conversation id), ``step_update`` events while the turn runs
(``user_input``, ``system_message``, ``agent_response`` with per-call usage,
``tool``, ``error_message`` ...) and one ``result`` event that ends the turn
(``status`` SUCCESS or ERROR, the turn's ``response`` text, the session's
cumulative ``usage`` and ``num_turns``). A turn that fails on a model or agent
error also prints an ``AGY_ERROR: {...}`` line on stderr (status, code,
retryability, error id); the session then takes the next input line.

Only text goes in on stdin; images are injected by the episode's
``PreInvocation`` hook (:mod:`tw_mm_agent.antigravity_cli_hooks`).
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_INIT_TIMEOUT_SECONDS = 120.0
DEFAULT_EXIT_TIMEOUT_SECONDS = 20.0
_STDERR_TAIL_LINES = 200
_USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")


class AgyError(RuntimeError):
    """The agy process could not be started or did not open the conversation."""


@dataclass(frozen=True)
class AgyTurn:
    """One turn of the conversation, as its events reported it."""

    # "succeeded", "error" (a result with status ERROR), "timeout" or "died"
    # (the process exited mid-turn).
    status: str
    response: str | None
    error: str | None = None
    agy_error: dict[str, Any] | None = None
    conversation_id: str | None = None
    step_types: tuple[str, ...] = ()
    # Model calls the turn took: agy calls the model again after a refused
    # tool call within the same turn.
    model_calls: int = 0
    tool_attempts: tuple[dict[str, Any], ...] = ()
    # This turn's tokens, summed over its model calls.
    usage: dict[str, int] | None = None
    # The conversation's cumulative usage as of this turn's result.
    session_usage: dict[str, Any] | None = None
    num_turns: int | None = None
    duration_seconds: float = 0.0
    stderr: str = ""
    unknown_events: tuple[str, ...] = field(default_factory=tuple)
    # ACP only (antigravity_cli_acp): the prompt's stopReason, whether the
    # turn was cancelled at the end of its first model call, the text of any
    # later call that still arrived, and the length of the thought text.
    stop_reason: str | None = None
    cut_after_first_call: bool = False
    later_call_text: str | None = None
    thought_chars: int = 0


def user_message(text: str) -> dict[str, Any]:
    return {"event": "user", "message": {"content": [{"type": "text", "text": text}]}}


def _agy_error(line: str) -> dict[str, Any] | None:
    marker = "AGY_ERROR:"
    if marker not in line:
        return None
    try:
        payload = json.loads(line.split(marker, 1)[1].strip())
    except json.JSONDecodeError:
        return {"short_error": line.split(marker, 1)[1].strip()[:1000]}
    return payload if isinstance(payload, dict) else None


class AgySession:
    """One ``agy`` process holding one conversation, driven a turn at a time."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stderr_path: Path,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        init_timeout_seconds: float = DEFAULT_INIT_TIMEOUT_SECONDS,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = env
        self.stderr_path = stderr_path
        self.popen = popen
        self.init_timeout_seconds = init_timeout_seconds
        self.conversation_id: str | None = None
        self.init: dict[str, Any] = {}
        self._process: subprocess.Popen[str] | None = None
        self._events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: list[str] = []
        self._stderr_seen = 0
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------

    def start(self, *, expect_conversation: str | None = None) -> dict[str, Any]:
        """Start agy and wait for its ``init`` event; return it."""
        if self._process is not None:
            raise AgyError("agy is already running")
        self._events = queue.Queue()
        self._process = self.popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.cwd),
            env=self.env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        threading.Thread(target=self._pump_stdout, args=(self._process,), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(self._process,), daemon=True).start()
        deadline = time.monotonic() + self.init_timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgyError(f"agy sent no init event within {self.init_timeout_seconds:g}s: {self._tail()}")
            try:
                event = self._events.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if event is None:
                raise AgyError(f"agy exited before its init event: {self._tail()}")
            if event.get("event") == "init":
                break
            if event.get("event") == "result":
                result = event.get("result") or {}
                raise AgyError(f"agy failed to start: {result.get('error') or result}")
        self.init = event.get("init") or {}
        conversation_id = event.get("conversation_id")
        if expect_conversation and conversation_id != expect_conversation:
            # agy starts a new conversation, with only a warning, when the
            # one asked for is not found.
            raise AgyError(
                f"agy did not reopen conversation {expect_conversation} "
                f"(it started {conversation_id}): {self._tail()}"
            )
        self.conversation_id = conversation_id
        return event

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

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

    def describe(self) -> dict[str, Any]:
        return {
            "argv": self.argv,
            "conversation_id": self.conversation_id,
            "init_tools": self.init.get("tools"),
            "init_agent": self.init.get("agent"),
            "permission_mode": self.init.get("permission_mode"),
        }

    # -- plumbing --------------------------------------------------------

    def _pump_stdout(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError:
                    with self._lock:
                        self._stderr.append(f"[stdout] {stripped[:500]}")
                    continue
                if isinstance(payload, dict):
                    self._events.put(payload)
        finally:
            self._events.put(None)

    def _pump_stderr(self, process: subprocess.Popen[str]) -> None:
        assert process.stderr is not None
        with self.stderr_path.open("a", encoding="utf-8") as log:
            for line in process.stderr:
                log.write(line)
                log.flush()
                with self._lock:
                    self._stderr.append(line.rstrip())
                    if len(self._stderr) > _STDERR_TAIL_LINES:
                        dropped = len(self._stderr) - _STDERR_TAIL_LINES
                        del self._stderr[:dropped]
                        self._stderr_seen = max(0, self._stderr_seen - dropped)

    def _new_stderr(self) -> list[str]:
        with self._lock:
            lines = self._stderr[self._stderr_seen :]
            self._stderr_seen = len(self._stderr)
        return lines

    def _tail(self) -> str:
        with self._lock:
            lines = self._stderr[-10:]
        process = self._process
        exit_note = (
            f"exit code {process.returncode}" if process is not None and process.poll() is not None else ""
        )
        return " | ".join([*lines, exit_note]).strip(" |") or "no diagnostic output"

    # -- conversation ----------------------------------------------------

    def run(self, text: str, *, timeout: float) -> AgyTurn:
        """Send one user message and read the turn it produces."""
        process = self._process
        if process is None or process.stdin is None:
            raise AgyError("agy is not running")
        started = time.monotonic()
        self._new_stderr()
        if process.poll() is not None:
            return AgyTurn(status="died", response=None, error=f"agy exited: {self._tail()}",
                           conversation_id=self.conversation_id, stderr=self._tail())
        try:
            process.stdin.write(json.dumps(user_message(text), ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            return AgyTurn(status="died", response=None, error=f"agy closed its input: {self._tail()}",
                           conversation_id=self.conversation_id, stderr=self._tail())

        steps: dict[int, str] = {}
        tool_steps: dict[int, dict[str, Any]] = {}
        usage: dict[str, int] = {}
        model_calls = 0
        unknown: list[str] = []
        deadline = started + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._finish(
                    "timeout", None, started, steps, tool_steps, usage, model_calls, unknown,
                    error=f"agy returned no result within {timeout:g}s",
                )
            try:
                event = self._events.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if event is None:
                return self._finish(
                    "died", None, started, steps, tool_steps, usage, model_calls, unknown,
                    error=f"agy exited mid-turn: {self._tail()}",
                )
            kind = event.get("event")
            if kind == "step_update":
                update = event.get("step_update") or {}
                index = update.get("step_index")
                step_type = str(update.get("step_type") or "")
                if isinstance(index, int):
                    steps[index] = step_type
                state = update.get("state")
                if step_type == "agent_response" and state == "DONE":
                    model_calls += 1
                    for key in _USAGE_KEYS:
                        value = (update.get("usage") or {}).get(key)
                        if isinstance(value, int):
                            usage[key] = usage.get(key, 0) + value
                if step_type == "tool" and isinstance(index, int):
                    info = update.get("tool_info") or {}
                    record = tool_steps.setdefault(index, {"tool": update.get("tool_name")})
                    record["state"] = state
                    if info.get("parameters") is not None:
                        record["parameters"] = info.get("parameters")
                    if info.get("error") is not None:
                        record["error"] = info.get("error")
                continue
            if kind == "result":
                result = event.get("result") or {}
                status = "succeeded" if result.get("status") == "SUCCESS" else "error"
                session_usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
                return self._finish(
                    status,
                    result.get("response") if isinstance(result.get("response"), str) else None,
                    started, steps, tool_steps, usage, model_calls, unknown,
                    error=str(result.get("error")) if result.get("error") else None,
                    session_usage=session_usage,
                    num_turns=result.get("num_turns") if isinstance(result.get("num_turns"), int) else None,
                    conversation_id=result.get("conversation_id"),
                )
            unknown.append(str(kind))

    def _finish(
        self,
        status: str,
        response: str | None,
        started: float,
        steps: dict[int, str],
        tool_steps: dict[int, dict[str, Any]],
        usage: dict[str, int],
        model_calls: int,
        unknown: list[str],
        *,
        error: str | None = None,
        session_usage: dict[str, Any] | None = None,
        num_turns: int | None = None,
        conversation_id: Any = None,
    ) -> AgyTurn:
        # The AGY_ERROR line is written before the result event; give the
        # stderr reader a moment to catch up with it.
        if status != "succeeded":
            time.sleep(0.2)
        stderr_lines = self._new_stderr()
        agy_error = next((parsed for parsed in map(_agy_error, reversed(stderr_lines)) if parsed), None)
        if isinstance(conversation_id, str) and conversation_id:
            self.conversation_id = conversation_id
        return AgyTurn(
            status=status,
            response=response,
            error=error,
            agy_error=agy_error,
            conversation_id=self.conversation_id,
            step_types=tuple(steps[index] for index in sorted(steps)),
            model_calls=model_calls,
            tool_attempts=tuple(tool_steps[index] for index in sorted(tool_steps)),
            usage=usage or None,
            session_usage=session_usage,
            num_turns=num_turns,
            duration_seconds=time.monotonic() - started,
            stderr="\n".join(stderr_lines)[-4000:],
            unknown_events=tuple(unknown),
        )
