"""ZCode's GLM requests on Mistral's La Plateforme, through a loopback relay.

Mistral serves GLM-5.3-Flash as ``zai-glm-5-3-flash`` and bills the Mistral
key. ZCode keeps running its own model (``GLM-5.3-Flash``: its catalogue
entry, reasoning levels and media budget, exactly as on Z.ai) and speaks
OpenAI Chat Completions to the relay; the relay makes each request one
Mistral accepts and each streamed answer one ZCode can read. Measured
2026-11-02 (ZCode 0.16.9 captured offline, then Mistral):

* **Request.** ZCode sends ``thinking``, ``enable_thinking``,
  ``reasoning_effort`` and ``reasoning`` together. Mistral refuses the
  first, second and fourth (HTTP 422 ``extra_forbidden``) and validates
  ``reasoning_effort`` (none, minimal, low, medium, high, xhigh, max), which
  is kept as ZCode set it. The model is renamed to Mistral's id.
* **History.** ZCode returns earlier answers with their thinking in
  ``reasoning_content`` (422 at Mistral); the relay passes it as Mistral's
  own thinking chunk, so the model keeps seeing its earlier reasoning.
* **Stream.** Mistral streams ``delta.content`` as a list of chunks
  (``{"type": "thinking", "thinking": [{"type": "text", ...}]}`` and
  ``{"type": "text", ...}``); ZCode's parser takes a string only ("expected
  string, received array"). The relay turns thinking into
  ``reasoning_content`` and text into ``content``, the shape Z.ai streams.
* **Images.** Mistral took 500 small images in one GLM request and failed
  1000 with a 503; ZCode's own media budget (40 MiB of base64) keeps a
  request well under 500 screenshots, so the relay's cut at
  ``MISTRAL_GLM_MEDIA_ITEM_LIMIT`` is only a guard. ZCode drops old images
  silently, and so does this guard: the model sees what it would see on
  Z.ai.

* **Function calls.** ZCode declares no tool, and Z.ai never answers such a
  request with a function call (0 tool events in 5,727 GLM turns there), but
  Mistral parses GLM's call syntax into ``tool_calls`` anyway: 7 of 5,370
  turns (2026-11-02/03), each reported by ZCode as a tool event, which ends
  the episode. The relay sets ``tool_choice: "none"``, Mistral's own option
  for "answer in text", so a request behaves as it does on Z.ai. ZCode, its
  prompts and the episode's checks are unchanged.

Errors (402 budget exhausted, 422, 429, 503) pass back unchanged, so ZCode
attributes them as it does Z.ai's. Every request is logged (images, cut,
status, the model Mistral says answered) for the runtime, which refuses an
answer from any other model.
"""

from __future__ import annotations

import http.client
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tw_mm_agent.grok_media_cap import MediaCap


# Keys of ZCode's request that Mistral refuses as extra inputs.
MISTRAL_REFUSED_KEYS = ("thinking", "enable_thinking", "reasoning")
# A guard far above what ZCode's media budget lets through (see above).
MISTRAL_GLM_MEDIA_ITEM_LIMIT = 500
RELAY_LOG_FILENAME = "mistral-relay.jsonl"
RELAY_STATE_FILENAME = "mistral-relay-state.json"
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding",
})
_UPSTREAM_TIMEOUT_SECONDS = 1800.0
_BUFFER_BYTES = 64 * 1024


def thinking_chunk(text: str) -> dict[str, Any]:
    return {"type": "thinking", "thinking": [{"type": "text", "text": text}]}


def _assistant_content(message: dict[str, Any]) -> None:
    """Fold ``reasoning_content`` into the content as Mistral's thinking chunk."""
    reasoning = message.pop("reasoning_content", None)
    if not isinstance(reasoning, str) or not reasoning:
        return
    content = message.get("content")
    parts: list[Any] = [thinking_chunk(reasoning)]
    if isinstance(content, str):
        if content:
            parts.append({"type": "text", "text": content})
    elif isinstance(content, list):
        parts.extend(content)
    message["content"] = parts


def to_mistral_request(body: dict[str, Any], wire_model: str) -> dict[str, Any]:
    """Rewrite one ZCode Chat Completions request for Mistral, in place."""
    body["model"] = wire_model
    for key in MISTRAL_REFUSED_KEYS:
        body.pop(key, None)
    # No function call, as on Z.ai (see the module docstring).
    body["tool_choice"] = "none"
    for message in body.get("messages") or []:
        if isinstance(message, dict) and message.get("role") == "assistant":
            _assistant_content(message)
    return body


def split_content(content: Any) -> tuple[str | None, str | None]:
    """(thinking, text) of a Mistral content value: a string or a chunk list."""
    if content is None or isinstance(content, str):
        return None, content
    thinking: list[str] = []
    text: list[str] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "thinking":
            for inner in part.get("thinking") or []:
                if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                    thinking.append(inner["text"])
                elif isinstance(inner, str):
                    thinking.append(inner)
        elif part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
    return ("".join(thinking) if thinking else None), ("".join(text) if text else None)


def to_zcode_message(message: dict[str, Any]) -> dict[str, Any]:
    """Mistral's delta (or message) as Z.ai streams it: string content, thinking apart."""
    if "content" not in message or isinstance(message.get("content"), str):
        return message
    thinking, text = split_content(message.get("content"))
    out = {key: value for key, value in message.items() if key != "content"}
    if thinking is not None:
        out["reasoning_content"] = thinking
    out["content"] = text if text is not None else ""
    return out


def to_zcode_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
    """One streamed (``delta``) or whole (``message``) completion, for ZCode."""
    for choice in chunk.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        for key in ("delta", "message"):
            if isinstance(choice.get(key), dict):
                choice[key] = to_zcode_message(choice[key])
    return chunk


class MistralGlmRelay:
    """A loopback endpoint that turns ZCode's requests into Mistral's and back."""

    def __init__(
        self,
        upstream_base_url: str,
        *,
        wire_model: str,
        log_path: Path,
        cap: MediaCap | None = None,
    ) -> None:
        parsed = urlparse(upstream_base_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError(f"upstream must be an http(s) URL, got {upstream_base_url!r}")
        self.upstream = parsed
        self.wire_model = wire_model
        self.log_path = log_path
        self.cap = cap
        self._log_lock = threading.Lock()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # noqa: D401 - silence
                pass

            def do_POST(self) -> None:
                relay._handle(self)

            def do_GET(self) -> None:
                relay._handle(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]

    @property
    def base_url(self) -> str:
        """The URL ZCode is configured with: the upstream's path on the relay."""
        return f"http://127.0.0.1:{self.port}{self.upstream.path.rstrip('/')}"

    def start(self) -> "MistralGlmRelay":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _record(self, entry: dict[str, Any]) -> None:
        with self._log_lock, self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"timestamp": time.time(), **entry}) + "\n")

    def _connection(self) -> http.client.HTTPConnection:
        port = self.upstream.port
        if self.upstream.scheme == "https":
            return http.client.HTTPSConnection(
                self.upstream.hostname, port or 443, timeout=_UPSTREAM_TIMEOUT_SECONDS,
                context=ssl.create_default_context(),
            )
        return http.client.HTTPConnection(self.upstream.hostname, port or 80, timeout=_UPSTREAM_TIMEOUT_SECONDS)

    def _handle(self, client: BaseHTTPRequestHandler) -> None:
        length = int(client.headers.get("Content-Length") or 0)
        raw = client.rfile.read(length) if length else b""
        body: Any = None
        if client.command == "POST" and raw:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = None
        entry: dict[str, Any] = {"path": client.path}
        payload = raw
        if isinstance(body, dict):
            to_mistral_request(body, self.wire_model)
            if self.cap is not None:
                _, counts = self.cap.apply(body)
                entry.update(counts)
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {name: value for name, value in client.headers.items() if name.lower() not in _HOP_BY_HOP}
        headers["Host"] = self.upstream.netloc
        headers["Accept-Encoding"] = "identity"
        connection = self._connection()
        try:
            connection.request(client.command, client.path, body=payload or None,
                               headers={**headers, "Content-Length": str(len(payload))})
            response = connection.getresponse()
        except OSError as exc:
            connection.close()
            self._record({**entry, "status": 502, "error": str(exc)[:300]})
            self._reply(client, 502, {"Content-Type": "application/json"},
                        json.dumps({"error": {"message": f"mistral relay: {exc}"}}).encode())
            return
        models: set[str] = set()

        def record() -> None:
            # Before the reply's last byte: the runtime reads the log as soon
            # as zcode has the whole answer.
            self._record({**entry, "status": response.status, "models": sorted(models)})

        try:
            content_type = (response.getheader("Content-Type") or "").lower()
            if response.status == 200 and "text/event-stream" in content_type:
                self._stream(client, response, models, before_end=record)
            elif response.status == 200 and "json" in content_type:
                data = response.read()
                try:
                    message = json.loads(data)
                    if isinstance(message, dict):
                        if isinstance(message.get("model"), str):
                            models.add(message["model"])
                        data = json.dumps(to_zcode_chunk(message), ensure_ascii=False).encode("utf-8")
                except json.JSONDecodeError:
                    pass
                record()
                self._reply(client, 200, dict(response.getheaders()), data)
            else:
                # Refusals go back as Mistral sent them; ZCode attributes them.
                data = response.read()
                entry["error"] = data[:500].decode("utf-8", "replace")
                record()
                self._reply(client, response.status, dict(response.getheaders()), data)
        finally:
            connection.close()

    @staticmethod
    def _reply(client: BaseHTTPRequestHandler, status: int, headers: dict[str, str], data: bytes) -> None:
        client.send_response(status)
        for name, value in headers.items():
            if name.lower() not in _HOP_BY_HOP:
                client.send_header(name, value)
        client.send_header("Content-Length", str(len(data)))
        client.send_header("Connection", "close")
        client.end_headers()
        client.wfile.write(data)
        client.close_connection = True

    @staticmethod
    def _rewrite_line(line: bytes, models: set[str]) -> bytes:
        stripped = line.strip()
        if not stripped.startswith(b"data:"):
            return line
        data = stripped[5:].strip()
        if not data or data == b"[DONE]":
            return line
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            return line
        if not isinstance(chunk, dict):
            return line
        if isinstance(chunk.get("model"), str):
            models.add(chunk["model"])
        ending = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
        return b"data: " + json.dumps(to_zcode_chunk(chunk), ensure_ascii=False).encode("utf-8") + ending

    def _stream(self, client: BaseHTTPRequestHandler, response: http.client.HTTPResponse,
                models: set[str], before_end: Any = None) -> None:
        """Relay the event stream line by line, each data line rewritten for ZCode."""
        client.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in _HOP_BY_HOP:
                client.send_header(name, value)
        client.send_header("Transfer-Encoding", "chunked")
        client.send_header("Connection", "close")
        client.end_headers()
        pending = b""

        def send(data: bytes) -> None:
            if data:
                client.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                client.wfile.flush()

        while True:
            chunk = response.read1(_BUFFER_BYTES)
            if not chunk:
                break
            pending += chunk
            *lines, pending = pending.split(b"\n")
            send(b"".join(self._rewrite_line(line + b"\n", models) for line in lines))
        if pending:
            send(self._rewrite_line(pending, models))
        if before_end is not None:
            before_end()
        client.wfile.write(b"0\r\n\r\n")
        client.wfile.flush()
        client.close_connection = True


class RelayLog:
    """The relay's request lines the runtime has not read yet."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0

    def read_new(self) -> list[dict[str, Any]]:
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.offset += end + 1
        rows = []
        for line in data[: end + 1].splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows
