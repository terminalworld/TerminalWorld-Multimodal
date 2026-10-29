from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tw_mm.tools.limits import (
    MAX_KEYSTROKE_DELAY_MS,
    MAX_KEYSTROKE_RAW_CHARS,
    MAX_KEYSTROKE_WAIT_SECONDS,
    MAX_WAIT_TIMEOUT_MS,
    validate_keystroke_event_count,
)


class ToolArguments(BaseModel):
    """Strict base model for every agent-facing tool request."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
    )


class KeystrokeArguments(ToolArguments):
    keys: str = Field(
        min_length=1,
        max_length=MAX_KEYSTROKE_RAW_CHARS,
        description="VimGolf-style keystroke sequence.",
    )
    delay_ms: int = Field(default=20, ge=0, le=MAX_KEYSTROKE_DELAY_MS)
    wait_after: float = Field(
        default=0.2,
        ge=0,
        le=MAX_KEYSTROKE_WAIT_SECONDS,
    )

    @model_validator(mode="after")
    def validate_sequence_size(self) -> "KeystrokeArguments":
        validate_keystroke_event_count(self.keys)
        return self


class ObserveGridArguments(ToolArguments):
    format: Literal["plain", "grid", "styled-grid", "markup", "json"] = "plain"
    settle: bool = True


# Frames of a grid recording render like observe_grid. 'json' is left out: a
# structured frame is ~65 KB, so a recording of them could not be delivered.
GridFrameFormat = Literal["plain", "grid", "styled-grid", "markup"]


class WaitArguments(ToolArguments):
    mode: Literal["delay", "idle", "text", "regex", "change"]
    timeout_ms: int = Field(default=5000, ge=1, le=MAX_WAIT_TIMEOUT_MS)
    duration_ms: int | None = Field(default=None, ge=0, le=MAX_WAIT_TIMEOUT_MS)
    idle_ms: int | None = Field(default=None, ge=1, le=MAX_WAIT_TIMEOUT_MS)
    value: str | None = Field(default=None, min_length=1, max_length=1024)
    format: Literal["plain", "grid", "styled-grid", "markup", "json"] = "plain"

    @model_validator(mode="after")
    def validate_condition(self) -> "WaitArguments":
        if self.mode == "delay" and self.duration_ms is None:
            raise ValueError("wait mode 'delay' requires duration_ms")
        if self.mode in {"text", "regex"} and not self.value:
            raise ValueError(f"wait mode {self.mode!r} requires value")
        if self.mode == "regex" and self.value is not None:
            import re

            try:
                re.compile(self.value)
            except re.error as exc:
                raise ValueError(f"invalid regex: {exc}") from exc
        return self


class TerminalScrollArguments(ToolArguments):
    direction: Literal["up", "down"]
    amount: int = Field(default=1, ge=1, le=50)
    wait_after: float = Field(default=0.2, ge=0, le=30)


class MouseClickArguments(ToolArguments):
    """Address the click in screenshot pixels or in terminal cells.

    Pixel addressing (x, y, based_on_capture_index) is the screenshot channel's
    form and requires the capture the coordinates were read from. Cell
    addressing (column, row) is the text-grid channel's form: zero-based
    coordinates from observe_grid, no screenshot needed.
    """

    x: int | None = Field(default=None, ge=0, le=16383)
    y: int | None = Field(default=None, ge=0, le=16383)
    based_on_capture_index: int | None = Field(default=None, ge=0)
    column: int | None = Field(default=None, ge=0, le=1023)
    row: int | None = Field(default=None, ge=0, le=511)
    button: Literal["left"] = "left"
    clicks: Literal[1] = 1
    wait_after: float = Field(default=0.2, ge=0, le=10)

    @model_validator(mode="after")
    def validate_addressing(self) -> "MouseClickArguments":
        pixel = (self.x, self.y, self.based_on_capture_index)
        cell = (self.column, self.row)
        if all(value is not None for value in pixel) and all(
            value is None for value in cell
        ):
            return self
        if all(value is not None for value in cell) and all(
            value is None for value in pixel
        ):
            return self
        raise ValueError(
            "Provide either x, y and based_on_capture_index (screenshot pixels) "
            "or column and row (terminal cells), not a mix."
        )

    @property
    def uses_cells(self) -> bool:
        return self.column is not None


# mouse_click as an episode without screenshots offers it. Pixel addressing
# needs a current_shot capture to read the coordinates from, so a text-only
# episode is not shown that form at all. The docstring is the schema
# description the agent reads, so it names only the text channel.
class MouseClickCellArguments(ToolArguments):
    """Click a terminal cell: zero-based column and row read from observe_grid."""

    column: int = Field(ge=0, le=1023)
    row: int = Field(ge=0, le=511)
    button: Literal["left"] = "left"
    clicks: Literal[1] = 1
    wait_after: float = Field(default=0.2, ge=0, le=10)


class MouseDragArguments(ToolArguments):
    start_x: int = Field(ge=0, le=16383)
    start_y: int = Field(ge=0, le=16383)
    end_x: int = Field(ge=0, le=16383)
    end_y: int = Field(ge=0, le=16383)
    based_on_capture_index: int = Field(ge=0)
    button: Literal["left"] = "left"
    duration_ms: int = Field(default=400, ge=0, le=5000)
    steps: int = Field(default=30, ge=1, le=200)
    wait_after: float = Field(default=0.2, ge=0, le=10)

    @model_validator(mode="after")
    def validate_distinct_endpoints(self) -> "MouseDragArguments":
        if self.start_x == self.end_x and self.start_y == self.end_y:
            raise ValueError("Mouse drag start and end coordinates must differ")
        return self


# mouse_drag as an episode without screenshots offers it: the same drag, its
# endpoints addressed by terminal cell. Pixel endpoints need a current_shot
# capture to be read from, so a text-only episode is not shown that form. The
# docstring is the schema description the agent reads, so it names only the
# text channel.
class MouseDragCellArguments(ToolArguments):
    """Drag between two terminal cells: zero-based columns and rows read from observe_grid."""

    start_column: int = Field(ge=0, le=1023)
    start_row: int = Field(ge=0, le=511)
    end_column: int = Field(ge=0, le=1023)
    end_row: int = Field(ge=0, le=511)
    button: Literal["left"] = "left"
    duration_ms: int = Field(default=400, ge=0, le=5000)
    steps: int = Field(default=30, ge=1, le=200)
    wait_after: float = Field(default=0.2, ge=0, le=10)

    @model_validator(mode="after")
    def validate_distinct_endpoints(self) -> "MouseDragCellArguments":
        if (self.start_column, self.start_row) == (self.end_column, self.end_row):
            raise ValueError("Mouse drag start and end cells must differ")
        return self


class CurrentShotArguments(ToolArguments):
    pass


class LastKFramesArguments(ToolArguments):
    k: int = Field(default=4, ge=1, le=100)


class LastKGridsArguments(ToolArguments):
    k: int = Field(default=4, ge=1, le=100)


class GridVideoStartArguments(ToolArguments):
    fps: int = Field(default=5, ge=1, le=60)
    max_seconds: int = Field(default=120, ge=1, le=600)
    label: str | None = Field(default=None, min_length=1, max_length=128)


class GridVideoStatusArguments(ToolArguments):
    pass


class GridVideoStopArguments(ToolArguments):
    frame_fps: float | None = Field(default=None, gt=0, le=60)
    format: GridFrameFormat = "styled-grid"


class ViewGridVideoArguments(ToolArguments):
    artifact_id: str = Field(
        min_length=16,
        max_length=143,
        pattern=r"^grid-recording:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$",
    )
    start_time: float = Field(default=0.0, ge=0, le=86400)
    end_time: float | None = Field(default=None, gt=0, le=86400)
    frame_fps: float | None = Field(default=None, gt=0, le=60)
    format: GridFrameFormat = "styled-grid"
    label: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_interval(self) -> "ViewGridVideoArguments":
        if self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError("end_time must be greater than start_time")
        return self


class ViewImageArguments(ToolArguments):
    path: str = Field(min_length=1, max_length=4096, pattern=r"^/app(?:/|$)")
    label: str | None = Field(default=None, min_length=1, max_length=128)


class ViewVideoArguments(ToolArguments):
    path: str | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        pattern=r"^/app(?:/|$)",
    )
    artifact_id: str | None = Field(
        default=None,
        min_length=11,
        max_length=138,
        pattern=r"^recording:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$",
    )
    start_time: float = Field(default=0.0, ge=0, le=86400)
    end_time: float | None = Field(default=None, gt=0, le=86400)
    frame_fps: float | None = Field(default=None, gt=0, le=60)
    label: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_video_request(self) -> "ViewVideoArguments":
        if (self.path is None) == (self.artifact_id is None):
            raise ValueError("Provide exactly one of path or artifact_id")
        if self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError("end_time must be greater than start_time")
        return self


class VideoStartArguments(ToolArguments):
    fps: int = Field(default=5, ge=1, le=60)
    max_seconds: int = Field(default=120, ge=1, le=600)
    label: str | None = Field(default=None, min_length=1, max_length=128)


class VideoStatusArguments(ToolArguments):
    pass


class VideoStopArguments(ToolArguments):
    frame_fps: float | None = Field(default=None, gt=0, le=60)


class FinishArguments(ToolArguments):
    pass


TOOL_ARGUMENT_MODELS: dict[str, type[ToolArguments]] = {
    "keystroke": KeystrokeArguments,
    "observe_grid": ObserveGridArguments,
    "wait": WaitArguments,
    "last_k_grids": LastKGridsArguments,
    "grid_video_start": GridVideoStartArguments,
    "grid_video_status": GridVideoStatusArguments,
    "grid_video_stop": GridVideoStopArguments,
    "view_grid_video": ViewGridVideoArguments,
    "terminal_scroll": TerminalScrollArguments,
    "mouse_click": MouseClickArguments,
    "mouse_drag": MouseDragArguments,
    "current_shot": CurrentShotArguments,
    "last_k_frames": LastKFramesArguments,
    "view_image": ViewImageArguments,
    "view_video": ViewVideoArguments,
    "video_start": VideoStartArguments,
    "video_status": VideoStatusArguments,
    "video_stop": VideoStopArguments,
    "finish": FinishArguments,
}

# The tool pixel coordinates are read from. An episode without it has no
# screenshot channel, and a tool that could address or return screenshots is
# offered in its text-channel form instead.
SCREENSHOT_TOOL = "current_shot"
TEXT_CHANNEL_ARGUMENT_MODELS: dict[str, type[ToolArguments]] = {
    "mouse_click": MouseClickCellArguments,
    "mouse_drag": MouseDragCellArguments,
}


def argument_models_for(tool_names: Iterable[str]) -> dict[str, type[ToolArguments]]:
    """Each enabled tool's argument model, as an episode with these tools offers it."""
    names = frozenset(tool_names)
    text_only = SCREENSHOT_TOOL not in names
    return {
        name: TEXT_CHANNEL_ARGUMENT_MODELS.get(name, model) if text_only else model
        for name, model in TOOL_ARGUMENT_MODELS.items()
        if name in names
    }
