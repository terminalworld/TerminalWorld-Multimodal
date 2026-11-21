"""Audit ZCode's rejected native calls without turning their arguments into decisions.

The pinned CLI sometimes emits only tool.updated(kind=batch) for a registry
miss. The session's tool parts retain the exact rejection. Read that evidence
for this turn only; the database also retains one step-finish per model answer,
including answers hidden by ZCode's internal retry after an unknown tool.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from tw_mm_agent.glm_transport import GlmTurn


NATIVE_CALL_CORRECTION = (
    "the model answered with a native function call instead of the decision JSON; "
    "this run accepts no native function calls, and ZCode rejected the call as an "
    "unknown tool; write the decision JSON object as the text of the reply"
)


@dataclass(frozen=True)
class RejectedNativeCalls:
    calls: tuple[tuple[str, str], ...]
    model_answers: int
    returned_answer: bool


def _unknown_tool_error(error: object, name: str) -> bool:
    expected = f"Tool not found: {name}"
    # Pinned ZCode's error-payload.ts sanitizeText collapses whitespace and
    # truncates at 500 JavaScript UTF-16 units. Match that exact projection,
    # rather than accepting an arbitrary 'Tool not found' prefix.
    compact = re.sub(r"[\s\ufeff]+", " ", expected).strip()
    encoded = compact.encode("utf-16-le", errors="surrogatepass")
    if len(encoded) > 1000:
        compact = encoded[:994].decode("utf-16-le", errors="surrogatepass") + "..."
    return error == expected or error == compact


def audit_rejected_calls(turn: GlmTurn, home: Path) -> RejectedNativeCalls:
    """Raise unless every observed native call was rejected before execution.

    This is used only when tool events occur; ordinary turns need no database
    access. Unknown event shapes, missing/stale evidence and executed tools all
    fail closed. A registry miss has no ToolCallStarted/Progress/Result event.
    """
    if (not turn.session_id or not turn.turn_id or not turn.tool_updates
            or not turn.tool_counts or any(count != 0 for count in turn.tool_counts)):
        raise ValueError("missing tool-free request or turn identity evidence")
    database = home / ".zcode" / "cli" / "db" / "db.sqlite"
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            rows = connection.execute(
                "SELECT m.id, p.data FROM message m JOIN part p ON p.message_id = m.id "
                "AND p.session_id = m.session_id WHERE m.session_id = ? "
                "AND json_extract(m.data, '$.role') = 'assistant' "
                "AND json_extract(m.data, '$.anchor.turnId') = ? "
                "ORDER BY m.time_created, m.sequence, p.sequence",
                (turn.session_id, turn.turn_id),
            ).fetchall()
        finally:
            connection.close()
        messages: dict[str, list[dict]] = {}
        for message_id, raw in rows:
            part = json.loads(raw)
            if not isinstance(part, dict):
                raise ValueError("invalid persisted part")
            messages.setdefault(message_id, []).append(part)
    except (sqlite3.Error, OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot audit ZCode's turn evidence: {exc}") from exc

    calls: dict[str, str] = {}
    answers = 0
    native_answers = 0
    last_has_tools = False
    last_finished = False
    for parts in messages.values():
        tools = [part for part in parts if part.get("type") == "tool"]
        finishes = [part for part in parts if part.get("type") == "step-finish"]
        if len(finishes) > 1 or (tools and (len(finishes) != 1 or finishes[0].get("reason") != "tool-calls")):
            raise ValueError("tool call has no matching completed model answer")
        if not tools and finishes and finishes[0].get("reason") == "tool-calls":
            raise ValueError("model answer has unaccounted tool calls")
        answers += len(finishes)
        native_answers += bool(tools)
        last_has_tools, last_finished = bool(tools), bool(finishes)
        for part in tools:
            call_id, name = part.get("callID"), part.get("tool")
            state = part.get("state")
            if (not isinstance(call_id, str) or not call_id or call_id in calls
                    or not isinstance(name, str) or not name or not isinstance(state, dict)
                    or state.get("status") != "error"
                    or not _unknown_tool_error(state.get("error"), name)):
                raise ValueError("native tool was not unambiguously rejected as unknown")
            calls[call_id] = name
    if not calls or not answers:
        raise ValueError("no rejected native calls in this session turn")
    if turn.status == "succeeded" and not last_finished:
        raise ValueError("returned answer has no matching completion evidence")

    covered: set[str] = set()
    for update in turn.tool_updates:
        payload = update["payload"]
        if update["type"] != "tool.updated" or update["turn_id"] != turn.turn_id:
            raise ValueError("unknown tool event or mismatched turn")
        kind = payload.get("kind")
        if kind == "batch":
            ids = payload.get("toolCallIds")
            if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids)
                    or len(set(ids)) != len(ids) or not set(ids) <= calls.keys()
                    or payload.get("successCount") != 0 or payload.get("errorCount") != len(ids)):
                raise ValueError("tool batch includes a successful or unaccounted call")
            covered.update(ids)
        elif kind in {"scheduled", "error"}:
            call_id = payload.get("toolCallId")
            if not isinstance(call_id, str) or call_id not in calls:
                raise ValueError("unaccounted tool call")
            if kind == "error":
                error = payload.get("error")
                if (not isinstance(error, dict)
                        or not _unknown_tool_error(error.get("message"), calls[call_id])
                        or error.get("type", "tool_not_found") != "tool_not_found"):
                    raise ValueError("tool error is not an unknown-tool rejection")
                covered.add(call_id)
        else:
            raise ValueError("tool started, ran, or emitted an unknown update")
    if covered != calls.keys():
        raise ValueError("rejected calls and tool events do not agree")
    returned = turn.status == "succeeded" and last_finished and not last_has_tools
    if answers - int(returned) < native_answers:
        raise ValueError("model answer count does not account for native calls")
    return RejectedNativeCalls(tuple(calls.items()), answers, returned)
