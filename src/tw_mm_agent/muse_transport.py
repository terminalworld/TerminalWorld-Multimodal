"""One resident ``muse serve`` process per episode, spoken to over MSP.

``muse serve`` is Muse Code's session host over stdio (MSP: JSON-RPC 2.0,
one compact JSON object per line), the protocol Meta's own SDKs
(``muse-code-sdk``) drive. The episode keeps one host and one session, and
every turn is one ``turn/start``: the shape of Codex's app-server, the Claude
CLI's stream-json process and Kimi's ``kimi acp``.

The contract, as ``muse serve`` 1.4.10 speaks it (verified offline):

* ``initialize`` (``clientInfo.name`` a machine identifier), then the
  ``initialized`` notification -- requests before it are ``notInitialized``;
* ``session/start`` with a UUIDv7 ``commandId``, the workspace, the model and
  ``approvalMode: denyUnmatched``; after a process death the next host
  reopens the same session with ``session/resume`` (history and the
  session's cumulative token counts survive);
* ``turn/start`` with ordered input parts -- ``text``, ``image``
  (``base64Data`` + ``mediaType``), ``video`` (an ``uploadId`` sent in chunks
  just before with ``media/upload``); Muse hands images to the Responses API
  as inline ``input_image`` data URLs and uploads videos to the Meta Files
  API itself;
* ``item/completed`` notifications (the reply is the ``agentMessage`` whose
  ``messagePhase`` is ``finalAnswer``; ``reasoning`` items carry the
  model's reasoning ``text`` and ``summary``), ``session/tokenUsage`` per
  model call (``inputTokens`` includes cache reads; ``finishReason`` is
  ``tool_calls`` for an answer that was a function call), and
  ``turn/completed`` with the ``terminal`` outcome and, on failure, an
  ``error`` of a known ``kind``.

The requests declare no tool, but a model can still answer with a function
call. Muse answers it with "unknown tool" (nothing runs) and would ask the
model again inside the same turn, so the turn is interrupted at the first
``toolCall`` item: Muse then ends it ``cancelled`` before another model
request, and the runtime counts the answer and tells the model, as the
Mistral runtime does for Vibe. A tool item Muse did not reject that way
means a tool exists, and the runtime ends the episode.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tw_mm_agent.muse_config import (
    CLIENT_NAME,
    CLIENT_VERSION,
    FORBIDDEN_ITEM_KINDS,
    UNKNOWN_TOOL_OUTPUT,
)


HOST_READY_TIMEOUT_SECONDS = 120.0
HOST_EXIT_TIMEOUT_SECONDS = 30.0
INTERRUPT_SETTLE_SECONDS = 30.0
# Raw bytes per media/upload chunk (one JSON line of about 1.4 MB).
MEDIA_CHUNK_BYTES = 1024 * 1024
_MIME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}
_VIDEO_MIME_TYPES = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}


class TransportUnavailable(RuntimeError):
    """The MSP host could not be started (or restarted)."""


def uuid7() -> str:
    """A UUIDv7 (MSP requires one for every ``commandId``)."""
    millis = time.time_ns() // 1_000_000
    random = int.from_bytes(os.urandom(10), "big")
    value = (
        (millis & ((1 << 48) - 1)) << 80
        | 0x7 << 76
        | ((random >> 64) & 0xFFF) << 64
        | 0b10 << 62
        | (random & ((1 << 62) - 1))
    )
    return str(uuid.UUID(int=value))


@dataclass(frozen=True)
class MuseTurn:
    """What one ``turn/start`` produced."""

    turn_id: str | None
    terminal: str | None
    message: str | None
    item_kinds: tuple[str, ...]
    tool_calls: tuple[str, ...]
    rpc_error: dict[str, Any] | None
    turn_error: dict[str, Any] | None
    usage: dict[str, int] | None
    models: tuple[str, ...]
    reasoning_items: int
    duration_seconds: float
    stderr: str = ""
    timed_out: bool = False
    # The MSP process died during the turn (not a model or harness error).
    transport_failure: bool = False
    # The model's reasoning: the text of its reasoning items, and their
    # summaries (Muse asks the API for both).
    thinking_text: str = ""
    thinking_summary: str = ""
    # Model requests the turn made, and how many of them were answered with
    # a function call (finishReason tool_calls).
    model_calls: int = 0
    native_call_answers: int = 0
    # (callId, tool) of every function call Muse rejected as an unknown
    # tool; nothing ran.
    rejected_calls: tuple[tuple[str, str], ...] = ()
    # The transport interrupted the turn at a tool item.
    interrupted_at_tool_call: bool = False
    # The commandId the turn was submitted with (turn/start).
    command_id: str | None = None

    @property
    def error(self) -> dict[str, Any]:
        if self.rpc_error is not None:
            data = self.rpc_error.get("data") if isinstance(self.rpc_error.get("data"), dict) else {}
            return {"kind": f"rpc.{data.get('kind') or self.rpc_error.get('code')}",
                    "message": str(self.rpc_error.get("message") or "")}
        if self.turn_error:
            return dict(self.turn_error)
        if self.timed_out:
            return {"kind": "timeout", "message": "turn exceeded the runtime's ceiling"}
        if self.terminal not in (None, "completed"):
            return {"kind": f"terminal.{self.terminal}", "message": str(self.terminal)}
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


def image_part(path: Path) -> dict[str, Any]:
    mime = _MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported image type: {path.name}")
    return {"type": "image", "mediaType": mime,
            "base64Data": base64.b64encode(path.read_bytes()).decode("ascii")}


def video_mime(path: Path) -> str:
    mime = _VIDEO_MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported video type: {path.name}")
    return mime


def summarize_usage(records: list[dict[str, Any]]) -> dict[str, int] | None:
    """Sum the turn's ``session/tokenUsage`` records.

    Named the OpenAI way (input includes cache reads), which is how Muse
    reports them, so the cost script splits the cached part off.
    """
    if not records:
        return None
    names = (("inputTokens", "input_tokens"), ("cacheReadTokens", "cached_input_tokens"),
             ("cacheWriteTokens", "cache_write_input_tokens"), ("outputTokens", "output_tokens"),
             ("reasoningTokens", "reasoning_tokens"))
    usage: dict[str, int] = {}
    for record in records:
        for source, name in names:
            value = record.get(source)
            if isinstance(value, int) and not isinstance(value, bool):
                usage[name] = usage.get(name, 0) + value
    return usage or None


class MspTransport:
    """A ``muse serve`` process holding the episode's session."""

    name = "msp"

    def __init__(
        self,
        *,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        model: str,
        stderr_path: Path,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.model = model
        self.stderr_path = stderr_path
        self.popen = popen
        self.session_id: str | None = None
        self.server_info: dict[str, Any] | None = None
        self.catalog: list[dict[str, Any]] | None = None
        self.starts = 0
        # The history session/resume returned when the host last reopened
        # the session (its userMessage items carry their turn's commandId).
        self.resumed_history: list[dict[str, Any]] = []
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
        self._process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._process.stdin.flush()

    def _refuse(self, message: dict[str, Any], refused: list[str]) -> None:
        """Refuse whatever the host asks of the client (approvals, input).

        The sealed host has no tool that could ask; a request would mean one
        exists, so it is refused and reported.
        """
        refused.append(str(message.get("method")))
        self._send({"jsonrpc": "2.0", "id": message["id"],
                    "error": {"code": -32601, "message": "not supported by TerminalWorld-MM"}})

    def _next(self, deadline: float) -> dict[str, Any] | None:
        """The next message, ``None`` past ``deadline``; EOFError on exit."""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = self._lines.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if line is None:
                raise EOFError("muse serve exited")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict):
                return message

    def _call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        notifications: list[dict[str, Any]] | None = None,
        refused: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send one request and wait for its response.

        Notifications that arrive meanwhile are kept in ``notifications``.
        Raises ``EOFError`` if the process exits and ``TimeoutError`` past
        ``timeout``.
        """
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self._next(deadline)
            if message is None:
                raise TimeoutError(method)
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
            if "method" in message and "id" in message:
                self._refuse(message, refused if refused is not None else [])
            elif "method" in message and notifications is not None:
                notifications.append(message)

    def _open(self) -> None:
        """Start the host and open (or resume) the episode's session."""
        self._spawn()
        try:
            init = self._call(
                "initialize",
                {"clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION}},
                timeout=HOST_READY_TIMEOUT_SECONDS,
            )
            if "error" in init:
                raise TransportUnavailable(f"initialize failed: {init['error']}")
            result = init.get("result") or {}
            self.server_info = {
                "server": result.get("serverInfo"),
                "schema": result.get("schema"),
                "sandbox": result.get("sandboxAvailability"),
                "durability": result.get("sessionDurability"),
            }
            self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            if self.catalog is None:
                listed = self._call("model/list", {}, timeout=HOST_READY_TIMEOUT_SECONDS)
                models = (listed.get("result") or {}).get("models")
                self.catalog = models if isinstance(models, list) else []
            if self.session_id is None:
                opened = self._call(
                    "session/start",
                    {
                        "commandId": uuid7(),
                        "workspaceRoot": str(self.cwd),
                        "modelId": self.model,
                        "approvalMode": "denyUnmatched",
                        "config": {"mcpServers": {}},
                    },
                    timeout=HOST_READY_TIMEOUT_SECONDS,
                )
            else:
                opened = self._call(
                    "session/resume",
                    {"commandId": uuid7(), "sessionId": self.session_id},
                    timeout=HOST_READY_TIMEOUT_SECONDS,
                )
            if "error" in opened:
                raise TransportUnavailable(f"opening the session failed: {opened['error']}")
            history = ((opened.get("result") or {}).get("history") or {}).get("items")
            self.resumed_history = history if isinstance(history, list) else []
            if self.session_id is None:
                session = (opened.get("result") or {}).get("session") or {}
                session_id = session.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise TransportUnavailable("session/start returned no sessionId")
                if session.get("modelId") != self.model:
                    raise TransportUnavailable(
                        f"session/start pinned model {session.get('modelId')!r}, not {self.model!r}"
                    )
                self.session_id = session_id
        except (EOFError, TimeoutError, OSError) as exc:
            tail = self._stderr_tail()
            self._kill()
            raise TransportUnavailable(
                f"muse serve did not start ({type(exc).__name__}: {exc}); stderr: {tail[-500:]}"
            ) from exc
        except TransportUnavailable:
            self._kill()
            raise

    def ensure_open(self) -> None:
        """A live host with the episode's session open."""
        if not self._alive():
            self._kill()
            self._open()

    def submission_landed(self, command_id: str) -> bool:
        """Restart the host and say whether a submitted turn reached the session.

        For a ``turn/start`` Muse answered with an error instead of accepting
        it (seen: "runtime command acknowledgement timed out" under heavy
        disk I/O): a new process stops whatever the old one still had in
        flight, and the history ``session/resume`` returns shows whether the
        turn's user message was recorded.
        """
        self._kill()
        self.ensure_open()
        return any(
            isinstance(item, dict)
            and item.get("kind") == "userMessage"
            and item.get("commandId") == command_id
            for item in self.resumed_history
        )

    def catalog_entry(self) -> dict[str, Any] | None:
        for entry in self.catalog or []:
            if isinstance(entry, dict) and entry.get("modelId") == self.model:
                return entry
        return None

    # -- turns -----------------------------------------------------------

    def _upload_video(self, path: Path, *, timeout: float) -> tuple[dict[str, Any], dict[str, Any]]:
        """Send one clip with ``media/upload``; its input part and a receipt."""
        assert self.session_id is not None
        data = path.read_bytes()
        mime = video_mime(path)
        upload_id = uuid7()
        chunks = max(1, -(-len(data) // MEDIA_CHUNK_BYTES))
        for index in range(chunks):
            piece = data[index * MEDIA_CHUNK_BYTES:(index + 1) * MEDIA_CHUNK_BYTES]
            response = self._call(
                "media/upload",
                {"commandId": uuid7(), "sessionId": self.session_id, "uploadId": upload_id,
                 "chunkIndex": index, "chunkCount": chunks, "totalBytes": len(data),
                 "mediaType": mime, "chunkBase64": base64.b64encode(piece).decode("ascii")},
                timeout=timeout,
            )
            if "error" in response:
                raise ValueError(f"media/upload refused the clip: {response['error']}")
        part = {"type": "video", "uploadId": upload_id, "mediaType": mime}
        return part, {"path": str(path), "bytes": len(data), "chunks": chunks, "media_type": mime}

    def interrupt(self, turn_id: str) -> None:
        """Ask the host to stop a running turn; best effort."""
        if self.session_id is None or not self._alive():
            return
        try:
            self._send({"jsonrpc": "2.0", "id": f"interrupt-{turn_id}", "method": "turn/interrupt",
                        "params": {"commandId": uuid7(), "sessionId": self.session_id,
                                   "turnId": turn_id}})
        except OSError:
            pass

    @staticmethod
    def _tool_item(message: dict[str, Any], turn_id: str | None) -> bool:
        """Whether a notification is a tool (or other forbidden) item of the turn."""
        if message.get("method") not in ("item/started", "item/completed"):
            return False
        item = (message.get("params") or {}).get("item") or {}
        if turn_id is not None and item.get("turnId") not in (None, turn_id):
            return False
        return str(item.get("kind")) in FORBIDDEN_ITEM_KINDS

    def run(
        self,
        text: str,
        image_paths: list[Path],
        *,
        timeout: float,
        video_paths: list[Path] | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[MuseTurn, list[dict[str, Any]]]:
        """One turn; returns it and the receipts of the clips it carried."""
        self.ensure_open()
        assert self.session_id is not None
        notifications: list[dict[str, Any]] = []
        refused: list[str] = []
        receipts: list[dict[str, Any]] = []
        started = time.monotonic()
        deadline = started + timeout
        command_id: str | None = None
        turn_id: str | None = None
        response: dict[str, Any] | None = None
        completed: dict[str, Any] | None = None
        timed_out = died = interrupted = False

        def watch(messages: list[dict[str, Any]]) -> None:
            # Stop the turn at its first tool item, before Muse asks the
            # model again.
            nonlocal interrupted
            if not interrupted and turn_id and any(self._tool_item(m, turn_id) for m in messages):
                interrupted = True
                self.interrupt(turn_id)
        try:
            parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
            parts += [image_part(path) for path in image_paths]
            for path in video_paths or []:
                part, receipt = self._upload_video(path, timeout=timeout)
                parts.append(part)
                receipts.append(receipt)
            command_id = uuid7()
            params: dict[str, Any] = {"commandId": command_id, "sessionId": self.session_id,
                                      "input": parts}
            if reasoning_effort:
                params["reasoningEffort"] = reasoning_effort
            response = self._call("turn/start", params, timeout=timeout,
                                  notifications=notifications, refused=refused)
            if "result" in response:
                turn_id = (response.get("result") or {}).get("turnId")
                watch(notifications)
                completed = self._find_completion(notifications, turn_id)
                while completed is None:
                    message = self._next(deadline)
                    if message is None:
                        timed_out = True
                        break
                    if "method" in message and "id" in message:
                        self._refuse(message, refused)
                        continue
                    if "method" in message:
                        notifications.append(message)
                        watch([message])
                        completed = self._find_completion([message], turn_id)
        except TimeoutError:
            timed_out = True
        except (EOFError, OSError, BrokenPipeError):
            died = True
        duration = time.monotonic() - started

        stderr = ""
        if timed_out and turn_id:
            self.interrupt(turn_id)
            settle = time.monotonic() + INTERRUPT_SETTLE_SECONDS
            try:
                while self._find_completion(notifications, turn_id) is None:
                    message = self._next(settle)
                    if message is None:
                        break
                    if "method" in message and "id" not in message:
                        notifications.append(message)
            except EOFError:
                pass
        if timed_out or died:
            stderr = self._stderr_tail()
            # A hung or dead host is not reused; the next turn starts a new
            # one on the same session.
            self._kill()
        turn = self._turn(turn_id, response, completed, notifications, refused,
                          duration, stderr, timed_out, died)
        return dataclasses.replace(
            turn, interrupted_at_tool_call=interrupted, command_id=command_id
        ), receipts

    @staticmethod
    def _find_completion(
        notifications: list[dict[str, Any]], turn_id: str | None
    ) -> dict[str, Any] | None:
        for message in notifications:
            params = message.get("params") or {}
            if message.get("method") == "turn/completed" and params.get("turnId") == turn_id:
                return params
        return None

    def _turn(
        self,
        turn_id: str | None,
        response: dict[str, Any] | None,
        completed: dict[str, Any] | None,
        notifications: list[dict[str, Any]],
        refused: list[str],
        duration: float,
        stderr: str,
        timed_out: bool,
        died: bool,
    ) -> MuseTurn:
        final: str | None = None
        last: str | None = None
        kinds: list[str] = []
        tool_calls: list[str] = [f"client:{method}" for method in refused]
        usage_records: list[dict[str, Any]] = []
        models: list[str] = []
        reasoning = 0
        thoughts: list[str] = []
        summaries: list[str] = []
        native_answers = 0
        rejected: list[tuple[str, str]] = []
        started_tools: dict[str, str] = {}
        settled_tools: set[str] = set()
        for message in notifications:
            params = message.get("params") or {}
            method = message.get("method")
            if method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                if turn_id is not None and item.get("turnId") not in (None, turn_id):
                    continue
                kind = str(item.get("kind"))
                item_id = str(item.get("itemId"))
                if method == "item/started":
                    if kind == "toolCall":
                        started_tools[item_id] = str(item.get("tool"))
                    elif kind in FORBIDDEN_ITEM_KINDS:
                        tool_calls.append(f"{kind}:{item_id}")
                    continue
                kinds.append(kind)
                if kind == "agentMessage" and isinstance(item.get("text"), str):
                    last = item["text"]
                    if item.get("messagePhase") in (None, "finalAnswer"):
                        final = item["text"]
                elif kind == "reasoning":
                    reasoning += 1
                    if isinstance(item.get("text"), str) and item["text"]:
                        thoughts.append(item["text"])
                    summary = item.get("summary")
                    if isinstance(summary, list):
                        summaries.extend(str(part) for part in summary if part)
                elif kind == "toolCall":
                    settled_tools.add(item_id)
                    tool = str(item.get("tool"))
                    match = UNKNOWN_TOOL_OUTPUT.fullmatch(str(item.get("visibleOutput") or ""))
                    if item.get("status") == "failed" and match and match.group("tool") == tool:
                        rejected.append((str(item.get("callId")), tool))
                    else:
                        tool_calls.append(f"toolCall:{item_id}:{tool}:{item.get('status')}")
                elif kind in FORBIDDEN_ITEM_KINDS:
                    tool_calls.append(f"{kind}:{item_id}")
            elif method == "session/tokenUsage" and params.get("turnId") in (None, turn_id):
                if isinstance(params.get("usage"), dict):
                    usage_records.append(params["usage"])
                if params.get("finishReason") == "tool_calls":
                    native_answers += 1
                if isinstance(params.get("modelId"), str):
                    models.append(params["modelId"])
        # A tool item that never settled cannot be shown to have been
        # refused, so it counts as one that ran.
        for item_id, tool in started_tools.items():
            if item_id not in settled_tools:
                tool_calls.append(f"toolCall:{item_id}:{tool}:unsettled")
        return MuseTurn(
            turn_id=turn_id,
            terminal=(completed or {}).get("terminal"),
            message=final if final is not None else last,
            item_kinds=tuple(dict.fromkeys(kinds)),
            tool_calls=tuple(dict.fromkeys(tool_calls)),
            rpc_error=(response or {}).get("error"),
            turn_error=(completed or {}).get("error"),
            usage=summarize_usage(usage_records),
            models=tuple(dict.fromkeys(models)),
            reasoning_items=reasoning,
            duration_seconds=duration,
            stderr=stderr,
            timed_out=timed_out,
            transport_failure=died,
            thinking_text="\n\n".join(thoughts),
            thinking_summary="\n\n".join(summaries),
            model_calls=len(usage_records),
            native_call_answers=native_answers,
            rejected_calls=tuple(rejected),
        )

    def describe(self) -> dict[str, Any]:
        return {"starts": self.starts, "server": self.server_info,
                "catalog_entry": self.catalog_entry()}

    def close(self) -> None:
        process = self._process
        if process is not None and process.poll() is None and process.stdin is not None:
            try:
                process.stdin.close()
                process.wait(timeout=HOST_EXIT_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._kill()
