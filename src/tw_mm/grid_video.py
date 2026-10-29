"""Grid recordings: the text channel's counterpart of terminal video.

A pixel recording runs ffmpeg against the X display at a fixed frame rate
between ``video_start`` and ``video_stop``. A grid recording does the same
against the text channel: a sampler thread reads the emulator that the PTY
follower keeps current, ``fps`` times a second, until it is stopped or
``max_seconds`` have passed. Every frame is the whole screen state -- text,
colors, styles, cursor -- so any interval can later be rendered in any of
observe_grid's text formats, exactly as observe_grid would have shown it.

Frames are stored compressed in one append-only file in the run directory
(the analysis artifact) with an in-memory index. A sample taken while the
application wrote nothing new reuses the previous frame's bytes.

Controller-only: imports the emulator. Nothing here reaches the agent except
through the tool functions.
"""

from __future__ import annotations

import bisect
import json
import threading
import time
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from tw_mm.screen_models import ScreenState
from tw_mm.text_channel import render_grid
from tw_mm.tools.limits import MAX_GRID_DELIVERY_BYTES, MAX_GRID_DELIVERY_FRAMES

ARTIFACT_PREFIX = "grid-recording:"


class GridFrameSource(Protocol):
    """What the sampler reads: the text channel."""

    event_index: int

    def snapshot(self) -> ScreenState:
        ...


@dataclass(frozen=True)
class GridFrame:
    index: int
    time_seconds: float
    screen_hash: str
    offset: int
    length: int


class GridRecording:
    """One recording: a sampler thread, its frame file and its index."""

    def __init__(
        self,
        source: GridFrameSource,
        *,
        recording_id: str,
        recording_index: int,
        label: str | None,
        fps: int,
        max_seconds: int,
        frames_path: Path,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive.")
        if max_seconds <= 0:
            raise ValueError("max_seconds must be positive.")
        self.source = source
        self.recording_id = recording_id
        self.recording_index = recording_index
        self.label = label
        self.fps = fps
        self.max_seconds = max_seconds
        self.frames_path = frames_path
        self.index_path = frames_path.with_suffix(".index.json")
        self._clock = clock
        self._frames: list[GridFrame] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._file: Any = None
        self._started_monotonic: float | None = None
        self.started_at: float | None = None
        self.capture_ended_seconds: float | None = None
        self.stopped_by_limit = False
        self.stopped = False
        self.error: str | None = None
        self._loaded: tuple[int, ScreenState] | None = None

    @property
    def artifact_id(self) -> str:
        return f"{ARTIFACT_PREFIX}{self.recording_id}"

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def start(self) -> None:
        self.frames_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.frames_path.open("wb")
        self._started_monotonic = self._clock()
        self.started_at = time.time()
        self._thread = threading.Thread(
            target=self._run,
            name=f"tw-mm-grid-video-{self.recording_id}",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        assert self._started_monotonic is not None
        period = 1.0 / self.fps
        start = self._started_monotonic
        next_due = start
        last: GridFrame | None = None
        last_event: int | None = None
        try:
            while not self._stop.is_set():
                elapsed = self._clock() - start
                if elapsed >= self.max_seconds:
                    self.stopped_by_limit = True
                    break
                event = self.source.event_index
                if last is not None and event == last_event:
                    # Nothing reached the emulator since the last sample:
                    # the screen is the same, so is the frame.
                    frame = GridFrame(
                        index=len(self._frames),
                        time_seconds=elapsed,
                        screen_hash=last.screen_hash,
                        offset=last.offset,
                        length=last.length,
                    )
                else:
                    state = self.source.snapshot()
                    payload = zlib.compress(state.model_dump_json().encode(), 1)
                    offset = self._file.tell()
                    self._file.write(payload)
                    frame = GridFrame(
                        index=len(self._frames),
                        time_seconds=elapsed,
                        screen_hash=state.hash,
                        offset=offset,
                        length=len(payload),
                    )
                    last_event = event
                with self._lock:
                    self._frames.append(frame)
                last = frame
                next_due += period
                delay = next_due - self._clock()
                if delay < 0:
                    # Behind schedule (a slow capture): carry on from now
                    # rather than bursting to catch up.
                    next_due = self._clock()
                else:
                    self._stop.wait(delay)
        except Exception as exc:  # the recording ends; status reports why
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.capture_ended_seconds = self._clock() - start
            self._file.flush()

    @property
    def capturing(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> dict[str, Any]:
        """End the recording (if still capturing) and seal its files."""
        if not self.stopped:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=10)
            if self._file is not None:
                self._file.close()
            self.stopped = True
            self.index_path.write_text(
                json.dumps(
                    {**self.describe(), "frames": [asdict(f) for f in self.frames]},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
        if not self.frames:
            raise RuntimeError(
                "The grid recording captured no frames"
                + (f": {self.error}" if self.error else ".")
            )
        return self.describe()

    @property
    def frames(self) -> list[GridFrame]:
        with self._lock:
            return list(self._frames)

    @property
    def duration_seconds(self) -> float:
        if self.capture_ended_seconds is not None:
            return self.capture_ended_seconds
        if self._started_monotonic is None:
            return 0.0
        return self._clock() - self._started_monotonic

    def describe(self) -> dict[str, Any]:
        frames = self.frames
        duration = self.duration_seconds
        return {
            "recording_id": self.recording_id,
            "recording_index": self.recording_index,
            "artifact_id": self.artifact_id,
            "label": self.label,
            "fps": self.fps,
            "max_seconds": self.max_seconds,
            "started_at": self.started_at,
            "duration_seconds": round(duration, 3),
            "frame_count": len(frames),
            "distinct_frame_count": len({frame.offset for frame in frames}),
            "stopped_by_limit": self.stopped_by_limit,
            "error": self.error,
        }

    def status(self) -> dict[str, Any]:
        return {"active": self.capturing, **self.describe()}

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def select(
        self,
        start_time: float = 0.0,
        end_time: float | None = None,
        frame_fps: float | None = None,
    ) -> list[GridFrame]:
        """The frames an interval delivers.

        Without ``frame_fps``: every recorded frame in ``[start, end)``
        (``end`` omitted: to the last frame). With it: one frame per
        ``1/frame_fps`` seconds from ``start``, each the latest frame recorded
        at or before that instant -- what a video resampled to that rate
        shows.
        """
        frames = self.frames
        if not frames:
            return []
        duration = max(self.duration_seconds, frames[-1].time_seconds)
        if start_time > duration:
            raise ValueError(
                f"start_time {start_time} is beyond the recording "
                f"({duration:.3f} s)."
            )
        end = duration if end_time is None else min(end_time, duration)
        inclusive_end = end_time is None or end_time >= duration
        times = [frame.time_seconds for frame in frames]
        if frame_fps is None:
            return [
                frame
                for frame in frames
                if frame.time_seconds >= start_time
                and (
                    frame.time_seconds <= end
                    if inclusive_end
                    else frame.time_seconds < end
                )
            ]
        selected: list[GridFrame] = []
        step = 1.0 / frame_fps
        instant = start_time
        while instant < end or not selected:
            position = bisect.bisect_right(times, instant) - 1
            selected.append(frames[max(position, 0)])
            instant = start_time + len(selected) * step
        return selected

    def load(self, frame: GridFrame) -> ScreenState:
        if self._loaded is not None and self._loaded[0] == frame.offset:
            return self._loaded[1]
        with self.frames_path.open("rb") as file:
            file.seek(frame.offset)
            payload = file.read(frame.length)
        state = ScreenState.model_validate_json(zlib.decompress(payload))
        self._loaded = (frame.offset, state)
        return state

    def deliver(
        self,
        *,
        start_time: float = 0.0,
        end_time: float | None = None,
        frame_fps: float | None = None,
        fmt: str = "styled-grid",
    ) -> dict[str, Any]:
        """Render an interval for the agent, within the transport ceiling.

        A selection over the ceiling is described (frame count, and bytes
        when it was rendered) with its frames left out; the agent side turns
        that into a request for a shorter interval, as it does with its own
        per-turn budget.
        """
        selected = self.select(start_time, end_time, frame_fps)
        if not selected:
            raise ValueError("The selected interval contains no grid frames.")
        state = self.load(selected[0])
        result: dict[str, Any] = {
            "format": fmt,
            "columns": state.columns,
            "rows": state.rows,
            "start_time_seconds": start_time,
            "end_time_seconds": (
                round(self.duration_seconds, 3) if end_time is None else end_time
            ),
            "requested_frame_count": len(selected),
        }
        if len(selected) > MAX_GRID_DELIVERY_FRAMES:
            result["frames_omitted"] = (
                f"{len(selected)} frames exceed the {MAX_GRID_DELIVERY_FRAMES}-frame "
                "delivery ceiling"
            )
            return result
        rendered: dict[int, str] = {}
        frames: list[dict[str, Any]] = []
        total = 0
        for frame in selected:
            text = rendered.get(frame.offset)
            if text is None:
                rendered_value = render_grid(self.load(frame), fmt)
                text = rendered_value if isinstance(rendered_value, str) else ""
                rendered[frame.offset] = text
            total += len(text.encode("utf-8"))
            frames.append(
                {
                    "index": frame.index,
                    "time_seconds": round(frame.time_seconds, 3),
                    "screen_text": text,
                }
            )
        result["requested_bytes"] = total
        if total > MAX_GRID_DELIVERY_BYTES:
            result["frames_omitted"] = (
                f"{total} bytes exceed the {MAX_GRID_DELIVERY_BYTES}-byte "
                "delivery ceiling"
            )
            return result
        result["frames"] = frames
        return result
