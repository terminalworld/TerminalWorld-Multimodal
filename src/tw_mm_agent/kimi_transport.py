"""One resident ``kimi acp`` process per episode, spoken to over ACP.

Kimi Code's headless print mode (``kimi -p``) takes text only, so images
could not reach the model through it. Its Agent Client Protocol server
(``kimi acp``, JSON-RPC over stdio, the surface Zed and JetBrains drive) is
the public multi-turn entry point and accepts image content, so the episode
keeps one ``kimi acp`` process and one ACP session, and every turn is one
``session/prompt``. That is the shape of Codex's app-server and the Claude
CLI's stream-json process: the harness stays resident, and a turn costs what
the model costs (about 0.03-0.1 s of harness overhead per turn, measured
against an instant fake endpoint).

ACP reports the reply as ``agent_message_chunk`` updates and the end of the
turn as a ``stopReason``. It does not report token usage or, apart from
authentication failures, why a turn failed: a failed turn also ends with
``end_turn``. Both are in the session's durable event log
(``$KIMI_CODE_HOME/sessions/<workdir>/<session>/agents/main/wire.jsonl``),
whose ``usage.record`` and ``turn.ended`` lines this module reads after
every turn.
"""

from __future__ import annotations

import base64
import json
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


ACP_PROTOCOL_VERSION = 1
HOST_READY_TIMEOUT_SECONDS = 120.0
HOST_EXIT_TIMEOUT_SECONDS = 30.0
# turn.ended is appended to the wire log as the turn settles; give a slow
# disk this long to show it after the prompt response.
WIRE_SETTLE_SECONDS = 3.0

# Chunks ``kimi acp`` emits itself, not the model: auto-compaction notices
# (acp-server session.ts emitLocalChunk). Each arrives as one whole chunk.
_LOCAL_NOTICE = re.compile(
    r"^(Compacting conversation context(…| with instruction: )|Compaction completed\.|"
    r"Compaction cancelled\.$|Compaction is blocked by the current turn)",
)
_TOOL_UPDATES = frozenset({"tool_call", "tool_call_update"})
_MIME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}


class TransportUnavailable(RuntimeError):
    """The ACP host could not be started (or restarted)."""


@dataclass(frozen=True)
class AcpTurn:
    """What one ``session/prompt`` produced."""

    stop_reason: str | None
    message: str | None
    notices: tuple[str, ...]
    update_kinds: tuple[str, ...]
    tool_calls: tuple[str, ...]
    rpc_error: dict[str, Any] | None
    turn_ended: dict[str, Any] | None
    usage: dict[str, int] | None
    thought_chars: int
    duration_seconds: float
    stderr: str = ""
    timed_out: bool = False
    # The model's thinking as the harness streamed it, in full (empty when
    # the model streamed none).
    thinking_text: str = ""
    # The ACP process died during the turn (not a model or harness error).
    transport_failure: bool = False

    @property
    def error(self) -> dict[str, Any]:
        """The turn's failure as Kimi Code recorded it, else the RPC error."""
        ended = self.turn_ended or {}
        if ended.get("reason") not in (None, "completed") and isinstance(ended.get("error"), dict):
            return ended["error"]
        if self.rpc_error is not None:
            return {"code": f"rpc.{self.rpc_error.get('code')}",
                    "message": str(self.rpc_error.get("message") or "")}
        if self.timed_out:
            return {"code": "timeout", "message": "turn exceeded the runtime's ceiling"}
        if ended.get("reason") not in (None, "completed"):
            return {"code": f"turn.{ended.get('reason')}", "message": str(ended.get("reason"))}
        return {}

    @property
    def status(self) -> str:
        if self.transport_failure:
            return "crashed"
        if self.timed_out:
            return "timeout"
        if self.error:
            return "failed"
        return "succeeded"


def prompt_blocks(text: str, image_paths: list[Path]) -> list[dict[str, Any]]:
    """ACP content of one turn: the text, then each image inline."""
    if text.startswith("/"):
        # kimi acp treats a prompt whose text starts with "/" as a slash
        # command and never sends it to the model.
        raise ValueError("a turn's text must not start with '/'")
    return [{"type": "text", "text": text}, *(image_block(path) for path in image_paths)]


def image_block(path: Path) -> dict[str, Any]:
    """One image as an inline ACP content block."""
    mime = _MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported image type: {path.name}")
    return {
        "type": "image",
        "mimeType": mime,
        "data": base64.b64encode(path.read_bytes()).decode("ascii"),
    }


class WireLog:
    """Reads the main agent's ``wire.jsonl`` incrementally."""

    def __init__(self, kimi_home: Path) -> None:
        self.kimi_home = kimi_home
        self.session_id: str | None = None
        self.path: Path | None = None
        self.offset = 0

    def bind(self, session_id: str) -> None:
        if session_id != self.session_id:
            self.session_id = session_id
            self.path = None
            self.offset = 0

    def _locate(self) -> Path | None:
        if self.path is None and self.session_id:
            matches = sorted(
                (self.kimi_home / "sessions").glob(f"*/{self.session_id}/agents/main/wire.jsonl")
            )
            self.path = matches[0] if matches else None
        return self.path

    def read_new(self) -> list[dict[str, Any]]:
        path = self._locate()
        if path is None:
            return []
        try:
            with path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return []
        # Only complete lines; a partial last line is read next time.
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.offset += end + 1
        events: list[dict[str, Any]] = []
        for line in data[: end + 1].splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return events


def summarize_wire(events: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, int] | None]:
    """The main agent's last ``turn.ended`` and the summed ``usage.record``s.

    Usage is summed over every record, background compaction calls included,
    because all of them are billed.
    """
    turn_ended: dict[str, Any] | None = None
    usage: dict[str, int] = {}
    for event in events:
        kind = event.get("type")
        if kind == "turn.ended" and event.get("agentId", "main") == "main":
            turn_ended = event
        elif kind == "usage.record" and isinstance(event.get("usage"), dict):
            for key, value in event["usage"].items():
                if isinstance(value, int) and not isinstance(value, bool):
                    usage[key] = usage.get(key, 0) + value
    return turn_ended, (usage or None)


class AcpTransport:
    """A ``kimi acp`` process holding the episode's session."""

    name = "acp"

    def __init__(
        self,
        *,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        kimi_home: Path,
        stderr_path: Path,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        wire_settle_seconds: float = WIRE_SETTLE_SECONDS,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.stderr_path = stderr_path
        self.popen = popen
        self.wire = WireLog(kimi_home)
        self.wire_settle_seconds = wire_settle_seconds
        self.session_id: str | None = None
        self.agent_info: dict[str, Any] | None = None
        self.session_config: list[Any] | None = None
        self.starts = 0
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._next_id = 0
        self._stderr_handle: Any = None

    # -- process ---------------------------------------------------------

    def _alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _spawn(self) -> None:
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        self._stderr_handle = self.stderr_path.open("a", encoding="utf-8")
        self._lines = queue.Queue()
        process = self.popen(
            self.argv,
            cwd=str(self.cwd),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_handle,
            text=True,
            bufsize=1,
        )
        self._process = process
        self.starts += 1
        lines = self._lines

        def pump() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()

    def _kill(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=HOST_EXIT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        if self._stderr_handle is not None:
            self._stderr_handle.close()
            self._stderr_handle = None

    def _stderr_tail(self) -> str:
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            return ""

    # -- JSON-RPC --------------------------------------------------------

    def _send(self, payload: dict[str, Any]) -> None:
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(json.dumps(payload) + "\n")
        self._process.stdin.flush()

    def _answer_agent_request(self, message: dict[str, Any], refused: list[str]) -> None:
        """Refuse whatever the agent asks of the client.

        The sealed profile has no tool that could ask; a permission request
        or a file/terminal call would mean a tool exists, so it is refused
        and reported.
        """
        method = str(message.get("method"))
        refused.append(method)
        if method == "session/request_permission":
            self._send({"jsonrpc": "2.0", "id": message["id"],
                        "result": {"outcome": {"outcome": "cancelled"}}})
        else:
            self._send({"jsonrpc": "2.0", "id": message["id"],
                        "error": {"code": -32601, "message": "not supported by TerminalWorld-MM"}})

    def _call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        updates: list[dict[str, Any]] | None = None,
        refused: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send one request and wait for its response.

        Returns the JSON-RPC response; raises ``EOFError`` if the process
        exits and ``TimeoutError`` past ``timeout``.
        """
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(method)
            try:
                line = self._lines.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if line is None:
                raise EOFError(method)
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
            if "method" in message and "id" in message:
                self._answer_agent_request(message, refused if refused is not None else [])
            elif message.get("method") == "session/update" and updates is not None:
                update = (message.get("params") or {}).get("update")
                if isinstance(update, dict):
                    updates.append(update)

    def _open(self) -> None:
        """Start the process and open (or resume) the episode's session."""
        self._spawn()
        try:
            init = self._call(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    # No file system or terminal: the agent has nothing to
                    # reach through the client either.
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
                timeout=HOST_READY_TIMEOUT_SECONDS,
            )
            if "error" in init:
                raise TransportUnavailable(f"initialize failed: {init['error']}")
            self.agent_info = (init.get("result") or {}).get("agentInfo")
            params = {"cwd": str(self.cwd), "mcpServers": []}
            if self.session_id is None:
                opened = self._call("session/new", params, timeout=HOST_READY_TIMEOUT_SECONDS)
            else:
                opened = self._call(
                    "session/resume",
                    {**params, "sessionId": self.session_id},
                    timeout=HOST_READY_TIMEOUT_SECONDS,
                )
            if "error" in opened:
                raise TransportUnavailable(f"opening the session failed: {opened['error']}")
            result = opened.get("result") or {}
            if self.session_id is None:
                session_id = result.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise TransportUnavailable("session/new returned no sessionId")
                self.session_id = session_id
                self.session_config = result.get("configOptions")
            self.wire.bind(self.session_id)
            # Lines written while opening (a resume replays nothing) are not
            # part of any turn.
            self.wire.read_new()
        except (EOFError, TimeoutError, OSError) as exc:
            tail = self._stderr_tail()
            self._kill()
            raise TransportUnavailable(
                f"kimi acp did not start ({type(exc).__name__}: {exc}); stderr: {tail[-500:]}"
            ) from exc
        except TransportUnavailable:
            self._kill()
            raise

    # -- turns -----------------------------------------------------------

    def run(self, text: str, image_paths: list[Path], *, timeout: float) -> AcpTurn:
        if not self._alive():
            self._kill()
            self._open()
        assert self.session_id is not None
        blocks = prompt_blocks(text, image_paths)
        updates: list[dict[str, Any]] = []
        refused: list[str] = []
        started = time.monotonic()
        response: dict[str, Any] | None = None
        timed_out = died = False
        try:
            response = self._call(
                "session/prompt",
                {"sessionId": self.session_id, "prompt": blocks},
                timeout=timeout,
                updates=updates,
                refused=refused,
            )
        except TimeoutError:
            timed_out = True
        except (EOFError, OSError, BrokenPipeError):
            died = True
        duration = time.monotonic() - started

        events = self.wire.read_new()
        settle_until = time.monotonic() + self.wire_settle_seconds
        while (not timed_out and not died
               and not any(e.get("type") == "turn.ended" for e in events)
               and time.monotonic() < settle_until):
            time.sleep(0.05)
            events += self.wire.read_new()
        turn_ended, usage = summarize_wire(events)

        stderr = ""
        if timed_out or died:
            stderr = self._stderr_tail()
            # A hung or dead process is not reused; the next turn starts a
            # new one on the same session.
            self._kill()

        chunks: list[str] = []
        notices: list[str] = []
        thought_chars = 0
        thoughts: list[str] = []
        tool_calls: list[str] = [f"client:{method}" for method in refused]
        for update in updates:
            kind = update.get("sessionUpdate")
            content = update.get("content")
            if kind == "agent_message_chunk" and isinstance(content, dict):
                piece = str(content.get("text") or "")
                (notices if _LOCAL_NOTICE.match(piece) else chunks).append(piece)
            elif kind == "agent_thought_chunk" and isinstance(content, dict):
                thoughts.append(str(content.get("text") or ""))
                thought_chars += len(thoughts[-1])
            elif kind in _TOOL_UPDATES:
                tool_calls.append(str(update.get("title") or update.get("toolCallId") or kind))
        message = "".join(chunks) or None
        result = (response or {}).get("result") or {}
        return AcpTurn(
            stop_reason=result.get("stopReason"),
            message=message,
            notices=tuple(notices),
            update_kinds=tuple(dict.fromkeys(str(u.get("sessionUpdate")) for u in updates)),
            tool_calls=tuple(dict.fromkeys(tool_calls)),
            rpc_error=(response or {}).get("error"),
            turn_ended=turn_ended,
            usage=usage,
            thought_chars=thought_chars,
            duration_seconds=duration,
            stderr=stderr,
            timed_out=timed_out,
            thinking_text="".join(thoughts),
            transport_failure=died,
        )

    def describe(self) -> dict[str, Any]:
        return {"starts": self.starts, "agent_info": self.agent_info}

    def close(self) -> None:
        process = self._process
        if process is not None and process.poll() is None and process.stdin is not None:
            try:
                process.stdin.close()
                process.wait(timeout=HOST_EXIT_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._kill()
