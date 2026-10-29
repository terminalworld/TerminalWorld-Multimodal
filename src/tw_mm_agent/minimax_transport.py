"""How one MiniMax Code turn is run: a fresh ``mcode exec`` or a warm host.

Both transports run the same mcode code path -- mcode's own headless
``runTuiExecCommand`` -- with the same options, and both return the same
:class:`ExecTurn` parsed from mcode's ``stream-json`` events. They differ only
in process lifetime:

* :class:`ExecTransport` starts ``mcode exec`` for every turn, so every turn
  also pays for creating and tearing down mcode's runtime (about 2.4 s) and
  for fetching MiniMax's model catalog again (about 1 s).
* :class:`WarmTransport` keeps one Node process for the episode
  (``agent_runtime/minimax/mcode_warm.mjs``). It creates mcode's runtime once
  and calls mcode's exec runner for every turn, the way mcode's own TUI keeps
  one runtime for a whole conversation. ``mcode exec`` has no multi-turn
  input and ``mcode acp`` does not accept images, so this is the only way to
  keep the harness resident without losing image input or structured output.

The warm host reaches mcode's runner through the published package's internal
modules, which are not a public API; the image build check exercises it, so
an mcode release that changes them fails the build rather than the episode.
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

from tw_mm_agent.minimax_config import EXEC_MAX_FILES


DEFAULT_WARM_HOST = "/opt/tw-mm/mcode_warm.mjs"
# The host only imports mcode's modules before it reports ready.
HOST_READY_TIMEOUT_SECONDS = 120.0
HOST_EXIT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class ExecTurn:
    """What one mcode exec turn produced, distilled from its JSONL stream."""

    exit_code: int
    result: dict[str, Any] | None
    message: str | None
    tool_calls: tuple[str, ...]
    event_types: tuple[str, ...]
    stderr: str
    duration_seconds: float
    item_types: tuple[str, ...] = field(default_factory=tuple)
    # The model's thinking as the harness streamed it, in full (empty when
    # the model streamed none).
    thinking_text: str = ""
    # The warm host died during the turn (not a model or mcode error).
    transport_failure: bool = False

    @property
    def status(self) -> str:
        if self.result is None:
            return "crashed"
        return str(self.result.get("status"))

    @property
    def error(self) -> dict[str, Any]:
        error = (self.result or {}).get("error")
        if isinstance(error, dict):
            return error
        if self.result is None:
            return {"message": self.stderr.strip()[-2000:] or f"mcode exited with {self.exit_code}"}
        return {}

    @property
    def session_id(self) -> str | None:
        value = (self.result or {}).get("sessionId")
        return value if isinstance(value, str) and value else None

    @property
    def usage(self) -> dict[str, Any] | None:
        usage = (self.result or {}).get("usage")
        return dict(usage) if isinstance(usage, dict) else None


def parse_exec_stream(
    stdout: str,
    *,
    exit_code: int,
    stderr: str = "",
    duration_seconds: float = 0.0,
) -> ExecTurn:
    result: dict[str, Any] | None = None
    message: str | None = None
    tool_calls: list[str] = []
    event_types: list[str] = []
    item_types: list[str] = []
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
        if kind == "exec.completed" and isinstance(event.get("result"), dict):
            result = event["result"]
        elif kind == "exec.result":
            # --output-format json prints the bare result.
            result = event
        elif kind == "item.completed" and isinstance(event.get("item"), dict):
            item = event["item"]
            item_type = str(item.get("type"))
            item_types.append(item_type)
            if item_type == "agent_message" and isinstance(item.get("content"), str):
                message = item["content"]
            elif item_type == "reasoning" and isinstance(item.get("content"), str):
                thoughts.append(item["content"])
            elif item_type == "tool_call":
                call = item.get("toolCall")
                name = call.get("name") if isinstance(call, dict) else None
                tool_calls.append(str(name or item.get("id")))
        elif kind == "item.started" and isinstance(event.get("item"), dict):
            if event["item"].get("type") == "tool_call":
                call = event["item"].get("toolCall")
                name = call.get("name") if isinstance(call, dict) else None
                tool_calls.append(str(name or event["item"].get("id")))
    return ExecTurn(
        exit_code=exit_code,
        result=result,
        message=message,
        tool_calls=tuple(dict.fromkeys(tool_calls)),
        event_types=tuple(event_types),
        stderr=stderr,
        duration_seconds=duration_seconds,
        item_types=tuple(item_types),
        thinking_text="\n\n".join(thoughts),
    )


def _timed_out(seconds: float, *, stderr: str = "", started: float) -> ExecTurn:
    return ExecTurn(
        exit_code=-1,
        result={
            "status": "timeout",
            "error": {"message": f"mcode exec exceeded {seconds:.0f} seconds"},
        },
        message=None,
        tool_calls=(),
        event_types=(),
        stderr=stderr,
        duration_seconds=time.time() - started,
    )


def exec_options(
    *,
    workspace: Path,
    instructions_path: Path,
    schema_path: Path | None,
    session_id: str | None,
    image_paths: list[Path],
    effort: str | None,
    max_images: int,
) -> dict[str, Any]:
    """The ``mcode exec`` options of one turn, keyed as mcode's CLI parses them.

    The prompt itself goes to stdin (``--input -``). Both transports use these
    options: the exec transport turns them into flags, the warm host hands
    them to mcode's runner as the parsed command options.
    """
    if len(image_paths) > min(max_images, EXEC_MAX_FILES):
        raise ValueError(
            f"at most {min(max_images, EXEC_MAX_FILES)} images per turn, got {len(image_paths)}"
        )
    options: dict[str, Any] = {
        "input": "-",
        "outputFormat": "stream-json",
        # No tool exists to ask about, so no approval can ever be needed.
        "permission": "off",
        "cwd": str(workspace),
        # Appended after mcode's own identity prompt, which stays in place.
        "appendSystemPromptFile": str(instructions_path),
        "file": [str(path) for path in image_paths],
    }
    if schema_path is not None:
        options["outputSchema"] = str(schema_path)
    if session_id:
        options["session"] = session_id
    if effort:
        options["effort"] = effort
    return options


_FLAGS = {
    "input": "--input",
    "outputFormat": "--output-format",
    "permission": "--permission",
    "cwd": "--cwd",
    "appendSystemPromptFile": "--append-system-prompt-file",
    "outputSchema": "--output-schema",
    "session": "--session",
    "effort": "--effort",
}


def exec_argv(cli: str, options: dict[str, Any]) -> list[str]:
    argv = [cli, "exec"]
    for key, value in options.items():
        if key == "file":
            for path in value:
                argv += ["--file", path]
        else:
            argv += [_FLAGS[key], str(value)]
    return argv


def build_exec_command(*, cli: str, **kwargs: Any) -> list[str]:
    """The ``mcode exec`` argv of one turn (see :func:`exec_options`)."""
    return exec_argv(cli, exec_options(**kwargs))


def run_exec_turn(
    argv: list[str],
    prompt: str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> ExecTurn:
    started = time.time()
    try:
        completed = run_command(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            cwd=str(cwd),
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return _timed_out(timeout, stderr=stderr, started=started)
    return parse_exec_stream(
        completed.stdout or "",
        exit_code=completed.returncode,
        stderr=completed.stderr or "",
        duration_seconds=time.time() - started,
    )


class TransportUnavailable(RuntimeError):
    """The warm host could not be started; the caller falls back to exec."""


class ExecTransport:
    """One ``mcode exec`` process per turn."""

    name = "exec"

    def __init__(
        self,
        *,
        cli: str,
        cwd: Path,
        env: dict[str, str],
        run_command: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.cli = cli
        self.cwd = cwd
        self.env = env
        self.run_command = run_command

    def run(self, prompt: str, options: dict[str, Any], *, timeout: float) -> ExecTurn:
        return run_exec_turn(
            exec_argv(self.cli, options),
            prompt,
            cwd=self.cwd,
            env=self.env,
            timeout=timeout,
            run_command=self.run_command,
        )

    def describe(self) -> dict[str, Any]:
        return {"transport": self.name}

    def close(self) -> None:
        return None


class WarmTransport:
    """One long-lived ``mcode_warm.mjs`` host for the whole episode.

    Protocol (newline-delimited JSON): the host first prints
    ``{"type": "tw.host_ready", ...}``; then, for each request line
    ``{"id", "prompt", "options"}``, it prints mcode's own ``stream-json``
    events for that turn followed by ``{"type": "tw.turn_done", "id",
    "exitCode", "stderr"}``. Closing stdin shuts mcode's runtime down.

    A turn that outlives ``timeout`` kills the host, and a host that dies is
    started again for the next turn: the session lives on disk, so the next
    turn resumes it exactly as a fresh ``mcode exec --session`` would.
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
        self.host_info: dict[str, Any] | None = None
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

        threading.Thread(target=pump, name="mcode-warm-stdout", daemon=True).start()
        self._process, self._lines = process, lines
        self.starts += 1
        deadline = time.time() + self.ready_timeout
        while True:
            line = self._next_line(deadline)
            if line is None:
                self._kill()
                raise TransportUnavailable(
                    "mcode warm host did not start: " + self._stderr_tail()
                )
            event = _json_line(line)
            if event and event.get("type") == "tw.host_error":
                self._kill()
                raise TransportUnavailable(f"mcode warm host failed: {event.get('message')}")
            if event and event.get("type") == "tw.host_ready":
                self.host_info = event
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

    def run(self, prompt: str, options: dict[str, Any], *, timeout: float) -> ExecTurn:
        if self._process is None or self._process.poll() is not None:
            self._kill()
            self._start()
        assert self._process is not None and self._process.stdin is not None
        started = time.time()
        self._next_id += 1
        request_id = self._next_id
        try:
            self._process.stdin.write(
                json.dumps({"id": request_id, "prompt": prompt, "options": options}) + "\n"
            )
            self._process.stdin.flush()
        except OSError:
            return self._host_died(started)
        deadline = started + timeout
        lines: list[str] = []
        while True:
            line = self._next_line(deadline)
            if line is None:
                if time.time() >= deadline:
                    self._kill()
                    return _timed_out(timeout, stderr=self._stderr_tail(), started=started)
                return self._host_died(started, "".join(lines))
            event = _json_line(line)
            if event and event.get("type") == "tw.turn_done" and event.get("id") == request_id:
                exit_code = event.get("exitCode")
                return parse_exec_stream(
                    "".join(lines),
                    exit_code=exit_code if isinstance(exit_code, int) else 0,
                    stderr=str(event.get("stderr") or ""),
                    duration_seconds=time.time() - started,
                )
            lines.append(line)

    def _host_died(self, started: float, stdout: str = "") -> ExecTurn:
        self._kill()
        turn = parse_exec_stream(
            stdout,
            exit_code=-1,
            stderr="mcode warm host exited during the turn: " + self._stderr_tail(),
            duration_seconds=time.time() - started,
        )
        return ExecTurn(**{**turn.__dict__, "result": None, "transport_failure": True})

    def describe(self) -> dict[str, Any]:
        return {"transport": self.name, "host_starts": self.starts, "host": self.host_info}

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
