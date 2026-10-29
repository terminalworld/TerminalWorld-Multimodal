"""Image build gate: the sealed mcode sends a tool-free, schema-bound request.

Run once while building the MiniMax agent image. It points the runtime's own
configuration at a local fake Anthropic Messages endpoint and runs turns the
way an episode does (same config file, instructions file, options and
environment), through both transports: one ``mcode exec`` turn, and two turns
of one session through the resident warm host. It then inspects the requests
mcode actually sent. A new mcode release that brings a tool back, drops the
structured-output request, ignores the appended instructions, stops attaching
images, or changes the internals the warm host relies on fails the build
rather than every episode.

It also carries the warm session across the session mirror, as a resumed
episode does: copied out with the runtime's ``TreeMirror`` and
``session_files`` (without config.yaml and its key), put back in a fresh data
directory with ``restore_tree`` and continued there by a new warm host. A
release that keeps a session somewhere else, or needs more than the session
directory and the runtime-state database to continue one, fails the build.

No request leaves the build container and no API key is involved.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import tempfile
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tw_mm_agent.minimax_config import render_config
from tw_mm_agent.minimax_runtime import _cli_environment, decision_from_turn, session_files
from tw_mm_agent.minimax_transport import (
    DEFAULT_WARM_HOST,
    ExecTransport,
    WarmTransport,
    exec_options,
)
from tw_mm_agent.protocol import decision_output_schema
from tw_mm_agent.session_store import TreeMirror, restore_tree


MARKER = "TW-MM-BUILD-CHECK-INSTRUCTIONS"
REPLY = json.dumps({"tool": "finish", "arguments": {}, "reason": "build check"})


def _png(width: int = 64, height: int = 48) -> bytes:
    """A solid-colour RGB PNG (mcode does not inline a degenerate 1x1 image)."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    rows = b"".join(b"\x00" + bytes((40, 120, 200)) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


requests: list[dict] = []


class FakeAnthropic(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        del args

    def do_GET(self) -> None:
        self._json(200, {"data": []})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = {}
        if not self.path.endswith("/messages"):
            self._json(200, {"input_tokens": 1})
            return
        requests.append(body)
        if not body.get("stream"):
            self._json(200, {
                "id": "msg_check", "type": "message", "role": "assistant", "model": body.get("model"),
                "content": [{"type": "text", "text": REPLY}], "stop_reason": "end_turn",
                "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
            })
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, data in (
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_check", "type": "message", "role": "assistant", "model": body.get("model"),
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": REPLY}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn",
                                                                  "stop_sequence": None},
                               "usage": {"output_tokens": 1}}),
            ("message_stop", {"type": "message_stop"}),
        ):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# A warm turn against an instant model must cost well under the ~3.5 s of a
# fresh `mcode exec`; observed 0.2-0.6 s.
WARM_TURN_CEILING_SECONDS = 1.5


def _check_request(body: dict, schema: dict, *, messages: int, images: int, label: str) -> None:
    if body.get("tools"):
        raise SystemExit(f"{label}: tools reached the model: {[t.get('name') for t in body['tools']]}")
    output_format = (body.get("output_config") or {}).get("format") or {}
    if output_format.get("type") != "json_schema" or output_format.get("schema") != schema:
        raise SystemExit(f"{label}: structured output not requested as expected: {body.get('output_config')}")
    if MARKER not in json.dumps(body.get("system")):
        raise SystemExit(f"{label}: the appended instructions did not reach the system prompt")
    if len(body.get("messages", [])) != messages:
        raise SystemExit(f"{label}: expected {messages} messages, got {len(body.get('messages', []))}")
    last = body["messages"][-1].get("content")
    inline = [b for b in last if b.get("type") == "image"] if isinstance(last, list) else []
    if len(inline) != images:
        raise SystemExit(f"{label}: expected {images} inline image(s), found {len(inline)}: {str(last)[-1500:]}")


def _images_in(body: dict) -> int:
    return sum(
        1
        for message in body.get("messages", [])
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "image"
    )


def _check_turn(turn, label: str) -> None:
    if turn.status != "succeeded":
        raise SystemExit(f"{label}: turn did not succeed: {turn.status} {turn.error} {turn.stderr[-2000:]}")
    if decision_from_turn(turn).tool != "finish":
        raise SystemExit(f"{label}: the structured output did not round-trip")
    if turn.tool_calls:
        raise SystemExit(f"{label}: mcode reported native tool calls: {turn.tool_calls}")


# The runtime-metrics channel the published mcode posts to regardless of its
# telemetry settings; the guard must refuse it before anything is sent.
METRICS_URL = "https://agent.minimax.cn/matrix/api/v1/metrics/batch"
CATALOG_URL = "https://agent.minimax.cn/mavis/api/v1/models?region=cn"


def _check_egress_guard(env: dict, data_dir: Path) -> None:
    script = (
        "if (!globalThis.__twMmEgressGuard) process.exit(3);"
        f"fetch({json.dumps(METRICS_URL)}, {{method: 'POST', body: '{{}}'}})"
        ".then(() => process.exit(4), () => process.exit(0));"
    )
    code = subprocess.run(["node", "-e", script], env=env, timeout=60).returncode
    if code == 3:
        raise SystemExit("the egress guard is not preloaded into mcode's processes")
    if code != 0:
        raise SystemExit("the egress guard let the runtime-metrics POST through")
    log = data_dir / "egress-blocked.jsonl"
    if METRICS_URL not in log.read_text(encoding="utf-8"):
        raise SystemExit("the egress guard did not log the refused request")
    # The catalog stays reachable in principle: the guard's own rule admits it.
    script = (
        f"fetch({json.dumps(CATALOG_URL)}).then(() => process.exit(0),"
        " (e) => process.exit(String(e).includes('egress guard') ? 5 : 0));"
    )
    if subprocess.run(["node", "-e", script], env=env, timeout=60).returncode == 5:
        raise SystemExit("the egress guard refused the model catalog")


def _episode_dirs(root: Path, name: str, base_url: str) -> tuple[Path, Path, dict]:
    data_dir, workspace = root / name / "data", root / name / "workspace"
    data_dir.mkdir(parents=True)
    workspace.mkdir()
    (data_dir / "config.yaml").write_text(
        render_config(api_key="build-check-key", model="MiniMax-M3", base_url=base_url),
        encoding="utf-8",
    )
    (data_dir / "instructions.md").write_text(MARKER + "\n", encoding="utf-8")
    schema = decision_output_schema(strict=False)
    (data_dir / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
    return data_dir, workspace, schema


def _options(data_dir: Path, workspace: Path, session: str | None, images: list[Path]) -> dict:
    return exec_options(
        workspace=workspace,
        instructions_path=data_dir / "instructions.md",
        schema_path=data_dir / "schema.json",
        session_id=session,
        image_paths=images,
        effort=None,
        max_images=len(images) or 1,
    )


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/anthropic"
    # A background writer of an mcode runtime that has just shut down can
    # still be adding a log file when the directory goes; that is not a
    # failed check.
    with tempfile.TemporaryDirectory(prefix="mcode-build-check-", ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        os.environ["HOME"] = str(root)
        image = root / "frame.png"
        image.write_bytes(_png())

        # One mcode exec turn.
        data_dir, workspace, schema = _episode_dirs(root, "exec", base_url)
        _check_egress_guard(_cli_environment(data_dir, base_url=base_url), data_dir)
        transport = ExecTransport(
            cli="mcode", cwd=workspace, env=_cli_environment(data_dir, base_url=base_url)
        )
        turn = transport.run("build check", _options(data_dir, workspace, None, [image]), timeout=180)
        _check_turn(turn, "exec")
        if not requests:
            raise SystemExit("exec: mcode sent no Messages request")
        _check_request(requests[-1], schema, messages=1, images=1, label="exec")

        # Two turns of one session through the warm host.
        data_dir, workspace, schema = _episode_dirs(root, "warm", base_url)
        warm = WarmTransport(
            host_argv=["node", DEFAULT_WARM_HOST],
            cwd=workspace,
            env=_cli_environment(data_dir, base_url=base_url),
            stderr_path=data_dir / "warm.stderr.log",
        )
        first = warm.run("first turn", _options(data_dir, workspace, None, []), timeout=180)
        _check_turn(first, "warm turn 1")
        _check_request(requests[-1], schema, messages=1, images=0, label="warm turn 1")
        second = warm.run(
            "second turn", _options(data_dir, workspace, first.session_id, [image]), timeout=180
        )
        _check_turn(second, "warm turn 2")
        _check_request(requests[-1], schema, messages=3, images=1, label="warm turn 2")
        if second.session_id != first.session_id:
            raise SystemExit("warm: the second turn did not resume the first turn's session")
        if second.duration_seconds > WARM_TURN_CEILING_SECONDS:
            raise SystemExit(
                f"warm: a resident turn took {second.duration_seconds:.2f} s; "
                "the runtime is not being reused"
            )
        if not (warm.host_info or {}).get("egressGuard"):
            raise SystemExit("warm: the host did not report the egress guard")
        if warm.starts != 1:
            raise SystemExit(f"warm: host started {warm.starts} times for two turns")
        host = warm.host_info
        # The session mirror: synced while the host holds the database open
        # and again once it has shut down, as the runtime does.
        saved = root / "saved-session"
        saved.mkdir()
        session_id = str(first.session_id)
        mirror = TreeMirror(saved, provider="minimax", conversation_id=session_id,
                            home=data_dir, locate=session_files(session_id))
        mirror.sync({"steps": 2})
        warm.close()
        mirror.sync({"steps": 2})
        if not any(saved.rglob("messages.jsonl")) or not any(saved.rglob("runtime-state.sqlite")):
            raise SystemExit(f"session mirror: no session directory or database in {mirror.roots}")
        if any(b"build-check-key" in path.read_bytes() for path in saved.rglob("*") if path.is_file()):
            raise SystemExit("session mirror: a saved file holds the API key")
        # A resumed episode: a fresh data directory, a new warm host.
        fresh_dir, _, _ = _episode_dirs(root, "resumed", base_url)
        manifest, _ = restore_tree(saved, fresh_dir, provider="minimax", locate=session_files(session_id))
        resumed = WarmTransport(
            host_argv=["node", DEFAULT_WARM_HOST],
            cwd=workspace,
            env=_cli_environment(fresh_dir, base_url=base_url),
            stderr_path=fresh_dir / "warm.stderr.log",
        )
        try:
            third = resumed.run(
                "resumed turn",
                _options(fresh_dir, workspace, str(manifest["conversation_id"]), [image]),
                timeout=180,
            )
        finally:
            resumed.close()
        _check_turn(third, "resumed turn")
        _check_request(requests[-1], schema, messages=5, images=1, label="resumed turn")
        history = json.dumps(requests[-1]["messages"])
        if third.session_id != session_id or "first turn" not in history or _images_in(requests[-1]) != 2:
            raise SystemExit("resumed turn: the restored session lost its history or its image")
    server.shutdown()
    # Every request mcode made, background ones included, is tool-free and is
    # one of the turns above.
    for index, body in enumerate(requests):
        if body.get("tools"):
            raise SystemExit(
                f"request {index} carried tools: {[t.get('name') for t in body['tools']]}"
            )
    if len(requests) != 4:
        raise SystemExit(f"expected 4 model requests for 4 turns, got {len(requests)}")
    print(
        "sealed mcode: no tools, json_schema output, instructions appended, image inlined;",
        f"warm host reuses the runtime ({second.duration_seconds:.2f} s turn) via {host.get('chunks')};",
        f"session resumed from the mirror ({len(mirror.roots)} paths)",
    )


if __name__ == "__main__":
    main()
