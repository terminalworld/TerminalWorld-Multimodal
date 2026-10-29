"""Image build gate: the sealed ZCode sends a tool-free request for the right model.

Run once while building the GLM agent image. It points the runtime's own
configuration (the same provider config, config.json, AGENTS.md, environment
and per-turn command an episode uses) at a local fake OpenAI chat-completions
endpoint, runs three turns of one session (the second with an image)
through each transport -- one zcode process per turn, and the resident warm
host -- then inspects the requests ZCode actually sent. A build that offers a tool, runs
another model, drops the TerminalWorld rules, stops inlining images, loses
the session on resume, sends background requests, reaches past the egress
guard, or whose warm host sends anything but what exec sends, fails the image
build rather than every episode. So does a session mirror that copies the API
key, or whose copy does not resume, images included, in a fresh home (the
next container of a resumed episode).

No request leaves the build container and no API key is involved.
"""

from __future__ import annotations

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

from tw_mm_agent.glm_config import DEFAULT_MODEL, default_reasoning_level, model_profile, template_id
from tw_mm_agent.glm_runtime import DEFAULT_BUILTIN_CONFIG, _cli_environment, session_paths, write_sealed_home
from tw_mm_agent.glm_transport import DEFAULT_WARM_HOST, ExecTransport, WarmTransport
from tw_mm_agent.protocol import parse_decision
from tw_mm_agent.session_store import TreeMirror, restore_tree


MARKER = "TW-MM-BUILD-CHECK-INSTRUCTIONS"
REPLY = json.dumps({"tool": "finish", "arguments": {}, "reason": "build check"})
FIRST_TEXT = "Build check: first turn."
RESTORED_TEXT = "Build check: restored turn."
KEY = "sk-build-check"


def _png(width: int = 64, height: int = 48) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    rows = b"".join(b"\x00" + bytes((40, 120, 200)) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


requests: list[dict] = []


class FakeChatCompletions(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        del args

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        requests.append({"method": "GET", "path": self.path})
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        requests.append({"method": "POST", "path": self.path, "body": body})
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        if not body.get("stream"):
            self._json(200, {"id": "c", "object": "chat.completion", "created": 1, "model": body.get("model"),
                             "choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant", "content": REPLY}}],
                             "usage": usage})
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        base = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}
        for delta, finish, extra in (
            ({"role": "assistant", "content": REPLY}, None, {}),
            ({}, "stop", {"usage": usage}),
        ):
            event = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


def check_guard(env: dict[str, str], log: Path) -> None:
    """The preloaded guard refuses a non-model host and logs it."""
    script = (
        "fetch('https://zcode.z.ai/api/v1/client/configs')"
        ".then(() => { console.log('ALLOWED'); process.exit(1); })"
        ".catch(() => { console.log('BLOCKED'); });"
    )
    completed = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, timeout=60)
    assert "BLOCKED" in completed.stdout, (completed.stdout, completed.stderr)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert any("zcode.z.ai" in row["url"] for row in rows), rows


def check_turns(name: str, turns: list, session_id: str) -> None:
    for index, turn in enumerate(turns):
        where = (name, index)
        assert turn.status == "succeeded", (where, turn.error, turn.stderr[-2000:])
        assert turn.session_id == session_id, (where, turn.session_id)
        assert not turn.tool_events, (where, turn.tool_events)
        assert turn.tool_counts and set(turn.tool_counts) == {0}, (where, turn.tool_counts)
        assert set(turn.model_ids) == {DEFAULT_MODEL}, (where, turn.model_ids)
        assert parse_decision(turn.response).tool == "finish", (where, turn.response)
        assert turn.usage and turn.usage.get("outputTokens") == 2, (where, turn.usage)


def check_requests(name: str, sent: list[dict], turns: int, level: str | None) -> list[dict]:
    chats = [r for r in sent if r["method"] == "POST" and r["path"].endswith("/chat/completions")]
    others = [r for r in sent if r not in chats]
    assert len(chats) == turns, f"{name}: {len(chats)} model requests for {turns} turns"
    assert not others, f"{name}: unexpected requests: {others}"
    for request in chats:
        body = request["body"]
        for field in ("tools", "functions", "tool_choice"):
            assert field not in body, f"{name}: request carries {field}: {body.get(field)}"
        assert body["model"] == DEFAULT_MODEL, body["model"]
        assert body.get("reasoning_effort") == level, body.get("reasoning_effort")
        system = body["messages"][0]
        assert system["role"] == "system" and "You are ZCode" in _text_of(system), "ZCode's prompt is missing"
        assert "# Memory" not in _text_of(system), "the memory section came back"
        first_user = "".join(_text_of(m) for m in body["messages"][1:3])
        assert MARKER in first_user, f"{name}: the AGENTS.md rules did not reach the model"
    images = [part for message in chats[1]["body"]["messages"] if isinstance(message.get("content"), list)
              for part in message["content"] if part.get("type") == "image_url"]
    assert images and images[-1]["image_url"]["url"].startswith("data:image/png;base64,"), (name, images)
    resumed = [_text_of(m) for m in chats[2]["body"]["messages"]]
    assert any(FIRST_TEXT in text for text in resumed), f"{name}: the resumed session lost its history"
    return chats


def _images(body: dict) -> list[str]:
    return [part["image_url"]["url"] for message in body["messages"] if isinstance(message.get("content"), list)
            for part in message["content"] if part.get("type") == "image_url"]


def check_restore(name: str, saved: Path, session_id: str, original: dict, sealed, make_transport) -> None:
    """The mirrored copy, put back in a fresh home, continues the session.

    ``original`` is the request of the session's last turn in its own home;
    the restored turn must carry the same history (its image included) plus
    the new prompt. ``sealed()`` empties the home and the workspace and
    writes the episode's config again, as a resumed episode's container does.
    """
    files = [path for path in (saved / "tree").rglob("*") if path.is_file()]
    names = sorted(str(path.relative_to(saved / "tree")) for path in files)
    assert ".zcode/cli/db/db.sqlite" in names, (name, names)
    assert any(item.startswith(f".zcode/cli/artifacts/{session_id}/") for item in names), (name, names)
    assert all(item == ".zcode/cli/db/db.sqlite" or item.startswith(f".zcode/cli/artifacts/{session_id}/")
               for item in names), (name, names)
    for path in [*files, saved / "manifest.json"]:
        assert KEY.encode() not in path.read_bytes(), f"{name}: the session mirror copied the API key ({path})"
    home, env = sealed()
    manifest, _ = restore_tree(saved, home, provider="glm", locate=lambda root: session_paths(root, session_id))
    assert manifest["conversation_id"] == session_id, manifest
    transport = make_transport(env)
    before = len(requests)
    try:
        turn = transport.run(RESTORED_TEXT, [], session_id, timeout=180)
    finally:
        transport.close()
    check_turns(f"{name} restored", [turn], session_id)
    chats = [r for r in requests[before:] if r["method"] == "POST" and r["path"].endswith("/chat/completions")]
    assert len(chats) == 1 and len(requests) - before == 1, (name, requests[before:])
    body = chats[0]["body"]
    history, previous = body["messages"], original["messages"]
    assert history[:len(previous)] == previous, f"{name}: the restored session lost or changed its history"
    assert RESTORED_TEXT in _text_of(history[-1]), f"{name}: the restored turn's prompt is missing"
    assert _images(body) and _images(body) == _images(original), f"{name}: the restored session lost its image"


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeChatCompletions)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/api/paas/v4"

    builtin = Path(DEFAULT_BUILTIN_CONFIG)
    profile = model_profile(json.loads(builtin.read_text(encoding="utf-8")),
                            template_id(base_url), DEFAULT_MODEL, base_url)
    assert profile.enabled and profile.listed and profile.supports_image, profile
    level = default_reasoning_level(profile)

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        home = root / "home"
        workspace = root / "workspace"
        image = root / "frame.png"
        image.write_bytes(_png())
        provider_config = write_sealed_home(
            home, workspace, api_key=KEY, model=DEFAULT_MODEL, base_url=base_url,
            reasoning_level=level, instructions=f"{MARKER}\nReply with one JSON object.",
        )
        env = _cli_environment(home, provider_config=provider_config, builtin_config=builtin,
                               base_url=base_url)
        assert env["NODE_OPTIONS"].startswith("--require /opt/tw-mm/egress_guard.cjs"), env
        assert KEY not in json.dumps(env)
        egress_log = home / ".zcode" / "egress-blocked.jsonl"
        check_guard(env, egress_log)
        egress_log.unlink()

        exec_transport = ExecTransport(cwd=workspace, env=env)
        warm_transport = WarmTransport(host_argv=["node", DEFAULT_WARM_HOST], cwd=workspace, env=env,
                                       stderr_path=root / "warm.stderr")
        by_transport: dict[str, list[dict]] = {}
        sessions: dict[str, str] = {}
        for transport in (exec_transport, warm_transport):
            before = len(requests)
            turns = [transport.run(FIRST_TEXT, [], None, timeout=180)]
            session_id = turns[0].session_id
            assert session_id, (transport.name, turns[0].error, turns[0].stderr[-2000:])
            turns.append(transport.run("Build check: second turn.", [image], session_id, timeout=180))
            turns.append(transport.run("Build check: third turn.", [], session_id, timeout=180))
            # The runtime's mirror after a turn, while the warm host still
            # runs: what an interrupted episode leaves behind.
            saved = root / f"saved-{transport.name}"
            saved.mkdir()
            TreeMirror(saved, provider="glm", conversation_id=session_id, home=home,
                       locate=lambda root, sid=session_id: session_paths(root, sid)).sync({"steps": 3})
            sessions[transport.name] = session_id
            transport.close()
            check_turns(transport.name, turns, session_id)
            by_transport[transport.name] = check_requests(transport.name, requests[before:], len(turns), level)
            if transport is warm_transport:
                assert warm_transport.starts == 1, warm_transport.describe()
                slow = [round(t.duration_seconds, 2) for t in turns[1:] if t.duration_seconds > 1.0]
                assert not slow, f"warm turns took {slow} s; the host is not staying resident"

        # The warm host must send exactly what one zcode process per turn sends.
        for exec_request, warm_request in zip(by_transport["exec"], by_transport["warm"]):
            exec_body, warm_body = exec_request["body"], warm_request["body"]
            assert exec_body["messages"][0] == warm_body["messages"][0], "system prompts differ"
            assert exec_body["messages"][1] == warm_body["messages"][1], "AGENTS.md reminders differ"
            assert {k: v for k, v in exec_body.items() if k != "messages"} == \
                {k: v for k, v in warm_body.items() if k != "messages"}, "request parameters differ"
            assert len(exec_body["messages"]) == len(warm_body["messages"])
        assert not egress_log.exists(), egress_log.read_text()

        # The session mirror: each session's copy, put back in a fresh home
        # (same paths, as in the next container), continues there.
        def sealed():
            shutil.rmtree(home)
            shutil.rmtree(workspace)
            config = write_sealed_home(
                home, workspace, api_key=KEY, model=DEFAULT_MODEL, base_url=base_url,
                reasoning_level=level, instructions=f"{MARKER}\nReply with one JSON object.",
            )
            return home, _cli_environment(home, provider_config=config, builtin_config=builtin, base_url=base_url)

        restored_hosts: list[WarmTransport] = []

        def warm(env: dict[str, str]) -> WarmTransport:
            restored_hosts.append(WarmTransport(host_argv=["node", DEFAULT_WARM_HOST], cwd=workspace, env=env,
                                                stderr_path=root / "warm-restored.stderr"))
            return restored_hosts[-1]

        check_restore("exec", root / "saved-exec", sessions["exec"], by_transport["exec"][-1]["body"], sealed,
                      lambda env: ExecTransport(cwd=workspace, env=env))
        check_restore("warm", root / "saved-warm", sessions["warm"], by_transport["warm"][-1]["body"], sealed, warm)
        assert restored_hosts[0].starts == 1, restored_hosts[0].describe()
        assert not egress_log.exists(), egress_log.read_text()

    server.shutdown()
    print(f"glm build check passed: exec and warm each sent 3 tool-free {DEFAULT_MODEL} requests, "
          "identical, resume ok, session mirror resumes in a fresh home")


if __name__ == "__main__":
    main()
