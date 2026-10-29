from __future__ import annotations

from tw_mm.keystrokes import count_keystrokes, parse_keystrokes


MAX_KEYSTROKE_EVENTS = 200
MAX_KEYSTROKE_RAW_CHARS = 4096
MAX_KEYSTROKE_DELAY_MS = 100
MAX_KEYSTROKE_WAIT_SECONDS = 10.0
MAX_WAIT_TIMEOUT_MS = 60_000

# Grid recordings (the text channel's counterpart of terminal video). A
# delivery is the list of frames one grid_video_stop, view_grid_video or
# last_k_grids result hands the agent.
#
# What a model turn may carry is decided on the agent side, per adapter, like
# the video frame budget: 64 frames, and at most 256 KiB of rendered grid
# text. 64 matches the screenshot frame budget. The byte bound keeps one
# delivery near what 64 screenshots cost in tokens (~1.2-1.4K each, ~80-90K):
# a full-colour 120x30 frame measured 0.7-12K tokens (o200k), 2.6-4.8 bytes a
# token, so 256 KiB is ~55K tokens of plain grids and ~100K of styled ones.
DEFAULT_GRID_FRAME_BUDGET = 64
DEFAULT_GRID_BYTE_BUDGET = 256 * 1024
# What the tool server sends at most, whatever the adapter accepts: a hard
# ceiling on the transport, far above any adapter budget. A larger selection
# is described (frame count, bytes) but its frames are left out.
MAX_GRID_DELIVERY_FRAMES = 512
MAX_GRID_DELIVERY_BYTES = 4 * 1024 * 1024

# Tools that inject input into the terminal (or spend wall-clock waiting on
# it). These consume the task's action budget; observations never do, and a
# rejected action never does either.
ACTION_TOOLS: frozenset[str] = frozenset(
    {
        "keystroke",
        "terminal_scroll",
        "mouse_click",
        "mouse_drag",
        "wait",
    }
)

DEFAULT_TOOL_TIMEOUT_SECONDS = 90.0
MAX_TOOL_TIMEOUT_SECONDS = 180.0
TOOL_SUBPROCESS_GRACE_SECONDS = 10.0


def keystroke_event_count(keys: str) -> int:
    return count_keystrokes(parse_keystrokes(keys))


def validate_keystroke_event_count(keys: str) -> int:
    count = keystroke_event_count(keys)
    if count > MAX_KEYSTROKE_EVENTS:
        raise ValueError(
            "keystroke contains "
            f"{count} semantic key presses; maximum is "
            f"{MAX_KEYSTROKE_EVENTS}. Split long edits into smaller calls and "
            "observe the terminal between calls."
        )
    return count


def estimate_keystroke_timeout(
    *,
    keys: str,
    delay_ms: int,
    wait_after: float,
) -> float:
    events = parse_keystrokes(keys)
    text_delay = sum(
        max(len(event.value) - 1, 0) * delay_ms / 1000
        for event in events
        if event.kind == "text"
    )
    controller_overhead = len(events) * 0.3
    estimate = 10.0 + text_delay + controller_overhead + wait_after
    return min(
        MAX_TOOL_TIMEOUT_SECONDS,
        max(DEFAULT_TOOL_TIMEOUT_SECONDS, estimate),
    )


def timeout_for_tool(
    tool_name: str,
    arguments: dict[str, object],
    *,
    default: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
) -> float:
    if tool_name == "keystroke":
        return max(
            default,
            estimate_keystroke_timeout(
                keys=str(arguments["keys"]),
                delay_ms=int(arguments["delay_ms"]),
                wait_after=float(arguments["wait_after"]),
            ),
        )
    if tool_name == "wait":
        return max(default, float(arguments["timeout_ms"]) / 1000 + 30.0)
    return default
