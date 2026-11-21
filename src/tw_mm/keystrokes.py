from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


NUL_KEYSTROKE_ERROR = (
    "NUL characters (U+0000) are not allowed in keystrokes. "
    "No keys were sent. Use a supported key token (for example <C- > "
    "for Ctrl+Space) or choose a different action, and generate a new request."
)


@dataclass(frozen=True)
class KeyEvent:
    kind: Literal["text", "key"]
    value: str


ALIASES: dict[str, str] = {
    "esc": "ESCAPE",
    "escape": "ESCAPE",
    "enter": "ENTER",
    "return": "ENTER",
    "cr": "ENTER",
    "nl": "ENTER",
    "tab": "TAB",
    "s-tab": "SHIFT_TAB",
    "shift-tab": "SHIFT_TAB",
    "bs": "BACKSPACE",
    "backspace": "BACKSPACE",
    "del": "DELETE",
    "delete": "DELETE",
    "ins": "INSERT",
    "insert": "INSERT",
    "space": "SPACE",
    "lt": "LITERAL_LT",
    "up": "ARROW_UP",
    "down": "ARROW_DOWN",
    "left": "ARROW_LEFT",
    "right": "ARROW_RIGHT",
    "home": "HOME",
    "end": "END",
    "pageup": "PAGE_UP",
    "page_up": "PAGE_UP",
    "pagedown": "PAGE_DOWN",
    "page_down": "PAGE_DOWN",
}


SEMANTIC_TO_XDOTOOL: dict[str, str] = {
    "ENTER": "Return",
    "ESCAPE": "Escape",
    "TAB": "Tab",
    "SHIFT_TAB": "shift+Tab",
    "BACKSPACE": "BackSpace",
    "DELETE": "Delete",
    "INSERT": "Insert",
    "SPACE": "space",
    "ARROW_UP": "Up",
    "ARROW_DOWN": "Down",
    "ARROW_LEFT": "Left",
    "ARROW_RIGHT": "Right",
    "HOME": "Home",
    "END": "End",
    "PAGE_UP": "Page_Up",
    "PAGE_DOWN": "Page_Down",
    "F1": "F1",
    "F2": "F2",
    "F3": "F3",
    "F4": "F4",
    "F5": "F5",
    "F6": "F6",
    "F7": "F7",
    "F8": "F8",
    "F9": "F9",
    "F10": "F10",
    "F11": "F11",
    "F12": "F12",
    "CTRL_-": "ctrl+minus",
}


SUPPORTED_TOKEN_HINT = (
    "<CR>/<Enter>/<Return>/<NL>, <Esc>, <Tab>, <S-Tab>, "
    "<BS>/<Backspace>, <Del>/<Delete>, <Insert>, <Space>, <lt>, "
    "<Up>/<Down>/<Left>/<Right>, <Home>/<End>, "
    "<PageUp>/<PageDown>, <F1>-<F12>, <C-x>, <A-x>"
)


_PUNCTUATION_KEYSYMS: dict[str, str] = {
    " ": "space",
    "[": "bracketleft",
    "]": "bracketright",
    "\\": "backslash",
    "^": "asciicircum",
    "_": "underscore",
    "@": "at",
    "/": "slash",
    "-": "minus",
    "=": "equal",
    ";": "semicolon",
    "'": "apostrophe",
    ",": "comma",
    ".": "period",
    "`": "grave",
}


def _modified_keysym(character: str) -> str:
    """Return the xdotool keysym for the character part of Ctrl+x / Alt+x."""
    if character in _PUNCTUATION_KEYSYMS:
        return _PUNCTUATION_KEYSYMS[character]
    return character.lower()


def normalize_key_token(token: str) -> str:
    lowered = token.lower()

    if lowered in ALIASES:
        return ALIASES[lowered]

    ctrl_match = re.fullmatch(r"(?:c|ctrl)-(.{1})", lowered)
    if ctrl_match:
        return f"CTRL_{ctrl_match.group(1).upper()}"

    alt_match = re.fullmatch(r"(?:a|alt)-(.{1})", lowered)
    if alt_match:
        return f"ALT_{alt_match.group(1).upper()}"

    function_match = re.fullmatch(r"f([1-9]|1[0-2])", lowered)
    if function_match:
        return f"F{function_match.group(1)}"

    raise ValueError(
        f"Unsupported key token: <{token}>. "
        f"Supported tokens: {SUPPORTED_TOKEN_HINT}"
    )


def parse_keystrokes(keys: str) -> list[KeyEvent]:
    # Reject the whole sequence before a valid prefix can reach the terminal.
    # A NUL cannot be passed as a subprocess argument by the restricted CLI.
    if "\x00" in keys:
        raise ValueError(NUL_KEYSTROKE_ERROR)

    events: list[KeyEvent] = []
    buffer: list[str] = []
    index = 0

    while index < len(keys):
        char = keys[index]

        if char != "<":
            buffer.append(char)
            index += 1
            continue

        close = keys.find(">", index + 1)
        if close == -1:
            raise ValueError(f"Unclosed key token in sequence: {keys!r}")

        token = keys[index + 1:close]
        semantic = normalize_key_token(token)

        if semantic == "LITERAL_LT":
            buffer.append("<")
            index = close + 1
            continue

        if buffer:
            events.append(KeyEvent(kind="text", value="".join(buffer)))
            buffer = []

        events.append(KeyEvent(kind="key", value=semantic))
        index = close + 1

    if buffer:
        events.append(KeyEvent(kind="text", value="".join(buffer)))

    return events


def semantic_key_to_xdotool(key: str) -> str:
    if key in SEMANTIC_TO_XDOTOOL:
        return SEMANTIC_TO_XDOTOOL[key]

    if key.startswith("CTRL_") and len(key) == len("CTRL_X"):
        return f"ctrl+{_modified_keysym(key[-1])}"

    if key.startswith("ALT_") and len(key) == len("ALT_X"):
        return f"alt+{_modified_keysym(key[-1])}"

    raise ValueError(
        f"Unsupported semantic key for xdotool backend: {key}. "
        f"Supported tokens: {SUPPORTED_TOKEN_HINT}"
    )


def count_keystrokes(events: list[KeyEvent]) -> int:
    total = 0
    for event in events:
        if event.kind == "text":
            total += len(event.value)
        else:
            total += 1
    return total


def events_to_log(events: list[KeyEvent]) -> list[dict[str, str]]:
    return [{"kind": event.kind, "value": event.value} for event in events]
