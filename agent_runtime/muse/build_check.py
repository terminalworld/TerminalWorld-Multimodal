"""Image build gate: the sealed ``muse serve`` sends a tool-free request.

Run once while building the Muse agent image. It starts ``muse serve`` with
the runtime's own command line, environment and MSP transport, pointed at a
local fake Meta Responses endpoint, runs two turns of one session, kills the
process and runs a third turn on the resumed session, then inspects the
requests Muse actually sent. A release that brings a tool or a reminder
agent back, drops the appended rules, stops inlining images, loses the
session on resume or answers with another model fails the build rather than
every episode.

It also pins what the runtime's parity with the other adapters rests on:
the session directory alone resumes in a fresh home (resumed episodes); a
native function call is rejected as an unknown tool and the interrupted turn
makes no second request (turn counting); reasoning text and summaries reach
the client (the trace); a request carries the newest 50 images (the media
ledger); and every request to an https endpoint goes through the egress
proxy.

No request leaves the build container and no real API key is involved.
"""

from __future__ import annotations

import json
import shutil
import struct
import tempfile
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tw_mm_agent.egress_proxy import EgressProxy, blocked_egress
from tw_mm_agent.muse_config import DEFAULT_MODEL, REQUEST_IMAGE_LIMIT, serve_argv
from tw_mm_agent.muse_media import stripped_suffix
from tw_mm_agent.muse_runtime import _cli_environment, egress_targets, session_files
from tw_mm_agent.muse_transport import MspTransport
from tw_mm_agent.protocol import parse_decision


MARKER = "TW-MM-BUILD-CHECK-INSTRUCTIONS"
REPLY = json.dumps({"tool": "finish", "arguments": {}, "reason": "build check"})
FIRST_TEXT = "Build check: first turn."


def _png(width: int = 64, height: int = 48, shade: int = 40) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    rows = b"".join(b"\x00" + bytes((shade, 120, 200)) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


requests: list[dict] = []
# Outputs for the next requests, in order; a reasoning item and the decision
# when empty.
script: list[list[dict]] = []
REASONING = {"type": "reasoning", "id": "rs_1", "encrypted_content": "build-check",
             "summary": [{"type": "summary_text", "text": "BUILD-CHECK-SUMMARY"}],
             "content": [{"type": "reasoning_text", "text": "BUILD-CHECK-THINKING"}]}
NATIVE_CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "current_shot",
               "arguments": "{}", "status": "completed"}


class FakeResponses(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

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
        self._json(404, {"error": {"message": "not served by the build check"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        requests.append({"method": "POST", "path": self.path, "body": body})
        message = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": REPLY, "annotations": []}]}
        output = script.pop(0) if script else [REASONING, message]
        response = {"id": "resp_1", "object": "response", "created_at": 1, "status": "completed",
                    "model": body.get("model"), "output": output,
                    "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12,
                              "input_tokens_details": {"cached_tokens": 4},
                              "output_tokens_details": {"reasoning_tokens": 1}}}
        if not body.get("stream"):
            self._json(200, response)
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        events = [{"type": "response.created",
                   "response": {**response, "status": "in_progress", "output": []}}]
        for index, item in enumerate(output):
            events.append({"type": "response.output_item.added", "output_index": index, "item": item})
            if item["type"] == "message":
                text = item["content"][0]["text"]
                events += [
                    {"type": "response.output_text.delta", "item_id": item["id"],
                     "output_index": index, "content_index": 0, "delta": text},
                    {"type": "response.output_text.done", "item_id": item["id"],
                     "output_index": index, "content_index": 0, "text": text},
                ]
            elif item["type"] == "function_call":
                events.append({"type": "response.function_call_arguments.done", "item_id": item["id"],
                               "output_index": index, "arguments": item["arguments"]})
            events.append({"type": "response.output_item.done", "output_index": index, "item": item})
        events.append({"type": "response.completed", "response": response})
        for number, event in enumerate(events):
            event["sequence_number"] = number
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        self.wfile.flush()
        self.close_connection = True


def _texts(message: dict) -> list[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    return [str(part.get("text", "")) for part in content or [] if isinstance(part, dict)]


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeResponses)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        home = root / "home"
        workspace = root / "workspace"
        home.mkdir()
        workspace.mkdir()
        image = root / "frame.png"
        image.write_bytes(_png())
        env = _cli_environment(home, api_key="sk-build-check")
        assert "TW_MM_AGENT_TOKEN" not in env and "TW_MM_SERVER" not in env, env
        argv = serve_argv("muse", model=DEFAULT_MODEL, base_url=base_url,
                          developer_prompt=f"{MARKER}\nReply with one JSON object.")
        transport = MspTransport(argv=argv, cwd=workspace, env=env, model=DEFAULT_MODEL,
                                 stderr_path=home / "muse-serve.stderr.log")
        transport.ensure_open()
        assert (transport.catalog_entry() or {}).get("modelId") == DEFAULT_MODEL, transport.catalog
        turns = [transport.run(FIRST_TEXT, [], timeout=120)[0]]
        turns.append(transport.run("Build check: second turn.", [image], timeout=120)[0])
        session_id = transport.session_id
        transport._kill()  # the process dies between turns; the next one resumes
        turns.append(transport.run("Build check: third turn.", [], timeout=120)[0])
        transport.close()

        for index, turn in enumerate(turns):
            assert turn.status == "succeeded", (index, turn)
            assert not turn.tool_calls, (index, turn.tool_calls)
            assert parse_decision(turn.message).tool == "finish", (index, turn.message)
            assert turn.models == (DEFAULT_MODEL,), (index, turn.models)
            assert turn.usage == {"input_tokens": 10, "cached_input_tokens": 4,
                                  "cache_write_input_tokens": 0, "output_tokens": 2,
                                  "reasoning_tokens": 1}, (index, turn.usage)
        assert transport.session_id == session_id and transport.starts == 2, transport.describe()

        calls = [r for r in requests if r["method"] == "POST" and r["path"].endswith("/responses")]
        others = [r for r in requests if r not in calls]
        # One request per turn: no reminder observer, no approval judge.
        assert len(calls) == len(turns), f"{len(calls)} model requests for {len(turns)} turns"
        assert not others, f"unexpected requests: {others}"
        for request in calls:
            body = request["body"]
            for field in ("tools", "functions", "tool_choice"):
                assert not body.get(field), f"request carries {field}: {body.get(field)}"
            assert body["model"] == DEFAULT_MODEL, body["model"]
            assert "You are Muse Code" in str(body.get("instructions")), "Muse's own prompt is missing"
            first = body["input"][0]
            assert first.get("role") == "developer", first.get("role")
            assert _texts(first)[0].startswith(MARKER), "appended rules missing from the developer message"
        images = [part for message in calls[1]["body"]["input"] if isinstance(message.get("content"), list)
                  for part in message["content"] if part.get("type") == "input_image"]
        assert images and str(images[-1].get("image_url", "")).startswith("data:image/png;base64,"), images
        resumed = [text for message in calls[2]["body"]["input"] for text in _texts(message)]
        assert any(FIRST_TEXT in text for text in resumed), "the resumed session lost its history"
        assert turns[0].thinking_text == "BUILD-CHECK-THINKING", turns[0]
        assert turns[0].thinking_summary == "BUILD-CHECK-SUMMARY", turns[0]

        # A resumed episode: only the mirrored session directory, in a fresh
        # home, continues the session with its history and image.
        fresh = root / "fresh-home"
        for source in session_files(session_id)(home):
            target = fresh / source.relative_to(home)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, target)
        assert list(fresh.rglob("session.jsonl")), "the session directory was not found"
        moved = MspTransport(argv=argv, cwd=workspace, env=_cli_environment(fresh, api_key="sk-build-check"),
                             model=DEFAULT_MODEL, stderr_path=fresh / "muse-serve.stderr.log")
        moved.session_id = session_id
        before = len(requests)
        turn = moved.run("Build check: resumed elsewhere.", [], timeout=120)[0]
        assert turn.status == "succeeded", turn
        body = json.dumps(requests[-1]["body"]["input"])
        assert FIRST_TEXT in body and "data:image/png;base64," in body, "a fresh home lost the history"

        # A native function call: rejected as an unknown tool, the turn
        # interrupted before Muse asks the model again.
        script.append([NATIVE_CALL])
        before = len(requests)
        turn = moved.run("Build check: native call.", [], timeout=120)[0]
        assert turn.interrupted_at_tool_call and not turn.tool_calls, turn
        assert turn.rejected_calls == (("call_1", "current_shot"),), turn
        assert turn.native_call_answers == 1 and turn.terminal == "cancelled", turn
        assert len(requests) - before == 1, f"{len(requests) - before} requests for an interrupted turn"

        # The image cut: one request carries the newest 50 images.
        many = []
        for shade in range(REQUEST_IMAGE_LIMIT + 2):
            path = root / f"many-{shade}.png"
            path.write_bytes(_png(shade=shade))
            many.append(path)
        turn = moved.run("Build check: many images.", many, timeout=120)[0]
        assert turn.status == "succeeded", turn
        sent = json.dumps(requests[-1]["body"]["input"]).count("data:image/")
        history = 1 + len(many)
        expected = history - len(stripped_suffix([1] * history, item_limit=REQUEST_IMAGE_LIMIT,
                                                 byte_cap=2**40))
        assert sent == expected == REQUEST_IMAGE_LIMIT, f"{sent} images sent, expected {expected}"
        moved.close()

        # Egress: an https endpoint is reached only through the proxy.
        allowed, bypass = egress_targets("https://api.meta.ai/v1")
        assert allowed == {("api.meta.ai", 443)} and bypass == "", (allowed, bypass)
        proxied = root / "proxied-home"
        proxied.mkdir()
        proxy = EgressProxy(set(), proxied / "egress.jsonl").start()
        guarded = MspTransport(
            argv=serve_argv("muse", model=DEFAULT_MODEL, developer_prompt=f"{MARKER}\nReply."),
            cwd=workspace, model=DEFAULT_MODEL, stderr_path=proxied / "muse-serve.stderr.log",
            env=_cli_environment(proxied, api_key="sk-build-check", proxy_url=proxy.url),
        )
        turn = guarded.run("Build check: egress.", [], timeout=300)[0]
        guarded.close()
        proxy.close()
        blocked = blocked_egress(proxied / "egress.jsonl")
        assert turn.status != "succeeded" and blocked["targets"] == ["CONNECT api.meta.ai:443"], (
            turn, blocked)

    server.shutdown()
    print(f"muse build check passed: {len(calls)} tool-free requests, resume ok, "
          "fresh-home resume ok, native call rejected, image cut ok, egress proxied")


if __name__ == "__main__":
    main()
