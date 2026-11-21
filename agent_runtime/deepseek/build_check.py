"""Image build gate: the bundled dsh boots the sealed profile and sends what we expect.

Run once while building the DeepSeek agent image, so a harness release that
brings a tool back, adds a row nobody reviewed, sends request fields we have
not seen, injects text beside our system prompt, or keeps its session where
the session mirror does not look fails the build rather than every episode.
Uses the runtime's own containment patch, so what is checked is exactly what
an episode will launch.

1. ``--dump-config`` of ``sdk-minimal`` plus the patch: every row is either
   one the patch disables (and is disabled) or one of the reviewed rows that
   stay on (``ENABLED_ROWS``); the attachment store keeps its shipped image
   limit.
2. One turn with an image against a fake DeepSeek endpoint on loopback: the
   request carries no ``tools``, only our system prompt, no field outside
   the ones reviewed, and beside our own text only the harness's image label
   and its working-directory line.
3. The session, copied out by the session mirror (``TreeMirror``) without the
   profile or the key, is put back in a fresh home (``restore_tree``) and
   continued there with ``resume_session``: the next request carries the
   first turn, its image and the new text.

Booting the profile has a further purpose. The bundled ``dsh`` is a
pkg-style single executable that unpacks its native addons (``sharp``, used
by the attachment store) into ``$HOME/.cache/pkg`` the first time they
load. The agent container runs on a read-only root with ``noexec`` tmpfs
mounts, where that unpacking cannot happen, so the build runs this check
with the agent user's HOME and ships the populated cache inside the image.

No request leaves the build container and no real API key is involved.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from deepseek_harness import DeepSeekHarness
from deepseek_harness_runtime import bundled_runtime_path, resolve_bundled_launch_args

from tw_mm_agent.deepseek_profile import (
    DISABLED_ROWS,
    ENABLED_ROWS,
    HARNESS_VERSION,
    render_profile_patch,
)
from tw_mm_agent.deepseek_runtime import PROFILE, PROVIDER, dsh_session_paths
from tw_mm_agent.session_store import TreeMirror, restore_tree


MARKER = "TW-MM-BUILD-CHECK-INSTRUCTIONS"
MODEL = "deepseek-flash"
API_KEY = "sk-build-check-deepseek"
SESSION_ID = "tw-mm-buildcheck0001"
FIRST_TEXT = "Build check: first turn."
RESTORED_TEXT = "Build check: restored turn."
REPLY = json.dumps({"tool": "finish", "arguments": {}, "reason": "build check"})
# The Messages request fields the pinned harness sends; anything else (a
# tool list, a server-side search declaration, a session-log upload) fails.
REQUEST_FIELDS = {"max_tokens", "messages", "model", "output_config", "stream", "system", "thinking"}
IMAGE_LABEL_PREFIX = "Image sha256:"
RUNTIME_CONTEXT_PREFIX = "Current runtime context."
WORKING_DIRECTORY_LINE = "Current working directory: "


def _row_blocks(dump: str) -> dict[str, list[str]]:
    """Split a ``--dump-config`` listing into the text of each ``- id:`` row."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in dump.splitlines():
        if line.startswith("- id: "):
            current = line[len("- id: "):].strip()
            blocks.setdefault(current, []).append("")
        elif current is not None and not line.startswith("- ") and not line.startswith("#"):
            blocks[current][-1] += line + "\n"
    return blocks


def check_composition(home: Path, patch: Path) -> None:
    argv = [*resolve_bundled_launch_args(), "--profile", PROFILE, "--patch", str(patch), "--dump-config"]
    dump = subprocess.run(
        argv, check=True, capture_output=True, text=True, timeout=300,
        env={**os.environ, "DSH_HOME": str(home)},
    ).stdout
    blocks = _row_blocks(dump)
    duplicated = sorted(row for row, texts in blocks.items() if len(texts) > 1)
    if duplicated:
        raise SystemExit(f"rows composed more than once: {duplicated}")
    unknown = sorted(set(blocks) - set(DISABLED_ROWS) - set(ENABLED_ROWS))
    if unknown:
        raise SystemExit(f"composed rows nobody reviewed (disable or list them): {unknown}")
    for row in DISABLED_ROWS:
        if row not in blocks:
            raise SystemExit(f"row {row} missing from the composed profile")
        if "disabled: true" not in blocks[row][0]:
            raise SystemExit(f"row {row} is still enabled in the composed profile")
    for row in ENABLED_ROWS:
        if row not in blocks:
            raise SystemExit(f"row {row} missing from the composed profile")
        if "disabled: true" in blocks[row][0]:
            raise SystemExit(f"row {row} is unexpectedly disabled")
    if "maxImagesPerMessage" in blocks["attachment-local"][0]:
        raise SystemExit("the attachment store's image limit is overridden; it must stay as shipped")
    print("sealed sdk-minimal profile composes:", len(blocks), "rows,", len(DISABLED_ROWS), "disabled")


def _png(width: int = 96, height: int = 64) -> bytes:
    rows = b"".join(b"\0" + bytes((x * 5 + y * 3) % 256 for x in range(width)) for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class FakeDeepSeek:
    """A Messages + Files endpoint on loopback that answers every turn with REPLY."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                outer.requests.append({"method": "GET", "path": self.path})
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body: Any = json.loads(raw)
                except ValueError:
                    body = None
                outer.requests.append({"method": "POST", "path": self.path, "body": body})
                if not self.path.rstrip("/").endswith("/v1/messages"):
                    # Files API uploads are refused, so images go inline.
                    self.send_response(404)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"not served by the build check"}}')
                    return
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                events = [
                    ("message_start", {"type": "message_start", "message": {
                        "id": "msg_build_check", "type": "message", "role": "assistant", "model": MODEL,
                        "content": [], "stop_reason": None, "usage": {"input_tokens": 10, "output_tokens": 0}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "text_delta", "text": REPLY}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                       "usage": {"output_tokens": 5}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                for name, data in events:
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/anthropic"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def messages(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.requests if r["method"] == "POST" and r["path"].endswith("/v1/messages")]


def _harness(home: Path, workspace: Path, patch: Path, base_url: str) -> DeepSeekHarness:
    return DeepSeekHarness(
        provider=PROVIDER, model=MODEL, cwd=str(workspace), runtime_cwd=str(workspace),
        profile=PROFILE, patches=(str(patch),), dsh_home=str(home),
        env={"DSH_HOME": str(home)}, api_key=API_KEY, base_url=base_url,
    )


def _texts(message: dict[str, Any]) -> list[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    return [block.get("text", "") for block in content or [] if block.get("type") == "text"]


def check_request(body: dict[str, Any], system_prompt: str) -> None:
    extra = sorted(set(body) - REQUEST_FIELDS)
    if extra:
        raise SystemExit(f"the request carries fields nobody reviewed: {extra}")
    if body.get("tools"):
        raise SystemExit(f"the request advertises tools: {[t.get('name') for t in body['tools']]}")
    if body.get("system") != system_prompt:
        raise SystemExit(f"the system prompt is not ours alone: {str(body.get('system'))[:300]!r}")
    for message in body["messages"]:
        if message.get("role") != "user":
            continue
        for text in _texts(message):
            if text in {FIRST_TEXT, RESTORED_TEXT} or text.startswith(IMAGE_LABEL_PREFIX):
                continue
            if text.startswith(RUNTIME_CONTEXT_PREFIX):
                facts = [line for line in text.splitlines()[1:] if line.strip()]
                if len(facts) != 1 or not facts[0].startswith(WORKING_DIRECTORY_LINE):
                    raise SystemExit(f"the harness injects runtime context beyond the working directory: {text!r}")
                continue
            raise SystemExit(f"the harness injects text into the user turn: {text[:300]!r}")


def check_episode_and_resume(root: Path, patch: Path, system_prompt: str) -> None:
    fake = FakeDeepSeek()
    workspace = root / "workspace"
    workspace.mkdir()
    home = root / "episode-home"
    image = base64.b64encode(_png()).decode("ascii")
    with _harness(home, workspace, patch, fake.base_url) as harness:
        session = harness.start_session(SESSION_ID)
        result = session.run([
            {"type": "text", "text": FIRST_TEXT},
            {"type": "image", "data": image, "mimeType": "image/png"},
        ])
    assert result.finish_reason == "completed", result.finish_reason
    assert result.final_response.strip() == REPLY, result.final_response
    tool_calls = [event for event in result.events if event.get("type") == "tool/call"]
    assert not tool_calls, tool_calls
    paths = sorted({r["path"] for r in fake.requests})
    if not set(paths) <= {"/anthropic/v1/messages", "/anthropic/v1/files"}:
        raise SystemExit(f"the harness sent requests nobody reviewed: {paths}")
    first = fake.messages()
    assert len(first) == 1, f"{len(first)} model requests for one turn"
    check_request(first[0], system_prompt)
    images = [b for m in first[0]["messages"] for b in (m.get("content") or []) if isinstance(b, dict)
              and b.get("type") == "image"]
    assert len(images) == 1, "the turn's image did not reach the request"

    # The episode's session mirror: the log and its images, nothing else.
    saved = root / "saved-session"
    saved.mkdir()
    mirror = TreeMirror(saved, provider="deepseek", conversation_id=SESSION_ID, home=home,
                        locate=dsh_session_paths(SESSION_ID))
    mirror.sync({"steps": 1})
    copied = sorted(str(p.relative_to(saved / "tree")) for p in (saved / "tree").rglob("*") if p.is_file())
    assert any(name.startswith("sessions/") and name.endswith(".jsonl") for name in copied), copied
    assert any(name.startswith("attachments/v1/objects/") for name in copied), copied
    assert all(name.startswith(("sessions/", "attachments/v1/objects/")) for name in copied), copied
    assert not any(name.endswith("session.lock") for name in copied), copied
    for path in saved.rglob("*"):
        if path.is_file():
            assert API_KEY.encode() not in path.read_bytes(), f"the session mirror copied the key: {path}"

    # A resumed episode's container: a fresh home with only the mirrored files.
    fresh = root / "resumed-home"
    manifest, _ = restore_tree(saved, fresh, provider="deepseek", locate=dsh_session_paths(SESSION_ID))
    assert manifest["conversation_id"] == SESSION_ID and manifest["steps"] == 1, manifest
    before = len(fake.messages())
    with _harness(fresh, workspace, patch, fake.base_url) as harness:
        session = harness.resume_session(SESSION_ID)
        result = session.run([{"type": "text", "text": RESTORED_TEXT}])
    assert result.finish_reason == "completed", result.finish_reason
    restored = fake.messages()[before:]
    assert len(restored) == 1, f"{len(restored)} model requests for the restored turn"
    check_request(restored[0], system_prompt)
    texts = [text for message in restored[0]["messages"] for text in _texts(message)]
    assert FIRST_TEXT in texts, "the restored session lost its history"
    assert REPLY in texts, "the restored session lost the model's answer"
    assert texts[-1] == RESTORED_TEXT or RESTORED_TEXT in texts[-3:], texts[-3:]
    restored_images = [b for m in restored[0]["messages"] for b in (m.get("content") or [])
                       if isinstance(b, dict) and b.get("type") == "image"]
    assert len(restored_images) == 1, "the restored session lost its image"
    fake.server.shutdown()
    print("sealed request checked: no tools, our system prompt only; session restored in a fresh home")


def main() -> None:
    print("dsh runtime:", bundled_runtime_path())
    from importlib import metadata

    version = metadata.version("deepseek-harness-sdk")
    if version != HARNESS_VERSION:
        raise SystemExit(f"deepseek-harness-sdk {version} installed, the patch was reviewed for {HARNESS_VERSION}")
    os.environ.pop("DEEPSEEK_API_KEY", None)
    system_prompt = f"{MARKER}\nReply with one JSON object."
    with tempfile.TemporaryDirectory(prefix="dsh-build-check-") as temp:
        root = Path(temp)
        patch = root / "check.patch.yml"
        patch.write_text(render_profile_patch(system_prompt=system_prompt, model=MODEL, vision=True),
                         encoding="utf-8")
        compose_home = root / "compose-home"
        compose_home.mkdir()
        check_composition(compose_home, patch)
        check_episode_and_resume(root, patch, system_prompt)
        shutil.rmtree(root / "episode-home", ignore_errors=True)
    cache = Path(os.environ["HOME"]) / ".cache" / "pkg"
    unpacked = [entry for entry in cache.iterdir() if entry.is_dir()] if cache.is_dir() else []
    if not unpacked:
        raise SystemExit(f"dsh unpacked no native addons under {cache}")
    print("native addon cache:", cache, len(unpacked), "entries")
    narb = os.environ.get("NARB_NATIVE_CACHE_DIR")
    if narb:
        bindings = sorted(path.name for path in Path(narb).rglob("*.node"))
        if not bindings:
            raise SystemExit(f"dsh cached no native bindings under {narb}")
        print("native binding cache:", narb, bindings)


if __name__ == "__main__":
    main()
