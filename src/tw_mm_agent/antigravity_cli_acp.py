"""Drive one ``agy acp`` conversation over the Agent Client Protocol.

``agy acp`` (agy 1.5.0 and later) is agy's ACP server: JSON-RPC over stdio,
the surface editors such as Zed drive, and the transport the Grok and Kimi
adapters use. One process holds one session; every turn is one
``session/prompt`` whose content is the turn's text followed by its images as
inline ``image`` blocks, so a tool result and the screenshots it returned
reach the model in the same user message, as they do for the Claude CLI.
This is the alternative to :mod:`tw_mm_agent.antigravity_cli_transport`,
whose stream-json input accepts text only and leaves the images to a
``PreInvocation`` hook.

What the session reports (checked against agy 1.5.13 on 2026-11-20):

* ``session/new`` returns the session id, which is also agy's conversation
  id (``conversations/<id>.db``), and the models the login offers.
  ``session/set_model`` with a level-suffixed id (``gemini-4-carbon-high``)
  sets both the model and its ``thought_level`` config option;
  ``session/set_config_option`` changes the level alone.
* While a prompt runs, ``session/update`` notifications carry
  ``agent_message_chunk`` and ``agent_thought_chunk`` text and, after every
  model call, a ``usage_update`` (the context used so far).
* The prompt's response carries the ``stopReason`` and the turn's token
  usage (``inputTokens``, ``outputTokens``, ``cachedReadTokens``,
  ``thoughtTokens``, ``totalTokens``).
* ``session/resume`` reopens a saved session and fails for an unknown id
  (``session/load`` would silently start a new one, so it is not used).

**One model call per turn.** Gemini 4 Carbon writes its decision and then an
empty native function call, which Google's backend rejects as malformed. agy
then asks the model again, up to four more times, inside the same turn. Over
ACP this is invisible except as several decisions in the reply text and one
``usage_update`` per call; the ``PostInvocation`` hook that cuts such turns
short on the stream-json route does not run until the retries are over
(measured: 4-5 calls and 70-130 s per Carbon turn). So the session sends
``session/cancel`` when the turn's first model call ends (its first
``usage_update``) and the turn's answer is that call's text. The model gets
one answer per turn, as on every other route, and never sees agy's re-asks.
Cancelling earlier, while the first call's reply was still streaming, left
the conversation in a state Google's backend then refused ("blocked by
Gemini's filters") on the next turn; cancelling at the end of the call did
not (4 of 4 replayed Carbon turns answered normally).
"""

from __future__ import annotations

import base64
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from tw_mm_agent.antigravity_cli_transport import AgyError, AgyTurn

ACP_PROTOCOL_VERSION = 1
DEFAULT_START_TIMEOUT_SECONDS = 120.0
DEFAULT_EXIT_TIMEOUT_SECONDS = 20.0
# How long a cancelled prompt may take to answer before the process is
# treated as hung.
CANCEL_GRACE_SECONDS = 60.0
# How long to wait for agy to confirm a model switch.
CONFIG_WAIT_SECONDS = 10.0

_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
# ACP's PromptUsage keys, mapped to the names the stream-json route reports.
_USAGE_KEYS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "thoughtTokens": "thinking_tokens",
    "cachedReadTokens": "cache_read_tokens",
    "totalTokens": "total_tokens",
}
# agy reports a request Google's safety filter refused as the reply text of a
# turn that ended normally. No model answer was produced, so it is a failed
# request, not an answer.
CONTENT_FILTER_MARKER = "This request was blocked by Gemini's filters"


def image_block(path: Path) -> dict[str, Any]:
    """One image as an inline ACP content block."""
    mime = _MIME_TYPES.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported image type: {path.name}")
    return {"type": "image", "mimeType": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}


def prompt_blocks(text: str, images: list[Path]) -> list[dict[str, Any]]:
    """ACP content of one turn: the text, then each image inline, in order."""
    if text.lstrip().startswith("/"):
        # agy reads a prompt that starts with "/" as a slash command.
        raise ValueError("a turn's text must not start with '/'")
    return [{"type": "text", "text": text}, *(image_block(path) for path in images)]


def turn_usage(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None
    counts = {
        name: usage[key]
        for key, name in _USAGE_KEYS.items()
        if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool)
    }
    return counts or None


class AgyAcpSession:
    """One ``agy acp`` process holding one session, driven a turn at a time.

    The interface matches :class:`~tw_mm_agent.antigravity_cli_transport.AgySession`
    (``start``, ``run``, ``close``, ``describe``, ``conversation_id``) except
    that :meth:`run` takes the turn's images.
    """

    name = "acp"

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stderr_path: Path,
        model: str,
        effort: str | None = None,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        start_timeout_seconds: float = DEFAULT_START_TIMEOUT_SECONDS,
        cut_after_first_call: bool = True,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = env
        self.stderr_path = stderr_path
        self.model = model
        self.effort = effort
        self.popen = popen
        self.start_timeout_seconds = start_timeout_seconds
        self.cut_after_first_call = cut_after_first_call
        self.conversation_id: str | None = None
        self.agent_info: dict[str, Any] | None = None
        self.prompt_capabilities: dict[str, Any] | None = None
        self.available_models: list[str] | None = None
        self.config: dict[str, Any] = {}
        self.starts = 0
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr_handle: Any = None
        self._next_id = 0

    # -- process ---------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _spawn(self) -> None:
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        self._stderr_handle = self.stderr_path.open("a", encoding="utf-8")
        self._lines = queue.Queue()
        process = self.popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr_handle,
            cwd=str(self.cwd),
            env=self.env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._process = process
        self.starts += 1
        lines = self._lines

        def pump() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        threading.Thread(target=pump, daemon=True).start()

    def _kill(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=DEFAULT_EXIT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        if self._stderr_handle is not None:
            self._stderr_handle.close()
            self._stderr_handle = None

    def _stderr_tail(self, limit: int = 2000) -> str:
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")[-limit:]
        except OSError:
            return ""

    def close(self) -> None:
        process = self._process
        if process is not None and process.poll() is None and process.stdin is not None:
            try:
                process.stdin.close()
                process.wait(timeout=DEFAULT_EXIT_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._kill()

    def describe(self) -> dict[str, Any]:
        return {
            "argv": self.argv,
            "conversation_id": self.conversation_id,
            "starts": self.starts,
            "agent_info": self.agent_info,
            "prompt_capabilities": self.prompt_capabilities,
            "config": self.config,
            "cut_after_first_call": self.cut_after_first_call,
        }

    # -- JSON-RPC --------------------------------------------------------

    def _send(self, payload: dict[str, Any]) -> None:
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._process.stdin.flush()

    def _request(self, method: str, params: dict[str, Any]) -> int:
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        return self._next_id

    def _answer_agent_request(self, message: dict[str, Any], refused: list[dict[str, Any]]) -> None:
        """Refuse whatever agy asks of the client.

        The episode's agent has no tools, and a ``PreToolUse`` hook denies the
        one agy keeps; a permission request (or a file or terminal call) would
        mean a tool got this far, so it is refused and reported.
        """
        method = str(message.get("method"))
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        refused.append({"method": method, "tool": tool_call.get("title") or tool_call.get("kind")})
        if method == "session/request_permission":
            self._send({"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})
        else:
            self._send({"jsonrpc": "2.0", "id": message["id"],
                        "error": {"code": -32601, "message": "not supported by TerminalWorld-MM"}})

    def _next_message(self, deadline: float) -> dict[str, Any] | None:
        """The next JSON-RPC message, ``None`` once the process has exited.

        Raises ``TimeoutError`` past ``deadline``.
        """
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                line = self._lines.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                continue
            if line is None:
                return None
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
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """One request outside a turn; its JSON-RPC response."""
        request_id = self._request(method, params)
        deadline = time.monotonic() + timeout
        refused: list[dict[str, Any]] = []
        while True:
            message = self._next_message(deadline)
            if message is None:
                raise EOFError(method)
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
            if "method" in message and "id" in message:
                self._answer_agent_request(message, refused)
                continue
            update = (message.get("params") or {}).get("update")
            if message.get("method") == "session/update" and isinstance(update, dict) and on_update:
                on_update(update)

    def _record_config(self, update: dict[str, Any]) -> None:
        if update.get("sessionUpdate") == "config_option_update":
            self._store_config(update.get("configOptions"))

    def _store_config(self, options: Any) -> None:
        if isinstance(options, list):
            self.config = {
                str(option.get("id")): option.get("currentValue")
                for option in options if isinstance(option, dict)
            }

    def _await_config(self, done: Callable[[], bool], seconds: float = CONFIG_WAIT_SECONDS) -> None:
        """Read notifications until ``done()`` or ``seconds`` pass."""
        deadline = time.monotonic() + seconds
        refused: list[dict[str, Any]] = []
        while not done():
            try:
                message = self._next_message(deadline)
            except TimeoutError:
                return
            if message is None:
                raise EOFError("session/set_model")
            if "method" in message and "id" in message:
                self._answer_agent_request(message, refused)
                continue
            update = (message.get("params") or {}).get("update")
            if message.get("method") == "session/update" and isinstance(update, dict):
                self._record_config(update)

    # -- lifecycle -------------------------------------------------------

    def start(self, *, expect_conversation: str | None = None) -> dict[str, Any]:
        """Start agy, open (or resume) the session and select the model."""
        if self.alive:
            raise AgyError("agy acp is already running")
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
                timeout=self.start_timeout_seconds,
            )
            if "error" in init:
                raise AgyError(f"agy acp initialize failed: {init['error']}")
            result = init.get("result") or {}
            self.agent_info = result.get("agentInfo")
            self.prompt_capabilities = (result.get("agentCapabilities") or {}).get("promptCapabilities")
            if not (self.prompt_capabilities or {}).get("image"):
                raise AgyError(
                    f"agy acp does not accept images in a prompt (promptCapabilities "
                    f"{self.prompt_capabilities}); it needs agy 1.5.0 or later"
                )
            params = {"cwd": str(self.cwd), "mcpServers": []}
            if expect_conversation:
                opened = self._call("session/resume", {**params, "sessionId": expect_conversation},
                                    timeout=self.start_timeout_seconds, on_update=self._record_config)
            else:
                opened = self._call("session/new", params, timeout=self.start_timeout_seconds,
                                    on_update=self._record_config)
            if "error" in opened:
                verb = f"resume conversation {expect_conversation}" if expect_conversation else "open a session"
                raise AgyError(f"agy acp could not {verb}: {opened['error']}")
            session = opened.get("result") or {}
            session_id = session.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise AgyError("agy acp returned no session id")
            if expect_conversation and session_id != expect_conversation:
                raise AgyError(f"agy acp resumed {session_id}, not {expect_conversation}")
            self.conversation_id = session_id
            self._store_config(session.get("configOptions"))
            models = (session.get("models") or {}).get("availableModels") or []
            self.available_models = [str(m.get("modelId")) for m in models if isinstance(m, dict)]
            if self.available_models and self.model not in self.available_models:
                raise AgyError(f"agy acp does not offer {self.model!r}; it lists {self.available_models}")
            chosen = self._call("session/set_model", {"sessionId": session_id, "modelId": self.model},
                                timeout=self.start_timeout_seconds, on_update=self._record_config)
            if "error" in chosen:
                raise AgyError(f"agy acp refused model {self.model!r}: {chosen['error']}")
            # agy confirms the switch in a config_option_update that follows
            # the response.
            self._await_config(lambda: self.model.startswith(str(self.config.get("model") or "\0")))
            if not self.model.startswith(str(self.config.get("model") or "\0")):
                raise AgyError(f"agy acp did not switch to {self.model!r}: session config {self.config}")
            if self.effort:
                level = self._call(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": self.effort},
                    timeout=self.start_timeout_seconds, on_update=self._record_config,
                )
                if "error" in level:
                    raise AgyError(f"agy acp refused thought level {self.effort!r}: {level['error']}")
                self._store_config((level.get("result") or {}).get("configOptions"))
        except (EOFError, TimeoutError, OSError) as exc:
            tail = self._stderr_tail(500)
            self._kill()
            raise AgyError(f"agy acp did not start ({type(exc).__name__}: {exc}): {tail}") from exc
        except AgyError:
            self._kill()
            raise
        return {
            "conversation_id": self.conversation_id,
            "init": {
                "agent_info": self.agent_info,
                "prompt_capabilities": self.prompt_capabilities,
                "config": self.config,
                "resumed": bool(expect_conversation),
            },
        }

    # -- conversation ----------------------------------------------------

    def run(self, text: str, *, timeout: float, images: list[Path] | tuple[Path, ...] = ()) -> AgyTurn:
        """Send one turn (text and images) and read the answer it produces."""
        started = time.monotonic()
        if not self.alive or self.conversation_id is None:
            return AgyTurn(status="died", response=None, error="agy acp is not running",
                           conversation_id=self.conversation_id, stderr=self._stderr_tail(1000))
        blocks = prompt_blocks(text, list(images))
        try:
            request_id = self._request("session/prompt", {"sessionId": self.conversation_id, "prompt": blocks})
        except (BrokenPipeError, OSError):
            return AgyTurn(status="died", response=None, error="agy acp closed its input",
                           conversation_id=self.conversation_id, stderr=self._stderr_tail(1000))

        first_call: list[str] = []
        later_calls: list[str] = []
        thought_chars = 0
        model_calls = 0
        kinds: list[str] = []
        tool_updates: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        context_used: Any = None
        cancel_sent = False
        cut = False
        activity = False
        deadline = started + timeout
        response: dict[str, Any] | None = None
        status: str | None = None
        error: str | None = None
        while True:
            try:
                message = self._next_message(deadline)
            except TimeoutError:
                if not cancel_sent:
                    # Ask agy to stop the turn; a process that does not answer
                    # the cancel in time is killed.
                    self._cancel()
                    cancel_sent = True
                    deadline = time.monotonic() + CANCEL_GRACE_SECONDS
                    status, error = "timeout", f"agy returned no answer within {timeout:g}s"
                    continue
                status, error = "timeout", f"agy returned no answer within {timeout:g}s"
                self._kill()
                break
            if message is None:
                status, error = "died", f"agy acp exited mid-turn: {self._stderr_tail(500)}"
                self._kill()
                break
            if message.get("id") == request_id and ("result" in message or "error" in message):
                response = message
                break
            if "method" in message and "id" in message:
                self._answer_agent_request(message, refused)
                continue
            if message.get("method") != "session/update":
                continue
            update = (message.get("params") or {}).get("update")
            if not isinstance(update, dict):
                continue
            kind = str(update.get("sessionUpdate") or "")
            if kind not in kinds:
                kinds.append(kind)
            content = update.get("content") if isinstance(update.get("content"), dict) else {}
            if kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"):
                activity = True
            if kind == "agent_message_chunk":
                (later_calls if model_calls else first_call).append(str(content.get("text") or ""))
            elif kind == "agent_thought_chunk":
                thought_chars += len(str(content.get("text") or ""))
            elif kind == "usage_update":
                context_used = update.get("used")
                # A usage update ends a model call only once the call has
                # produced something; agy also sends one when a session's
                # model is set, which can arrive after the prompt went out.
                if not activity:
                    continue
                activity = False
                model_calls += 1
                if self.cut_after_first_call and model_calls == 1 and not cancel_sent:
                    # The first model call has ended: its text is the turn's
                    # answer, and whatever agy would ask the model next is
                    # not part of it.
                    self._cancel()
                    cancel_sent = True
                    cut = True
            elif kind in ("tool_call", "tool_call_update"):
                tool_updates.append({"tool": update.get("title") or update.get("kind"),
                                     "state": update.get("status"), "id": update.get("toolCallId")})
            elif kind == "config_option_update":
                self._store_config(update.get("configOptions"))

        reply = "".join(first_call) if (cut or not later_calls) else "".join(first_call + later_calls)
        result = (response or {}).get("result") or {}
        stop_reason = result.get("stopReason")
        rpc_error = (response or {}).get("error")
        agy_error: dict[str, Any] | None = None
        if status is None:
            if rpc_error is not None:
                status = "error"
                data = rpc_error.get("data")
                detail = data.get("message") if isinstance(data, dict) else data
                error = str(rpc_error.get("message") or "") + (f": {detail}" if detail else "")
                agy_error = {"short_error": error, "code": rpc_error.get("code")}
                if isinstance(data, dict):
                    agy_error.update({k: v for k, v in data.items() if k in ("status", "retryable", "code_kind")})
            elif reply.strip().startswith(CONTENT_FILTER_MARKER):
                status, error = "error", f"content filter: {reply.strip()[:500]}"
            elif stop_reason == "max_tokens":
                # The runtime's output-limit handling reads this wording.
                status, error = "error", "the reply was cut off because it exceeded the output token limit"
            elif stop_reason in ("end_turn", None) or (stop_reason == "cancelled" and cut):
                status = "succeeded"
            else:
                status, error = "error", f"agy acp ended the turn: stopReason {stop_reason}"
        return AgyTurn(
            status=status,
            response=reply if (reply or status == "succeeded") else None,
            error=error,
            agy_error=agy_error,
            conversation_id=self.conversation_id,
            step_types=tuple(kinds),
            model_calls=model_calls,
            tool_attempts=tuple([*tool_updates, *refused]),
            usage=turn_usage(result.get("usage")),
            session_usage={"context_used": context_used} if context_used is not None else None,
            num_turns=None,
            duration_seconds=time.monotonic() - started,
            stderr=self._stderr_tail(1000) if status in ("died", "timeout") else "",
            unknown_events=(),
            stop_reason=stop_reason if isinstance(stop_reason, str) else None,
            cut_after_first_call=cut,
            later_call_text="".join(later_calls) or None,
            thought_chars=thought_chars,
        )

    def _cancel(self) -> None:
        try:
            self._send({"jsonrpc": "2.0", "method": "session/cancel",
                        "params": {"sessionId": self.conversation_id}})
        except (BrokenPipeError, OSError):
            pass
