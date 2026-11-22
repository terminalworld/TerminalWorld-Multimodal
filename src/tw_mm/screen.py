"""Headless terminal emulation and normalized screen capture.

Ported from the upstream TUI suite. In TerminalWorld-MM the emulator is fed
the PTY byte stream that xterm renders, so the text grid and the screenshot
describe the same terminal at the same moment.
"""

from __future__ import annotations

import copy
import hashlib
import json
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from typing import Any, Literal, NamedTuple, cast

import pyte
from pyte import modes as terminal_modes
from pyte.screens import StaticDefaultDict
from wcwidth import wcwidth

from tw_mm.screen_models import (
    CellStyle,
    CellWidth,
    CursorState,
    DefaultColor,
    PaletteColor,
    RGBColor,
    ScreenRow,
    ScreenState,
    StyleSpan,
    dump_model,
)


class RichChar(NamedTuple):
    """pyte-compatible cell with lossless TerminalWorld style metadata."""

    data: str
    fg: str = "default"
    bg: str = "default"
    bold: bool = False
    italics: bool = False
    underscore: bool = False
    strikethrough: bool = False
    reverse: bool = False
    blink: bool = False
    fg_mode: str = "default"
    fg_value: int | str | None = None
    bg_mode: str = "default"
    bg_value: int | str | None = None
    dim: bool = False
    invisible: bool = False
    overline: bool = False


class _ScreenSnapshot(NamedTuple):
    buffer: Any
    cursor: Any
    savepoints: list[Any]
    margins: Any
    mode: set[int]
    title: str
    icon_name: str
    charset: int
    g0_charset: Any
    g1_charset: Any
    tabstops: set[int]
    saved_columns: int | None
    wrapped_rows: set[int]


class RichScreen(pyte.Screen):
    """pyte screen extended for alternate buffers and exact color modes."""

    _ALT_MODES = frozenset({47, 1047, 1049})

    def __init__(self, columns: int, lines: int) -> None:
        self.wrapped_rows: set[int] = set()
        super().__init__(columns, lines)
        self.active_buffer: Literal["normal", "alternate"] = "normal"
        self._normal_snapshot: _ScreenSnapshot | None = None

    def reset(self) -> None:
        super().reset()
        self.wrapped_rows.clear()
        self.cursor.attrs = self.default_char  # type: ignore[assignment]

    @property
    def default_char(self) -> RichChar:  # type: ignore[override]
        reverse = terminal_modes.DECSCNM in self.mode
        return RichChar(data=" ", reverse=reverse)

    def _snapshot(self) -> _ScreenSnapshot:
        return _ScreenSnapshot(
            buffer={row: copy.deepcopy(line) for row, line in self.buffer.items()},
            cursor=copy.deepcopy(self.cursor),
            savepoints=copy.deepcopy(self.savepoints),
            margins=copy.deepcopy(self.margins),
            mode=self.mode.copy(),
            title=self.title,
            icon_name=self.icon_name,
            charset=self.charset,
            g0_charset=self.g0_charset,
            g1_charset=self.g1_charset,
            tabstops=self.tabstops.copy(),
            saved_columns=self.saved_columns,
            wrapped_rows=self.wrapped_rows.copy(),
        )

    def _restore(self, snapshot: _ScreenSnapshot) -> None:
        self.buffer = defaultdict(
            lambda: StaticDefaultDict(self.default_char),  # type: ignore[arg-type]
            {row: copy.deepcopy(line) for row, line in snapshot.buffer.items()},
        )
        self.cursor = copy.deepcopy(snapshot.cursor)
        self.savepoints = copy.deepcopy(snapshot.savepoints)
        self.margins = copy.deepcopy(snapshot.margins)
        self.mode = snapshot.mode.copy()
        self.title = snapshot.title
        self.icon_name = snapshot.icon_name
        self.charset = snapshot.charset
        self.g0_charset = snapshot.g0_charset
        self.g1_charset = snapshot.g1_charset
        self.tabstops = snapshot.tabstops.copy()
        self.saved_columns = snapshot.saved_columns
        self.wrapped_rows = snapshot.wrapped_rows.copy()
        self.dirty.update(range(self.lines))

    def _enter_alternate(self) -> None:
        if self.active_buffer == "alternate":
            return
        self._normal_snapshot = self._snapshot()
        shared_mode = self.mode.copy()
        self.reset()
        self.mode = shared_mode
        self.active_buffer = "alternate"

    def _leave_alternate(self) -> None:
        if self.active_buffer != "alternate":
            return
        snapshot = self._normal_snapshot
        self._normal_snapshot = None
        self.active_buffer = "normal"
        if snapshot is not None:
            self._restore(snapshot)

    def set_mode(self, *modes: int, **kwargs: Any) -> None:
        private = bool(kwargs.get("private"))
        remaining = list(modes)
        if private and self._ALT_MODES.intersection(remaining):
            self._enter_alternate()
            remaining = [mode for mode in remaining if mode not in self._ALT_MODES]
        if remaining:
            super().set_mode(*remaining, **kwargs)

    def reset_mode(self, *modes: int, **kwargs: Any) -> None:
        private = bool(kwargs.get("private"))
        remaining = list(modes)
        if private and self._ALT_MODES.intersection(remaining):
            self._leave_alternate()
            remaining = [mode for mode in remaining if mode not in self._ALT_MODES]
        if remaining:
            super().reset_mode(*remaining, **kwargs)

    def draw(self, data: str) -> None:
        """Draw text while retaining which rows continue an auto-wrapped line."""
        data = data.translate(self.g1_charset if self.charset else self.g0_charset)

        for char in data:
            char_width = wcwidth(char)
            if self.cursor.x == self.columns:
                if terminal_modes.DECAWM in self.mode:
                    self.dirty.add(self.cursor.y)
                    self.carriage_return()
                    self.linefeed()
                    self.wrapped_rows.add(self.cursor.y)
                elif char_width > 0:
                    self.cursor.x -= char_width

            if terminal_modes.IRM in self.mode and char_width > 0:
                self.insert_characters(char_width)

            line = self.buffer[self.cursor.y]
            if char_width == 1:
                line[self.cursor.x] = self.cursor.attrs._replace(data=char)
            elif char_width == 2:
                line[self.cursor.x] = self.cursor.attrs._replace(data=char)
                if self.cursor.x + 1 < self.columns:
                    line[self.cursor.x + 1] = self.cursor.attrs._replace(data="")
            elif char_width == 0 and unicodedata.combining(char):
                if self.cursor.x:
                    last = line[self.cursor.x - 1]
                    normalized = unicodedata.normalize("NFC", last.data + char)
                    line[self.cursor.x - 1] = last._replace(data=normalized)
                elif self.cursor.y:
                    previous = self.buffer[self.cursor.y - 1]
                    last = previous[self.columns - 1]
                    normalized = unicodedata.normalize("NFC", last.data + char)
                    previous[self.columns - 1] = last._replace(data=normalized)
            else:
                break

            if char_width > 0:
                self.cursor.x = min(self.cursor.x + char_width, self.columns)

        self.dirty.add(self.cursor.y)

    def index(self) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if self.cursor.y == bottom:
            outside = {
                row for row in self.wrapped_rows if row < top or row > bottom
            }
            shifted = {
                row - 1 for row in self.wrapped_rows if top < row <= bottom
            }
            self.wrapped_rows = outside | shifted
        super().index()

    def reverse_index(self) -> None:
        top, bottom = self.margins or (0, self.lines - 1)
        if self.cursor.y == top:
            outside = {
                row for row in self.wrapped_rows if row < top or row > bottom
            }
            shifted = {
                row + 1 for row in self.wrapped_rows if top <= row < bottom
            }
            self.wrapped_rows = outside | shifted
        super().reverse_index()

    def scroll_up(self, count: int | None = None) -> None:
        """CSI S scrolls within margins without moving the cursor.

        tmux uses this to clear/redraw moving scientific viewers. pyte's
        default stream ignores it, leaving stale atoms in the text grid.
        """
        top, bottom = self.margins or (0, self.lines - 1)
        saved_y = self.cursor.y
        self.cursor.y = bottom
        for _ in range(min(count or 1, bottom - top + 1)):
            self.index()
        self.cursor.y = saved_y

    def scroll_down(self, count: int | None = None) -> None:
        """CSI T is the corresponding downward region scroll."""
        top, bottom = self.margins or (0, self.lines - 1)
        saved_y = self.cursor.y
        self.cursor.y = top
        for _ in range(min(count or 1, bottom - top + 1)):
            self.reverse_index()
        self.cursor.y = saved_y

    def delete_lines(self, count: int | None = None) -> None:
        amount = count or 1
        top, bottom = self.margins or (0, self.lines - 1)
        if top <= self.cursor.y <= bottom:
            outside = {
                row
                for row in self.wrapped_rows
                if row < self.cursor.y or row > bottom
            }
            shifted = {
                row - amount
                for row in self.wrapped_rows
                if self.cursor.y + amount <= row <= bottom
            }
            self.wrapped_rows = outside | shifted
        super().delete_lines(count)

    def insert_lines(self, count: int | None = None) -> None:
        amount = count or 1
        top, bottom = self.margins or (0, self.lines - 1)
        if top <= self.cursor.y <= bottom:
            outside = {
                row
                for row in self.wrapped_rows
                if row < self.cursor.y or row > bottom
            }
            shifted = {
                row + amount
                for row in self.wrapped_rows
                if self.cursor.y <= row <= bottom - amount
            }
            self.wrapped_rows = outside | shifted
        super().insert_lines(count)

    def erase_in_line(self, how: int = 0, private: bool = False) -> None:
        super().erase_in_line(how, private)
        if how == 2:
            self.wrapped_rows.discard(self.cursor.y)

    def erase_in_display(self, how: int = 0, *args: Any, **kwargs: Any) -> None:
        if how == 0:
            erased_rows = set(range(self.cursor.y + 1, self.lines))
        elif how == 1:
            erased_rows = set(range(self.cursor.y))
        elif how in (2, 3):
            erased_rows = set(range(self.lines))
        else:
            erased_rows = set()
        super().erase_in_display(how, *args, **kwargs)
        self.wrapped_rows.difference_update(erased_rows)

    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        super().resize(lines, columns)
        self.wrapped_rows.intersection_update(range(self.lines))

    def select_graphic_rendition(self, *attrs: int, **kwargs: Any) -> None:
        if kwargs.get("private"):
            return
        if not attrs or attrs == (0,):
            self.cursor.attrs = self.default_char  # type: ignore[assignment]
            return
        values = list(attrs)
        replace: dict[str, Any] = {}
        index = 0
        while index < len(values):
            attr = values[index]
            index += 1
            if attr == 0:
                replace.update(self.default_char._asdict())
            elif attr == 1:
                replace["bold"] = True
            elif attr == 2:
                replace["dim"] = True
            elif attr == 3:
                replace["italics"] = True
            elif attr == 4:
                replace["underscore"] = True
            elif attr == 5:
                replace["blink"] = True
            elif attr == 7:
                replace["reverse"] = True
            elif attr == 8:
                replace["invisible"] = True
            elif attr == 9:
                replace["strikethrough"] = True
            elif attr == 22:
                replace.update(bold=False, dim=False)
            elif attr == 23:
                replace["italics"] = False
            elif attr == 24:
                replace["underscore"] = False
            elif attr == 25:
                replace["blink"] = False
            elif attr == 27:
                replace["reverse"] = False
            elif attr == 28:
                replace["invisible"] = False
            elif attr == 29:
                replace["strikethrough"] = False
            elif attr == 53:
                replace["overline"] = True
            elif attr == 55:
                replace["overline"] = False
            elif 30 <= attr <= 37:
                replace.update(
                    fg=str(attr - 30),
                    fg_mode="palette",
                    fg_value=attr - 30,
                )
            elif attr == 39:
                replace.update(fg="default", fg_mode="default", fg_value=None)
            elif 40 <= attr <= 47:
                replace.update(
                    bg=str(attr - 40),
                    bg_mode="palette",
                    bg_value=attr - 40,
                )
            elif attr == 49:
                replace.update(bg="default", bg_mode="default", bg_value=None)
            elif 90 <= attr <= 97:
                replace.update(
                    fg=str(attr - 90 + 8),
                    fg_mode="palette",
                    fg_value=attr - 90 + 8,
                )
            elif 100 <= attr <= 107:
                replace.update(
                    bg=str(attr - 100 + 8),
                    bg_mode="palette",
                    bg_value=attr - 100 + 8,
                )
            elif attr in (38, 48) and index < len(values):
                prefix = "fg" if attr == 38 else "bg"
                color_type = values[index]
                index += 1
                if color_type == 5 and index < len(values):
                    palette_index = values[index]
                    index += 1
                    if 0 <= palette_index <= 255:
                        replace.update(
                            {
                                prefix: str(palette_index),
                                f"{prefix}_mode": "palette",
                                f"{prefix}_value": palette_index,
                            }
                        )
                elif color_type == 2 and index + 2 < len(values):
                    red, green, blue = values[index : index + 3]
                    index += 3
                    if all(0 <= component <= 255 for component in (red, green, blue)):
                        value = f"{red:02x}{green:02x}{blue:02x}"
                        replace.update(
                            {
                                prefix: value,
                                f"{prefix}_mode": "rgb",
                                f"{prefix}_value": f"#{value}",
                            }
                        )
        self.cursor.attrs = self.cursor.attrs._replace(**replace)


def _color(
    mode: str,
    value: int | str | None,
) -> DefaultColor | PaletteColor | RGBColor:
    if mode == "palette":
        if not isinstance(value, int):
            raise TypeError("palette color is missing an integer index")
        return PaletteColor(index=value)
    if mode == "rgb":
        if not isinstance(value, str):
            raise TypeError("RGB color is missing a hexadecimal value")
        return RGBColor(value=value)
    return DefaultColor()


def _style(cell: RichChar) -> CellStyle:
    fg_mode = getattr(cell, "fg_mode", "default")
    fg_value = getattr(cell, "fg_value", None)
    bg_mode = getattr(cell, "bg_mode", "default")
    bg_value = getattr(cell, "bg_value", None)
    return CellStyle(
        foreground=_color(fg_mode, fg_value),
        background=_color(bg_mode, bg_value),
        bold=cell.bold,
        italic=cell.italics,
        dim=getattr(cell, "dim", False),
        underline=cell.underscore,
        blink=cell.blink,
        inverse=cell.reverse,
        invisible=getattr(cell, "invisible", False),
        strikethrough=cell.strikethrough,
        overline=getattr(cell, "overline", False),
    )


class RichStream(pyte.Stream):
    csi = {**pyte.Stream.csi, "S": "scroll_up", "T": "scroll_down"}
    events = pyte.Stream.events | {"scroll_up", "scroll_down"}


class TerminalScreen:
    """Apply terminal events and capture deterministic structured states."""

    def __init__(self, columns: int, rows: int) -> None:
        if columns <= 0 or rows <= 0:
            raise ValueError("terminal dimensions must be positive")
        self.screen = RichScreen(columns, rows)
        self.stream = RichStream(self.screen)

    @property
    def bracketed_paste_mode(self) -> bool:
        return (2004 << 5) in self.screen.mode

    def write(self, data: str) -> None:
        self.stream.feed(data)

    def resize(self, columns: int, rows: int) -> None:
        if columns <= 0 or rows <= 0:
            raise ValueError("terminal dimensions must be positive")
        self.screen.resize(lines=rows, columns=columns)

    def capture(self, timestamp_ms: float, event_index: int) -> ScreenState:
        default_style = CellStyle()
        styles = [default_style]
        default_style_key = json.dumps(
            dump_model(default_style),
            sort_keys=True,
            separators=(",", ":"),
        )
        style_ids = {default_style_key: 0}
        # A screen holds a handful of distinct styles across thousands of
        # cells; building and serialising a CellStyle per cell dominated the
        # capture. Cells with the same attributes (everything but the glyph)
        # always get the same style id, so look that up once per attribute set.
        cell_style_ids: dict[tuple[Any, ...], int] = {}
        widths: dict[str, int] = {}
        grid: list[ScreenRow] = []

        for row_index in range(self.screen.lines):
            line = self.screen.buffer[row_index]
            characters: list[str] = []
            style_cells: list[int] = []
            cell_widths: list[CellWidth] = []
            for column in range(self.screen.columns):
                cell = cast(RichChar, line[column])
                characters.append(cell.data)
                width = widths.get(cell.data)
                if width is None:
                    width = wcwidth(cell.data) if cell.data else 0
                    widths[cell.data] = width
                if width == 0:
                    cell_widths.append(CellWidth(column=column, width=0))
                elif width == 2:
                    cell_widths.append(CellWidth(column=column, width=2))
                attributes = tuple(cell[1:])
                style_id = cell_style_ids.get(attributes)
                if style_id is None:
                    style = _style(cell)
                    key = json.dumps(
                        dump_model(style),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    style_id = style_ids.get(key)
                    if style_id is None:
                        style_id = len(styles)
                        styles.append(style)
                        style_ids[key] = style_id
                    cell_style_ids[attributes] = style_id
                style_cells.append(style_id)

            spans: list[StyleSpan] = []
            span_start = 0
            span_style = style_cells[0] if style_cells else 0
            for column in range(1, len(style_cells) + 1):
                current = style_cells[column] if column < len(style_cells) else -1
                if current == span_style:
                    continue
                if span_style != 0:
                    spans.append(
                        StyleSpan(
                            start=span_start,
                            length=column - span_start,
                            style_id=span_style,
                        )
                    )
                span_start = column
                span_style = current
            grid.append(
                ScreenRow(
                    text="".join(characters),
                    wrapped=row_index in self.screen.wrapped_rows,
                    style_spans=spans,
                    cell_widths=cell_widths,
                )
            )

        cursor = CursorState(
            x=self.screen.cursor.x,
            y=self.screen.cursor.y,
            visible=not self.screen.cursor.hidden,
        )
        identity = {
            "columns": self.screen.columns,
            "rows": self.screen.lines,
            "cursor": dump_model(cursor),
            "activeBuffer": self.screen.active_buffer,
            "styles": [dump_model(style) for style in styles],
            "grid": [dump_model(row) for row in grid],
        }
        digest = hashlib.sha256(
            json.dumps(
                identity,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return ScreenState(
            columns=self.screen.columns,
            rows=self.screen.lines,
            cursor=cursor,
            active_buffer=self.screen.active_buffer,
            timestamp_ms=timestamp_ms,
            event_index=event_index,
            styles=styles,
            grid=grid,
            hash=digest,
        )

    def close(self) -> None:
        """Match the old disposable screen API; pyte owns no external resource."""


def visible_text(state: ScreenState, trim_right: bool = True) -> str:
    lines = [row.text.rstrip() if trim_right else row.text for row in state.grid]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _row_columns(row: ScreenRow, column_count: int) -> list[str]:
    width_by_column = {entry.column: entry.width for entry in row.cell_widths}
    cells: list[str] = []
    text_index = 0
    for column in range(column_count):
        if width_by_column.get(column) == 0:
            cells.append("")
            continue
        if text_index >= len(row.text):
            cells.append(" ")
            continue
        cells.append(row.text[text_index])
        text_index += 1
    return cells


def _row_style_ids(row: ScreenRow, columns: int) -> list[int]:
    style_ids = [0] * columns
    for span in row.style_spans:
        stop = min(columns, span.start + span.length)
        for column in range(span.start, stop):
            style_ids[column] = span.style_id
    return style_ids


def _markup_color(label: str, color: DefaultColor | PaletteColor | RGBColor) -> str:
    if color.mode == "palette":
        return f"{label}=palette:{color.index}"
    if color.mode == "rgb":
        return f"{label}={color.value}"
    return ""


def _style_tokens(style: CellStyle) -> list[str]:
    tokens = [
        token
        for token in (
            _markup_color("fg", style.foreground),
            _markup_color("bg", style.background),
        )
        if token
    ]
    for name in (
        "bold",
        "italic",
        "dim",
        "underline",
        "blink",
        "inverse",
        "invisible",
        "strikethrough",
        "overline",
    ):
        if getattr(style, name):
            tokens.append(name)
    return tokens


def _escape_markup_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _tagged_text(text: str, tokens: Sequence[str]) -> str:
    escaped = _escape_markup_text(text)
    if not tokens or not escaped:
        return escaped
    return f"[{' '.join(tokens)}]{escaped}[/]"


def _visible_markup_lines(state: ScreenState, trim_right: bool) -> list[str]:
    """Render every screen row with compact style tags."""

    rendered_lines: list[str] = []
    for row in state.grid:
        cells = _row_columns(row, state.columns)
        style_ids = _row_style_ids(row, max(state.columns, len(cells)))
        if len(cells) < state.columns:
            cells.extend([" "] * (state.columns - len(cells)))
        if len(style_ids) < len(cells):
            style_ids.extend([0] * (len(cells) - len(style_ids)))

        end = len(cells)
        if trim_right:
            while end > 0 and cells[end - 1] in ("", " ") and style_ids[end - 1] == 0:
                end -= 1

        parts: list[str] = []
        start = 0
        while start < end:
            style_id = style_ids[start]
            stop = start + 1
            while stop < end and style_ids[stop] == style_id:
                stop += 1
            text = "".join(cells[start:stop])
            if style_id == 0:
                parts.append(_escape_markup_text(text))
            else:
                style = state.styles[style_id]
                parts.append(_tagged_text(text, _style_tokens(style)))
            start = stop
        rendered_lines.append("".join(parts))

    return rendered_lines


def visible_markup(state: ScreenState, trim_right: bool = True) -> str:
    """Render visible text with compact style tags for LLM-facing prompts.

    The markup is intentionally not ANSI. It is a stable, readable projection of the
    structured screen state:

    ``[fg=palette:196 bg=#101010 bold inverse]selected text[/]``

    Unstyled text is emitted unchanged. When trimming, default-styled trailing spaces
    are removed but styled trailing cells are kept because background color can be the
    only visible evidence of a selection or highlight.
    """

    rendered_lines = _visible_markup_lines(state, trim_right)
    if trim_right:
        while rendered_lines and not rendered_lines[-1]:
            rendered_lines.pop()
    return "\n".join(rendered_lines)


def visible_styled_grid(state: ScreenState) -> str:
    """Render every numbered terminal row while retaining visible cell styles."""

    row_width = max(2, len(str(state.rows - 1)))
    return "\n".join(
        f"{index:0{row_width}d}|{line}"
        for index, line in enumerate(_visible_markup_lines(state, trim_right=True))
    )
