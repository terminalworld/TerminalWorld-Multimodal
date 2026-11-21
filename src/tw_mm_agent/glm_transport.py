"""How one ZCode turn is run: ``zcode -p`` with ``--resume``, fresh or warm.

ZCode's headless entry point runs one prompt per process and continues a
persisted session with ``--resume <sessionId>``; ``--attach`` adds image
files to the prompt, and ``--output-format stream-json`` reports every event
of the turn followed by a ``result`` line (session id, reply, token usage).
A failed turn ends with a ``turn.failed`` event carrying ZCode's own
classification of the error (type, provider status and business code,
whether it is retryable) and exit code 1.

The event stream also carries the containment evidence the runtime checks
on every turn: ``session.updated`` reports how many tools each model request
offered (``toolCount``), ``tool.*`` events would report a tool call, and the
model ZCode actually selected is named in the request events.

Two transports run that same command:

* :class:`ExecTransport` starts ``node zcode.cjs`` for every turn. Loading
  the 30 MB bundle costs about 1.35 s of the 1.5 s a turn takes against an
  instant model.
* :class:`WarmTransport` keeps one Node process for the episode
  (``agent_runtime/glm/zcode_warm.ts``, bundled from ZCode's source with the
  CLI's own build settings). For every turn it calls the CLI's ``run()`` with
  the same argv, so a turn costs 0.15-0.5 s. The requests the model receives
  are byte-identical (checked by the image build).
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

from tw_mm_agent.glm_config import BUILTIN_TOOLS


DEFAULT_ZCODE = "/opt/zcode/zcode.cjs"
DEFAULT_WARM_HOST = "/opt/zcode/zcode-warm.cjs"
# The host only loads the bundle before it reports ready.
HOST_READY_TIMEOUT_SECONDS = 120.0
HOST_EXIT_TIMEOUT_SECONDS = 30.0
# Linux refuses a single argv string over 128 KiB (MAX_ARG_STRLEN); a turn's
# text travels as the -p argument.
MAX_PROMPT_BYTES = 120_000


@dataclass(frozen=True)
class GlmTurn:
    """What one ZCode turn produced, distilled from its stream-json events."""

    exit_code: int
    result: dict[str, Any] | None
    failure: dict[str, Any] | None
    response: str | None
    tool_events: tuple[str, ...]
    tool_counts: tuple[int, ...]
    model_ids: tuple[str, ...]
    event_types: tuple[str, ...]
    stderr: str
    duration_seconds: float
    timed_out: bool = False
    thinking_chars: int = 0
    # The model's thinking as the harness streamed it, in full (empty when
    # the model streamed none).
    thinking_text: str = ""
    stream_session_id: str | None = None
    # The resident host died during the turn (not a model or ZCode error).
    transport_failure: bool = False
    transport: str = "exec"
    turn_id: str | None = None
    # Keep the payload: tool.updated covers both rejected and executed calls.
    tool_updates: tuple[dict[str, Any], ...] = ()

    @property
    def status(self) -> str:
        if self.transport_failure:
            return "crashed"
        if self.timed_out:
            return "timeout"
        if self.failure is not None:
            return "failed"
        if self.result is not None and self.exit_code == 0:
            return "succeeded"
        return "crashed"

    @property
    def error(self) -> dict[str, Any]:
        if self.failure is not None:
            return self.failure
        if self.status == "succeeded":
            return {}
        if self.timed_out:
            return {"code": "timeout", "message": "turn exceeded the runtime's ceiling"}
        tail = self.stderr.strip().splitlines()
        return {"code": "crashed", "message": (tail[0] if tail else f"zcode exited with {self.exit_code}")[:2000]}

    @property
    def session_id(self) -> str | None:
        value = (self.result or {}).get("sessionId") or self.stream_session_id
        return value if isinstance(value, str) and value else None

    @property
    def usage(self) -> dict[str, Any] | None:
        usage = (self.result or {}).get("usage")
        return dict(usage) if isinstance(usage, dict) else None


def parse_stream(
    stdout: str,
    *,
    exit_code: int,
    stderr: str = "",
    duration_seconds: float = 0.0,
    timed_out: bool = False,
    transport: str = "exec",
) -> GlmTurn:
    result: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None
    response: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    tool_updates: list[dict[str, Any]] = []
    tool_events: list[str] = []
    tool_counts: list[int] = []
    model_ids: list[str] = []
    event_types: list[str] = []
    thinking_chars = 0
    thoughts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type"))
        event_types.append(kind)
        if isinstance(event.get("sessionId"), str):
            session_id = event["sessionId"]
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if isinstance(event.get("turnId"), str):
            turn_id = event["turnId"]
        if kind == "result":
            result = event
            if isinstance(event.get("response"), str):
                response = event["response"]
        elif kind == "turn.failed":
            error = payload.get("error")
            failure = error if isinstance(error, dict) else {"message": str(payload)[:2000]}
        elif kind == "turn.completed" and isinstance(payload.get("response"), str):
            response = payload["response"]
        elif kind.startswith("tool."):
            tool_events.append(kind)
            tool_updates.append({"type": kind, "turn_id": event.get("turnId"), "payload": payload})
        elif kind == "session.updated":
            if isinstance(payload.get("toolCount"), int):
                tool_counts.append(payload["toolCount"])
            if isinstance(payload.get("modelId"), str):
                model_ids.append(payload["modelId"])
        elif kind == "model.streaming" and payload.get("kind") == "reasoning_delta":
            thoughts.append(str(payload.get("delta") or ""))
            thinking_chars += len(thoughts[-1])
    return GlmTurn(
        exit_code=exit_code,
        result=result,
        failure=failure,
        response=response,
        tool_events=tuple(dict.fromkeys(tool_events)),
        tool_counts=tuple(tool_counts),
        model_ids=tuple(dict.fromkeys(model_ids)),
        event_types=tuple(dict.fromkeys(event_types)),
        stderr=stderr,
        duration_seconds=duration_seconds,
        timed_out=timed_out,
        thinking_chars=thinking_chars,
        thinking_text="".join(thoughts),
        stream_session_id=session_id,
        transport=transport,
        turn_id=turn_id,
        tool_updates=tuple(tool_updates),
    )


def turn_options(text: str, image_paths: list[Path], session_id: str | None) -> list[str]:
    """The ``zcode`` arguments of one turn (after the script path)."""
    if len(text.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError(
            f"turn text is {len(text.encode('utf-8'))} bytes; zcode -p takes at most {MAX_PROMPT_BYTES}"
        )
    argv = ["-p", text]
    for path in image_paths:
        argv += ["--attach", str(path)]
    if session_id:
        argv += ["--resume", session_id]
    argv += ["--output-format", "stream-json", "--mode", "build", "--disallowed-tools", *BUILTIN_TOOLS]
    return argv


@dataclass
class ExecTransport:
    """One ``node zcode.cjs -p ...`` process per turn."""

    cwd: Path
    env: dict[str, str]
    node: str = "node"
    zcode: str = DEFAULT_ZCODE
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    name: str = "exec"
    turns: int = field(default=0, init=False)

    def run(self, text: str, image_paths: list[Path], session_id: str | None, *, timeout: float) -> GlmTurn:
        argv = [self.node, self.zcode, *turn_options(text, image_paths, session_id)]
        started = time.monotonic()
        self.turns += 1
        try:
            completed = self.run_command(
                argv,
                cwd=str(self.cwd),
                env=self.env,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return parse_stream(stdout, exit_code=-1, stderr=stderr,
                                duration_seconds=time.monotonic() - started, timed_out=True)
        return parse_stream(
            completed.stdout or "",
            exit_code=completed.returncode,
            stderr=completed.stderr or "",
            duration_seconds=time.monotonic() - started,
        )

    def describe(self) -> dict[str, Any]:
        return {"transport": self.name, "turns": self.turns}

    def close(self) -> None:
        return None


class TransportUnavailable(RuntimeError):
    """The warm host could not be started; the caller falls back to exec."""


class WarmTransport:
    """One long-lived ``zcode-warm.cjs`` host for the whole episode.

    Protocol (newline-delimited JSON): the host first prints
    ``{"type": "tw.host_ready"}``; then, for each request line
    ``{"id", "argv"}``, it runs the CLI's ``run()`` with that argv and prints
    ``{"type": "tw.turn_done", "id", "exitCode", "stdout", "stderr"}``, where
    ``stdout`` is exactly what ``zcode <argv>`` would have printed.

    A turn that outlives ``timeout`` kills the host, and a host that dies is
    started again for the next turn: the session lives on disk, so the next
    turn resumes it exactly as a fresh ``zcode -p --resume`` would.
    """

    name = "warm"

    def __init__(
        self,
        *,
        host_argv: list[str],
        cwd: Path,
        env: dict[str, str],
        stderr_path: Path,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        ready_timeout: float = HOST_READY_TIMEOUT_SECONDS,
    ) -> None:
        self.host_argv = host_argv
        self.cwd = cwd
        self.env = env
        self.stderr_path = stderr_path
        self.popen = popen
        self.ready_timeout = ready_timeout
        self.starts = 0
        self.turns = 0
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] | None = None
        self._next_id = 0

    def _start(self) -> None:
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr = self.stderr_path.open("a", encoding="utf-8")
        try:
            process = self.popen(
                self.host_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                cwd=str(self.cwd),
                env=self.env,
                text=True,
                bufsize=1,
            )
        finally:
            stderr.close()
        lines: queue.Queue[str | None] = queue.Queue()

        def pump() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=pump, name="zcode-warm-stdout", daemon=True).start()
        self._process, self._lines = process, lines
        self.starts += 1
        deadline = time.time() + self.ready_timeout
        while True:
            line = self._next_line(deadline)
            if line is None:
                self._kill()
                raise TransportUnavailable("zcode warm host did not start: " + self._stderr_tail())
            event = _json_line(line)
            if event and event.get("type") == "tw.host_ready":
                return

    def _next_line(self, deadline: float) -> str | None:
        assert self._lines is not None
        try:
            return self._lines.get(timeout=max(0.0, deadline - time.time()))
        except queue.Empty:
            return None

    def _stderr_tail(self) -> str:
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            return ""

    def _kill(self) -> None:
        process, self._process, self._lines = self._process, None, None
        if process is None:
            return
        try:
            process.kill()
            process.wait(timeout=HOST_EXIT_TIMEOUT_SECONDS)
        except Exception:
            pass

    def run(self, text: str, image_paths: list[Path], session_id: str | None, *, timeout: float) -> GlmTurn:
        argv = turn_options(text, image_paths, session_id)
        if self._process is None or self._process.poll() is not None:
            self._kill()
            self._start()
        assert self._process is not None and self._process.stdin is not None
        started = time.time()
        self.turns += 1
        self._next_id += 1
        request_id = self._next_id
        try:
            self._process.stdin.write(json.dumps({"id": request_id, "argv": argv}) + "\n")
            self._process.stdin.flush()
        except OSError:
            return self._host_died(started)
        deadline = started + timeout
        while True:
            line = self._next_line(deadline)
            if line is None:
                if time.time() >= deadline:
                    stderr = self._stderr_tail()
                    self._kill()
                    return parse_stream("", exit_code=-1, stderr=stderr, timed_out=True,
                                        duration_seconds=time.time() - started, transport=self.name)
                return self._host_died(started)
            event = _json_line(line)
            if event and event.get("type") == "tw.turn_done" and event.get("id") == request_id:
                exit_code = event.get("exitCode")
                return parse_stream(
                    str(event.get("stdout") or ""),
                    exit_code=exit_code if isinstance(exit_code, int) else 1,
                    stderr=str(event.get("stderr") or ""),
                    duration_seconds=time.time() - started,
                    transport=self.name,
                )

    def _host_died(self, started: float) -> GlmTurn:
        stderr = self._stderr_tail()
        self._kill()
        turn = parse_stream("", exit_code=-1, stderr="zcode warm host exited during the turn: " + stderr,
                            duration_seconds=time.time() - started, transport=self.name)
        return GlmTurn(**{**turn.__dict__, "transport_failure": True})

    def describe(self) -> dict[str, Any]:
        return {"transport": self.name, "turns": self.turns, "host_starts": self.starts}

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=HOST_EXIT_TIMEOUT_SECONDS)
        except Exception:
            pass
        self._kill()


def _json_line(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None
