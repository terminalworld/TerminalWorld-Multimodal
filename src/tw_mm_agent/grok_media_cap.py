"""Per-request image cap for Grok Build on Amazon Bedrock, as a loopback relay.

Bedrock refuses a Grok 4.7 request that carries more than 100 images ("Request
contains 101 image inputs but this model supports at most 100") or more than
60 MiB of media after its own processing ("media inputs total 81 MiB after
processing (64 objects), above the 60 MiB this model accepts in one
request"). Grok Build's image budget (:mod:`tw_mm_agent.grok_media`) counts
only the serialized request: terminal screenshots are about 100 KB, so a long
pixel episode reached 100 images at about 10 MB, far below Grok's 47 MiB
trigger, and every later request failed (2026-10-26: 15 of the first 19
episodes).

This is the Grok counterpart of Kimi's ``agent_runtime/kimi/media_cap.cjs``,
which applies Claude Code's item cut to the images Kimi Code is about to
send. ``grok`` is a native binary, so instead of a ``fetch`` preload its
model endpoint is pointed at this relay on the loopback interface: every
request passes through, the cut is applied to its JSON body, and it is sent
on to Bedrock over HTTPS unchanged otherwise.

1. **Item cap** (Claude Code's item part, ``claude_media.stripped_indices``):
   walking the images oldest first, once more than ``item_limit`` are in the
   window the oldest are left out until ``slack`` fewer remain, so the cut
   does not move with every new image. Text parts stay, and so do the notes
   Grok put where its own budget removed an image.
2. **Processed size.** Bedrock's processed size is not the encoded size (82
   screenshots of 6.7 MB on disk were "62 MiB after processing") and no
   formula fitted the two cases seen, so it is not predicted. A refusal
   reports Bedrock's own measurement; the relay lowers the item limit to what
   fits ``SIZE_TARGET_FRACTION`` of the stated limit at the measured average
   per image, cuts, and sends the request again. The lower limit stays.
3. **Refusal recovery (Grok opt-in only).** For ``Input is too long`` or
   an explicit processed-media-budget refusal, remove the oldest quarter of the images still
   sent and retry, preserving the newest image-bearing message in full.
   The lowered count and removed identities persist. This shares the same
   three-retry ceiling with measured-size recovery and makes no claim to
   measure Bedrock's processed MiB. Other relay users leave this disabled.

An image left out once stays out, and the set is kept in ``state_path``
across grok restarts. Kimi keys an image by its data URL and the number of
earlier copies, which holds because Kimi Code drops every copy of a URL at
once; Grok drops single old images, and identical terminal screenshots are
common, so a later copy would take an evicted one's key. Grok replaces an
image in place with its note, so an image is keyed by its message (the
message's first text), its position in the message and its data URL. Each model request's counts are appended
to ``log_path``; the runtime reads them after every turn and names the steps
whose images the model no longer sees, as it does for Grok's own cut.

Mistral Vibe uses the same relay (``mistral_runtime``): Mistral's API refuses a
request carrying more than 100 images in all, and Vibe sends every earlier
image again with each request.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from tw_mm_agent.claude_media import MEDIA_ITEM_SLACK


# Bedrock's per-request image count for Grok 4.7 (and Kimi K3).
BEDROCK_MEDIA_ITEM_LIMIT = 100
# A processed-size refusal is answered by keeping this share of the limit.
SIZE_TARGET_FRACTION = 0.75
MAX_SIZE_RETRIES = 3
MEDIA_LOG_FILENAME = "media-cap.jsonl"
MEDIA_STATE_FILENAME = "media-cap-state.json"
_MEDIA_SIZE_ERROR = re.compile(
    r"media inputs total ([\d.]+) MiB after processing \((\d+) objects?\), above the ([\d.]+) MiB",
    re.IGNORECASE,
)
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding",
})
_UPSTREAM_TIMEOUT_SECONDS = 1800.0
_BUFFER_BYTES = 64 * 1024


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def cut(ids: list[str], capped: set[str], limit: int, slack: int) -> set[str]:
    """Add to ``capped`` the ids the window walk leaves out (the item part of
    ``claude_media.stripped_indices``, run over the ids not left out before)."""
    if limit <= 0:
        return capped
    keep = max(0, limit - slack)
    window: list[str] = []
    for key in ids:
        if key in capped:
            continue
        window.append(key)
        if len(window) > limit:
            drop = len(window) - keep
            capped.update(window[:drop])
            del window[:drop]
    return capped


def image_parts(body: dict[str, Any]) -> list[tuple[list[Any], dict[str, Any], str]]:
    """(container, part, key) for every inline image, oldest first.

    Responses requests carry ``input_image`` parts with a string ``image_url``
    in ``input``; Chat Completions requests carry ``image_url`` parts with a
    ``{"url": ...}`` object in ``messages``. The key is the message's first
    text, the part's position in the message and its URL.
    """
    found: list[tuple[list[Any], dict[str, Any], str]] = []
    for name in ("input", "messages"):
        items = body.get(name)
        if not isinstance(items, list):
            continue
        for item in items:
            content = item.get("content") if isinstance(item, dict) else None
            if not isinstance(content, list):
                continue
            anchor = next((str(part.get("text") or "") for part in content
                           if isinstance(part, dict) and part.get("type") in ("input_text", "text")), "")
            for position, part in enumerate(content):
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "input_image" and isinstance(part.get("image_url"), str):
                    url = part["image_url"]
                elif part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                    url = str(part["image_url"].get("url") or "")
                else:
                    continue
                found.append((content, part, f"{_digest(anchor)}:{position}:{_digest(url)}"))
    return found


class MediaCap:
    """Which images a request may still carry, and the limit they are cut to."""

    def __init__(
        self,
        *,
        item_limit: int = BEDROCK_MEDIA_ITEM_LIMIT,
        slack: int = MEDIA_ITEM_SLACK,
        state_path: Path | None = None,
    ) -> None:
        self.item_limit = item_limit
        self.slack = slack
        self.state_path = state_path
        self.size_limit: int | None = None
        self.capped: set[str] = set()
        self._lock = threading.Lock()
        self._load()

    @property
    def limit(self) -> int:
        if self.size_limit is None:
            return self.item_limit
        return min(self.item_limit, self.size_limit)

    @property
    def effective_slack(self) -> int:
        # A limit lowered for size keeps the same proportion of headroom.
        return min(self.slack, max(1, self.limit // 5))

    @property
    def keep(self) -> int:
        """Images one observation may carry without being cut by its own request."""
        return max(1, self.limit - self.effective_slack)

    def apply(self, body: dict[str, Any]) -> tuple[bool, dict[str, int]]:
        """Remove the left-out image parts from ``body``; return whether it changed."""
        parts = image_parts(body)
        ids = [key for _, _, key in parts]
        with self._lock:
            before = len(self.capped)
            cut(ids, self.capped, self.limit, self.effective_slack)
            if len(self.capped) != before:
                self._save()
            gone = [index for index, key in enumerate(ids) if key in self.capped]
        for index in gone:
            container, part, _ = parts[index]
            container[:] = [other for other in container if other is not part]
        counts = {"images": len(parts), "stripped": len(gone), "sent": len(parts) - len(gone)}
        return bool(gone), counts

    def shrink_for_size(self, total_mib: float, objects: int, limit_mib: float) -> bool:
        """Lower the limit after a processed-size refusal; return whether it fell."""
        if objects <= 0 or total_mib <= 0:
            return False
        per_image = total_mib / objects
        fits = max(1, int(limit_mib * SIZE_TARGET_FRACTION / per_image))
        with self._lock:
            if fits >= self.limit:
                fits = max(1, self.limit - max(1, self.limit // 5))
            if fits >= self.limit:
                return False
            self.size_limit = fits
            self._save()
        return True

    def shrink_for_input_length(self, body: dict[str, Any]) -> bool:
        """Drop a quarter of remaining images, protecting the newest image message.

        Grok-only recovery for Bedrock's size refusal without measurements.
        ``body`` must be the original request, before ``apply`` removed parts:
        image identities include their original position within each message.
        No image bytes, text, reasoning, or tool decisions are rewritten.
        """
        parts = image_parts(body)
        if not parts:
            return False
        newest = parts[-1][0]
        with self._lock:
            remaining = [(container, key) for container, _, key in parts if key not in self.capped]
            older = [key for container, key in remaining if container is not newest]
            if not older:
                return False
            drop = min(len(older), (len(remaining) + 3) // 4)
            self.capped.update(older[:drop])
            self.size_limit = min(self.limit, len(remaining) - drop)
            self._save()
        return True

    def summary(self) -> dict[str, Any]:
        return {"item_limit": self.item_limit, "size_limit": self.size_limit,
                "slack": self.slack, "capped_images": len(self.capped)}

    def _load(self) -> None:
        if self.state_path is None:
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.capped = {str(key) for key in state.get("capped", [])}
        size_limit = state.get("size_limit")
        self.size_limit = int(size_limit) if isinstance(size_limit, int) else None

    def _save(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.write_text(
                json.dumps({"capped": sorted(self.capped), "size_limit": self.size_limit}),
                encoding="utf-8",
            )
        except OSError:
            pass


def tool_choice_side_request(body: dict[str, Any]) -> bool:
    """Grok's session-title side request names its tool; the model's turns do not."""
    return body.get("tool_choice") is not None


def size_refusal(text: str) -> tuple[float, int, float] | None:
    """Bedrock's processed-size measurement from a refusal, if it is one."""
    match = _MEDIA_SIZE_ERROR.search(text)
    if match is None:
        return None
    return float(match.group(1)), int(match.group(2)), float(match.group(3))


def input_length_refusal(text: str) -> bool:
    """Only the observed Bedrock error, not arbitrary 400/context/auth errors."""
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(error, dict):
        return False
    message = error.get("message")
    return isinstance(message, str) and message.strip().lower().rstrip(".") == "input is too long"


def media_budget_refusal(text: str) -> bool:
    """Only explicit Bedrock media-budget errors, not arbitrary HTTP 400s."""
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        return False
    message = error["message"].strip().lower().rstrip(".")
    return (message == "media inputs exceed the encoded media budget after processing"
            or _MEDIA_SIZE_ERROR.search(message) is not None)


class MediaCapRelay:
    """A loopback HTTP endpoint that caps each request's images and forwards it."""

    def __init__(
        self,
        upstream_base_url: str,
        cap: MediaCap,
        log_path: Path,
        *,
        side_request: Callable[[dict[str, Any]], bool] = tool_choice_side_request,
        rewrite_request: Callable[[dict[str, Any]], None] | None = None,
        recover_input_too_long: bool = False,
    ) -> None:
        parsed = urlparse(upstream_base_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError(f"upstream must be an http(s) URL, got {upstream_base_url!r}")
        self.upstream = parsed
        self.cap = cap
        self.log_path = log_path
        # Requests that are not the model's turns: logged, but not read as turns.
        self.side_request = side_request
        # Applied to every request body before the cut (Mistral: tool_choice).
        # Without it a request goes on byte for byte unless the cut changes it.
        self.rewrite_request = rewrite_request
        # Explicitly enabled by Grok only; shared users (Mistral) keep their
        # existing request/error handling, including processed-size recovery.
        self.recover_input_too_long = recover_input_too_long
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
        """The URL the harness is configured with: the upstream's path on the relay."""
        return f"http://127.0.0.1:{self.port}{self.upstream.path.rstrip('/')}"

    def start(self) -> "MediaCapRelay":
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
        parsed: Any = None
        if client.command == "POST" and raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
        is_json = isinstance(parsed, dict)
        headers = {name: value for name, value in client.headers.items() if name.lower() not in _HOP_BY_HOP}
        headers["Host"] = self.upstream.netloc
        headers["Accept-Encoding"] = "identity"
        # A side request (Grok's session title) is not one of the model's turns.
        side = is_json and self.side_request(parsed)
        attempt = 0
        while True:
            counts: dict[str, int] | None = None
            body: dict[str, Any] | None = None
            payload = raw
            if is_json:
                # Every attempt cuts the request as grok sent it.
                body = json.loads(raw)
                if self.rewrite_request is not None:
                    self.rewrite_request(body)
                changed, counts = self.cap.apply(body)
                if changed or self.rewrite_request is not None:
                    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            connection = self._connection()
            try:
                connection.request(client.command, client.path, body=payload or None,
                                   headers={**headers, "Content-Length": str(len(payload))})
                response = connection.getresponse()
            except OSError as exc:
                connection.close()
                self._reply(client, 502, {"Content-Type": "application/json"},
                            json.dumps({"error": {"message": f"media cap relay: {exc}"}}).encode())
                return
            refusal = None
            if response.status == 400 and body is not None and attempt < MAX_SIZE_RETRIES:
                error_body = response.read()
                error_text = error_body.decode("utf-8", "replace")
                refusal = size_refusal(error_text)
                input_length = self.recover_input_too_long and not side and input_length_refusal(error_text)
                media_budget = self.recover_input_too_long and not side and media_budget_refusal(error_text)
                before_cut = len(self.cap.capped)
                if media_budget or input_length:
                    shrunk = self.cap.shrink_for_input_length(parsed)
                elif refusal is not None:
                    shrunk = self.cap.shrink_for_size(*refusal)
                else:
                    shrunk = False
                if not shrunk:
                    connection.close()
                    if counts is not None:
                        self._record({**counts, "side": side, "status": 400, "size_retries": attempt,
                                      "limit": self.cap.limit})
                    self._reply(client, 400, dict(response.getheaders()), error_body)
                    return
                connection.close()
                if counts is not None:
                    recovery = ({"media_budget_recovery": True} if media_budget else
                                {"input_length_recovery": True} if input_length else
                                {"size_refusal": list(refusal)})
                    self._record({**counts, "side": side, "status": 400, **recovery,
                                  "removed_images": len(self.cap.capped) - before_cut,
                                  "limit": self.cap.limit, "retrying": True})
                attempt += 1
                continue
            if counts is not None:
                self._record({**counts, "side": side, "status": response.status, "size_retries": attempt,
                              "limit": self.cap.limit})
            self._stream(client, response)
            connection.close()
            return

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
    def _stream(client: BaseHTTPRequestHandler, response: http.client.HTTPResponse) -> None:
        """Relay status, headers and body as they arrive (streamed events included)."""
        client.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in _HOP_BY_HOP:
                client.send_header(name, value)
        client.send_header("Transfer-Encoding", "chunked")
        client.send_header("Connection", "close")
        client.end_headers()
        while True:
            chunk = response.read1(_BUFFER_BYTES)
            if not chunk:
                break
            client.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            client.wfile.flush()
        client.wfile.write(b"0\r\n\r\n")
        client.wfile.flush()
        client.close_connection = True


class MediaCapLog:
    """Reads the relay's per-request lines that belong to the model's turns."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0

    def read_new(self, *, include_retries: bool = False) -> list[dict[str, Any]]:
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
            if (isinstance(row, dict) and not row.get("side")
                    and (include_retries or not row.get("retrying"))):
                rows.append(row)
        return rows


def as_budget_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The relay's lines in the shape of Grok's own budget lines: what a
    request still carried after both cuts is what the model still sees."""
    return [{"inline_images": row.get("images", 0), "images_remaining": row.get("sent", 0),
             "evicted": row.get("stripped", 0), "relay_limit": row.get("limit"),
             "status": row.get("status")} for row in rows]


def count_rejection(paths: list[Path], keep: int) -> dict[str, int] | None:
    """A rejection record when one observation has more images than a request keeps."""
    if len(paths) <= keep:
        return None
    return {"attached_images": len(paths), "maximum_images": keep}


def count_rejection_note(rejection: dict[str, int]) -> str:
    return (
        f"\n\nThe {rejection['attached_images']} image observation(s) of this result "
        f"were not attached: one request can carry at most {rejection['maximum_images']} "
        "new images. The tool call itself completed as reported above. Request "
        f"fewer images ({rejection['maximum_images']} or fewer: a smaller k, a shorter "
        "start_time/end_time range or a lower frame_fps)."
    )
