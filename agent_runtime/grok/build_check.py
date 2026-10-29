"""Build-time check of the sealed Grok Build harness, against a fake endpoint.

Runs as the agent user while the image is built. A local fake OpenAI
Responses endpoint stands in for Bedrock; the episode's own config, agent
profile, environment, egress proxy and transport drive the real ``grok``
binary. Nothing leaves the container. The build fails if:

- a model request offers any tool (the first prompt's session title request
  carries only ``session_title``);
- there are other requests than one per turn plus that one title request;
- Grok's own system prompt or the appended TerminalWorld rules are missing;
- the decision schema is not the request's strict structured output format,
  or the structured output does not come back as ``structuredOutput``;
- the reasoning effort is not sent, or the model's encrypted reasoning is
  not replayed on the next request;
- an image is not inlined as a ``data:image/png`` URL;
- a turn has no usage;
- the session catalogue offers another model than the episode's;
- the session loses its history across a process restart and
  ``session/resume``, or across the session mirror: copied to a fresh home
  (``DirectoryMirror``, ``restore_directory``) and resumed there, without
  grok's config and its key;
- grok does not route HTTPS through the egress proxy, or the proxy lets a
  host other than the model endpoint through;
- Grok's image budget does not cut where its log says, or the runtime's
  ledger does not name the steps whose images were cut;
- through the media cap relay a request reaches the endpoint with more
  images than the cap, or the ledger disagrees with what it carried.
"""

from __future__ import annotations

import json
import os
import struct
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tw_mm_agent.egress_proxy import EgressProxy, blocked_egress
from tw_mm_agent.grok_config import GROK_BUILD_VERSION, model_alias
from tw_mm_agent.grok_media import GrokMediaLedger, ImageBudgetLog
from tw_mm_agent.grok_media_cap import MediaCap, MediaCapLog, MediaCapRelay, as_budget_rows
from tw_mm_agent.grok_prompts import GROK_INSTRUCTIONS
from tw_mm_agent.grok_runtime import UNIFIED_LOG, _cli_environment, decision_reply, write_sealed_home
from tw_mm_agent.grok_transport import GrokAcpTransport
from tw_mm_agent.prompts import compose_agent_instructions
from tw_mm_agent.protocol import decision_output_schema, parse_decision
from tw_mm_agent.session_store import DirectoryMirror, restore_directory


MODEL = "global.xai.grok-4.7"
DECISION = {"tool": "current_shot", "arguments": {}, "reason": "build check"}
REQUESTS: list[dict] = []
_counter = {"n": 0}


def fail(message: str) -> None:
    raise SystemExit(f"grok build check failed: {message}")


def png(width: int, height: int, *, noise: bool = False) -> bytes:
    rows = []
    for y in range(height):
        if noise:
            rows.append(b"\x00" + os.urandom(width * 3))
        else:
            rows.append(b"\x00" + bytes(((x * 4) % 256, (y * 8) % 256, 128)[i % 3] for x in range(width) for i in range(3)))
    raw = b"".join(rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


class FakeResponses(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: D401 - silence
        pass

    def do_GET(self) -> None:
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        _counter["n"] += 1
        REQUESTS.append({"path": self.path, "body": body, "encrypted": f"ENC-{_counter['n']}"})
        text = json.dumps(DECISION)
        message = {"type": "message", "id": f"msg_{_counter['n']}", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]}
        reasoning = {"type": "reasoning", "id": f"rs_{_counter['n']}", "summary": [],
                     "encrypted_content": f"ENC-{_counter['n']}"}
        usage = {"input_tokens": 1000, "output_tokens": 20, "total_tokens": 1020,
                 "input_tokens_details": {"cached_tokens": 600}, "output_tokens_details": {"reasoning_tokens": 5}}
        response = {"id": f"resp_{_counter['n']}", "object": "response", "created_at": int(time.time()),
                    "status": "in_progress", "model": body.get("model"), "output": []}
        events = [
            ("response.created", {"type": "response.created", "sequence_number": 0, "response": response}),
            ("response.output_item.done", {"type": "response.output_item.done", "sequence_number": 1,
                                           "output_index": 0, "item": reasoning}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "sequence_number": 2,
                                            "item_id": message["id"], "output_index": 1, "content_index": 0,
                                            "delta": text}),
            ("response.output_item.done", {"type": "response.output_item.done", "sequence_number": 3,
                                           "output_index": 1, "item": message}),
            ("response.completed", {"type": "response.completed", "sequence_number": 4,
                                    "response": {**response, "status": "completed",
                                                 "output": [reasoning, message], "usage": usage}}),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for name, data in events:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()
        self.close_connection = True


def main_requests() -> list[dict]:
    return [r for r in REQUESTS if r["body"].get("tool_choice") is None]


def items_of(request: dict) -> list[dict]:
    return request["body"].get("input") or []


def text_of(item: dict) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    return " ".join(str(part.get("text") or "") for part in content or [] if isinstance(part, dict))


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeResponses)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    root = Path(tempfile.mkdtemp(prefix="grok-check-"))
    grok_home, workspace = root / "grok-home", root / "workspace"
    workspace.mkdir()
    tools = ["current_shot", "keystroke", "finish"]
    schema = decision_output_schema(tools)
    instructions = compose_agent_instructions(GROK_INSTRUCTIONS, tools)
    profile = write_sealed_home(
        grok_home, api_key="build-check-key", model=MODEL, base_url=base_url, effort=None,
        api_backend="responses", max_request_bytes=12 * 2**20, instructions=instructions,
    )

    # Every request goes through the proxy except the loopback fake endpoint.
    proxy = EgressProxy({("bedrock-runtime.us-east-1.amazonaws.com", 443)}, grok_home / "egress.jsonl").start()
    env = _cli_environment(grok_home, proxy_url=proxy.url)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
    transport = GrokAcpTransport(
        argv=["grok", "agent", "--agent-profile", str(profile), "stdio"],
        cwd=workspace, env=env, stderr_path=grok_home / "stderr.log",
    )
    shot = root / "shot.png"
    shot.write_bytes(png(64, 32))
    media = GrokMediaLedger()
    budget = ImageBudgetLog(grok_home / UNIFIED_LOG)

    def run(text: str, images: list[Path], step: int):
        media.sent(step, images)
        turn = transport.run(text, images, output_schema=schema, timeout=120)
        media.observe(budget.read_new(transport.session_id))
        return turn

    try:
        first = run("Turn 1.", [shot], 1)
        second = run("Turn 2.", [], 2)
        for turn in (first, second):
            if turn.status != "succeeded":
                fail(f"turn did not succeed: {turn.error} stderr={transport._stderr_tail()[-500:]}")
            if turn.tool_calls:
                fail(f"tool calls: {turn.tool_calls}")
            if turn.structured_output != DECISION:
                fail(f"structuredOutput is {turn.structured_output!r}")
            if parse_decision(decision_reply(turn)).tool != "current_shot":
                fail("decision did not parse")
            if not turn.usage or turn.usage.get("inputTokens") != 1000:
                fail(f"no usage: {turn.usage}")
        if transport.available_models != [model_alias(MODEL)]:
            fail(f"catalogue offers {transport.available_models}")
        version = transport.agent_version
        if version != GROK_BUILD_VERSION:
            fail(f"grok reports version {version}, verified {GROK_BUILD_VERSION}")

        # A new process continues the same session.
        transport._kill()
        third = run("Turn 3.", [], 3)
        if third.status != "succeeded" or transport.starts != 2:
            fail(f"resume failed: {third.error}")

        # Grok's image budget at a 12 MiB cap: past 9 MiB the oldest images
        # go until 6 MiB remain. Noise PNGs stay under Grok's 1.5 MB
        # re-encode threshold, so they are sent unchanged (~1.75 MB of data
        # URL each); seven of them cross the trigger.
        before = len(main_requests())
        for step in range(10, 17):
            path = root / f"noise{step}.png"
            path.write_bytes(png(640, 640, noise=True))
            turn = run(f"Image step {step}.", [path], step)
            if turn.status != "succeeded":
                fail(f"image turn failed: {turn.error}")
        last = media.last_request or {}
        remaining = last.get("images_remaining")
        if not last.get("evicted") or not isinstance(remaining, int):
            fail(f"the image budget never cut: {last}")
        expected = set(range(len(media.sizes) - remaining))
        if media.stripped != expected or media.steps[0] != 1:
            fail(f"ledger {sorted(media.stripped)} != budget cut {sorted(expected)}: {last}")
        last_items = items_of(main_requests()[-1])
        inline = [part for item in last_items if isinstance(item.get("content"), list)
                  for part in item["content"] if part.get("type") == "input_image"]
        if len(inline) != remaining or "An earlier image was removed" not in json.dumps(last_items):
            fail(f"the request after the cut carries {len(inline)} images, the log says {remaining}")
        if len(main_requests()) - before != 7:
            fail("image turns sent extra requests")

        # grok sends HTTPS through the proxy, and the proxy refuses other hosts.
        probe = GrokAcpTransport(
            argv=["grok", "agent", "--agent-profile", str(profile), "stdio"],
            cwd=workspace, env=_cli_environment(grok_home, proxy_url=proxy.url),
            stderr_path=grok_home / "stderr-probe.log",
        )
        config = grok_home / "config.toml"
        original = config.read_text(encoding="utf-8")
        config.write_text(original.replace(base_url, "https://blocked.invalid/v1"), encoding="utf-8")
        try:
            # Grok retries a refused connection for minutes; the first
            # attempt is all the check needs.
            probe.run("Egress probe.", [], output_schema=schema, timeout=20)
        finally:
            probe.close()
            config.write_text(original, encoding="utf-8")
        blocked = blocked_egress(grok_home / "egress.jsonl")
        if not any("blocked.invalid:443" in target for target in blocked["targets"]):
            fail(f"grok did not use the egress proxy: {blocked}")
        if any("blocked.invalid" not in target for target in blocked["targets"]):
            fail(f"unexpected egress: {blocked}")

        # The media cap relay: the same session continues through it with a
        # cap of 3 images, and Bedrock (the fake) never sees more.
        cap = MediaCap(item_limit=3, slack=1, state_path=grok_home / "media-cap-state.json")
        relay = MediaCapRelay(base_url, cap, grok_home / "media-cap.jsonl").start()
        relayed_from = len(REQUESTS)
        try:
            config.write_text(original.replace(base_url, relay.base_url), encoding="utf-8")
            transport._kill()
            cap_log = MediaCapLog(grok_home / "media-cap.jsonl")
            for step in range(20, 25):
                path = root / f"small{step}.png"
                path.write_bytes(png(48 + step, 24))
                media.sent(step, [path])
                turn = transport.run(f"Relayed step {step}.", [path], output_schema=schema, timeout=120)
                if turn.status != "succeeded":
                    fail(f"relayed turn failed: {turn.error} stderr={transport._stderr_tail()[-500:]}")
                budget_rows = budget.read_new(transport.session_id)
                media.observe(as_budget_rows(cap_log.read_new()) or budget_rows)
        finally:
            config.write_text(original, encoding="utf-8")
            relay.close()
        relayed = [r for r in REQUESTS[relayed_from:] if r["body"].get("tool_choice") is None]
        counts = [len([part for item in items_of(r) if isinstance(item.get("content"), list)
                       for part in item["content"] if part.get("type") == "input_image"]) for r in relayed]
        if len(relayed) != 5 or max(counts) > 3:
            fail(f"through the relay Bedrock saw {counts} images per request (cap 3)")
        if len(media.sizes) - len(media.stripped) != counts[-1]:
            fail(f"ledger keeps {len(media.sizes) - len(media.stripped)} images, the last request {counts[-1]}")
    finally:
        transport.close()
        proxy.close()

    requests = main_requests()
    titles = [r for r in REQUESTS if r["body"].get("tool_choice") is not None]
    if len(titles) != 1 or [t.get("name") for t in titles[0]["body"].get("tools") or []] != ["session_title"]:
        fail(f"side requests: {[r['body'].get('tool_choice') for r in titles]}")
    if len(requests) != 15:
        fail(f"{len(requests)} main requests for 15 turns")
    for request in requests:
        body = request["body"]
        if request["path"] != "/v1/responses":
            fail(f"request to {request['path']}")
        if body.get("tools") or body.get("tool_choice"):
            fail(f"a request offers tools: {body.get('tools')}")
        if body.get("model") != MODEL:
            fail(f"request for model {body.get('model')}")
        if (body.get("reasoning") or {}).get("effort") != "high":
            fail(f"reasoning effort: {body.get('reasoning')}")
        if body.get("store") is not False or "reasoning.encrypted_content" not in (body.get("include") or []):
            fail("encrypted reasoning is not requested")
        fmt = (body.get("text") or {}).get("format") or {}
        if fmt.get("type") != "json_schema" or fmt.get("schema") != schema or fmt.get("strict") is not True:
            fail(f"structured output format: {fmt}")
        system = text_of(items_of(request)[0])
        if "You are Grok" not in system or instructions.strip() not in system:
            fail("system prompt lacks Grok's prompt or the TerminalWorld rules")
    first_items = items_of(requests[0])
    images = [part for item in first_items if isinstance(item.get("content"), list)
              for part in item["content"] if part.get("type") == "input_image"]
    if len(images) != 1 or not str(images[0].get("image_url", "")).startswith("data:image/png;base64,"):
        fail(f"image not inlined: {images}")
    replayed = [item.get("encrypted_content") for item in items_of(requests[1]) if item.get("type") == "reasoning"]
    if replayed != [requests[0]["encrypted"]]:
        fail(f"encrypted reasoning replayed: {replayed}")
    resumed = [text_of(item) for item in items_of(requests[2]) if item.get("role") == "user"]
    if not any("Turn 1." in text for text in resumed) or not any("Turn 2." in text for text in resumed):
        fail("the resumed session lost its history")

    # The session mirror: the episode's session directory, copied out and put
    # back in a fresh home (a resumed episode's container), continues there.
    saved = root / "saved-session"
    saved.mkdir()
    mirror = DirectoryMirror(saved, provider="grok", conversation_id=str(transport.session_id),
                             home=grok_home, pattern="sessions/*/*")
    mirror.sync({"steps": 1})
    if not any(saved.rglob("chat_history.jsonl")):
        fail("the session mirror found no session directory")
    if any(b"build-check-key" in path.read_bytes() for path in saved.rglob("*") if path.is_file()):
        fail("the session mirror copied the Bedrock key")
    fresh = root / "fresh-home"
    fresh_profile = write_sealed_home(
        fresh, api_key="build-check-key", model=MODEL, base_url=base_url, effort=None,
        api_backend="responses", max_request_bytes=12 * 2**20, instructions=instructions,
    )
    manifest, _ = restore_directory(saved, fresh, provider="grok")
    fresh_env = _cli_environment(fresh, proxy_url="http://127.0.0.1:9")
    fresh_env["NO_PROXY"] = fresh_env["no_proxy"] = "127.0.0.1"
    restored = GrokAcpTransport(
        argv=["grok", "agent", "--agent-profile", str(fresh_profile), "stdio"],
        cwd=workspace, env=fresh_env, stderr_path=fresh / "stderr.log",
    )
    restored.session_id = manifest["conversation_id"]
    before = len(REQUESTS)
    try:
        turn = restored.run("Restored.", [], output_schema=schema, timeout=120)
    finally:
        restored.close()
    if turn.status != "succeeded":
        fail(f"the restored session did not resume: {turn.error}")
    after = [r for r in REQUESTS[before:] if r["body"].get("tool_choice") is None]
    history = [text_of(item) for item in items_of(after[-1]) if item.get("role") == "user"] if after else []
    if not any("Turn 1." in text for text in history) or not any("Restored." in text for text in history):
        fail("the restored session lost its history")
    print(f"grok {GROK_BUILD_VERSION} build check passed: {len(REQUESTS)} requests, egress {blocked['count']} refused")


if __name__ == "__main__":
    main()
