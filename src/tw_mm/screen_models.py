"""Validated contracts for the rendered text-grid observation channel.

Ported from the upstream TUI suite's ``models.py``: only the screen-state
models survive, since the recording pipeline they also served stays in the
legacy repository. The camelCase JSON alias contract is kept so grid
observations serialize exactly as the TUI packs' trajectories did.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def _to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


class TWModel(BaseModel):
    """Strict model with the camelCase JSON contract used by TerminalWorld."""

    model_config = ConfigDict(
        alias_generator=_to_camel,
        populate_by_name=True,
        extra="forbid",
    )


PositiveInt = Annotated[int, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]


class DefaultColor(TWModel):
    mode: Literal["default"] = "default"


class PaletteColor(TWModel):
    mode: Literal["palette"] = "palette"
    index: Annotated[int, Field(ge=0, le=255)]


class RGBColor(TWModel):
    mode: Literal["rgb"] = "rgb"
    value: Annotated[str, Field(pattern=r"^#[0-9a-f]{6}$")]


Color = Annotated[
    DefaultColor | PaletteColor | RGBColor,
    Field(discriminator="mode"),
]


class CellStyle(TWModel):
    foreground: Color = Field(default_factory=DefaultColor)
    background: Color = Field(default_factory=DefaultColor)
    bold: bool = False
    italic: bool = False
    dim: bool = False
    underline: bool = False
    blink: bool = False
    inverse: bool = False
    invisible: bool = False
    strikethrough: bool = False
    overline: bool = False


class StyleSpan(TWModel):
    start: NonNegativeInt
    length: PositiveInt
    style_id: PositiveInt


class CellWidth(TWModel):
    column: NonNegativeInt
    width: Literal[0, 2]


class ScreenRow(TWModel):
    text: str
    wrapped: bool = False
    style_spans: list[StyleSpan] = Field(default_factory=list)
    cell_widths: list[CellWidth] = Field(default_factory=list)


class CursorState(TWModel):
    x: NonNegativeInt
    y: NonNegativeInt
    visible: bool


class ScreenState(TWModel):
    schema_version: Literal[1] = 1
    columns: PositiveInt
    rows: PositiveInt
    cursor: CursorState
    active_buffer: Literal["normal", "alternate"]
    timestamp_ms: NonNegativeFloat
    event_index: Annotated[int, Field(ge=-1)]
    styles: Annotated[list[CellStyle], Field(min_length=1)]
    grid: list[ScreenRow]
    hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def validate_screen_geometry(self) -> ScreenState:
        if len(self.grid) != self.rows:
            raise ValueError(f"grid has {len(self.grid)} rows; expected {self.rows}")
        if self.cursor.x > self.columns or self.cursor.y >= self.rows:
            raise ValueError("cursor is outside the terminal bounds")
        for row in self.grid:
            for span in row.style_spans:
                if span.start + span.length > self.columns or span.style_id >= len(
                    self.styles
                ):
                    raise ValueError(
                        "style span is outside the grid or references a missing style"
                    )
            if any(cell.column >= self.columns for cell in row.cell_widths):
                raise ValueError("cell-width entry is outside the grid")
        return self


def dump_model(model: BaseModel) -> dict[str, Any]:
    """Return the stable JSON-facing representation."""

    return model.model_dump(mode="json", by_alias=True, exclude_none=True)
