from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from tw_mm.tools.limits import DEFAULT_GRID_BYTE_BUDGET, DEFAULT_GRID_FRAME_BUDGET


RunCommand = Callable[..., subprocess.CompletedProcess[str]]
VideoDeliveryMode = Literal["native_video", "frames"]
ScaledFrameFormat = Literal["png", "webp"]

# Delivered video frames are scaled down to this width. Recordings at or
# below it (every 120-column task) pass through unscaled.
FRAME_MAX_WIDTH = 1280
# Scaling interpolates every glyph edge, so a scaled frame roughly doubles in
# PNG size (a 1400x1880 science frame: ~1.1 MB). Lossless WebP of the same
# PNG is ~28% smaller and decodes pixel-identical.
WEBP_CONVERSION_WORKERS = 8
WEBP_FRAME_OUTPUT_OPTIONS = (
    "-c:v",
    "libwebp",
    "-lossless",
    "1",
    "-compression_level",
    "4",
)


@dataclass(frozen=True)
class ImageAttachment:
    path: Path
    label: str
    timestamp_seconds: float | None = None
    source_timestamp_seconds: float | None = None


@dataclass(frozen=True)
class VideoAttachment:
    path: Path
    mime_type: str
    duration_seconds: float
    frame_rate: float | None
    frame_count: int | None
    sha256: str | None


def result_for_model(
    result: dict[str, Any],
    delivery: dict[str, Any] | None,
) -> dict[str, Any]:
    """The tool result a runtime puts in the model's turn.

    A grid delivery refused for this turn's budget must not reach the model
    anyway inside the raw result: its frames are dropped and the delivery
    note says how to ask for a smaller one.
    """
    if (
        delivery is not None
        and delivery.get("status") == "grid_budget_exceeded"
        and "frames" in result
    ):
        return {key: value for key, value in result.items() if key != "frames"}
    return result


@dataclass(frozen=True)
class BridgeObservation:
    text: str
    image_attachments: tuple[ImageAttachment, ...]
    video_attachments: tuple[VideoAttachment, ...]
    delivery: dict[str, Any] | None = None

    @property
    def image_paths(self) -> tuple[Path, ...]:
        return tuple(attachment.path for attachment in self.image_attachments)

    @property
    def video_paths(self) -> tuple[Path, ...]:
        return tuple(attachment.path for attachment in self.video_attachments)


class FrameBudgetExceeded(ValueError):
    def __init__(
        self,
        *,
        requested_frames: int,
        maximum_frames: int,
        frame_rate: float,
    ) -> None:
        self.requested_frames = requested_frames
        self.maximum_frames = maximum_frames
        self.frame_rate = frame_rate
        super().__init__(
            f"Requested video delivery needs approximately {requested_frames} "
            f"frames; this adapter accepts at most {maximum_frames} per turn."
        )

    @property
    def suggested_max_duration(self) -> float:
        return self.maximum_frames / self.frame_rate


class NoFramesInClip(ValueError):
    """The selected interval holds no frame at the requested frame rate.

    A clip shorter than one sampling period (0.4 s at frame_fps 1) is a valid
    request that yields nothing to deliver. It goes back to the agent like an
    over-budget clip, which chooses new parameters; it never ends the episode
    and no frame is substituted for the ones it asked for.
    """

    def __init__(self, *, duration_seconds: float, frame_rate: float | None) -> None:
        self.duration_seconds = duration_seconds
        self.frame_rate = frame_rate
        super().__init__(
            f"No frame falls inside the {duration_seconds:.3f}s clip at "
            f"{frame_rate} frames per second."
        )


class ObservationBridge:
    """Validate MM artifacts and encode them for an agent's input capabilities."""

    def __init__(
        self,
        *,
        allowed_roots: tuple[Path, ...],
        video_delivery: VideoDeliveryMode = "frames",
        video_frame_budget: int = 64,
        grid_frame_budget: int = DEFAULT_GRID_FRAME_BUDGET,
        grid_byte_budget: int = DEFAULT_GRID_BYTE_BUDGET,
        frame_root: str | Path = "/tmp/tw-mm-video-frames",
        ffmpeg_executable: str | None = None,
        run_command: RunCommand = subprocess.run,
        scaled_frame_format: ScaledFrameFormat = "png",
    ) -> None:
        if not allowed_roots:
            raise ValueError("At least one artifact root is required")
        if video_delivery not in {"native_video", "frames"}:
            raise ValueError(f"Unsupported video delivery mode: {video_delivery}")
        if scaled_frame_format not in {"png", "webp"}:
            raise ValueError(f"Unsupported scaled frame format: {scaled_frame_format}")
        # Only frames from recordings wider than FRAME_MAX_WIDTH use this
        # format; narrower ones stay PNG, byte for byte as before.
        self.scaled_frame_format = scaled_frame_format
        if video_frame_budget <= 0 or video_frame_budget > 512:
            raise ValueError("video_frame_budget must be between 1 and 512")
        self.allowed_roots = tuple(root.resolve() for root in allowed_roots)
        self.video_delivery = video_delivery
        self.video_frame_budget = video_frame_budget
        if grid_frame_budget <= 0 or grid_byte_budget <= 0:
            raise ValueError("grid budgets must be positive")
        self.grid_frame_budget = grid_frame_budget
        self.grid_byte_budget = grid_byte_budget
        self.frame_root = Path(frame_root)
        self.ffmpeg_executable = ffmpeg_executable
        self.run_command = run_command

    def _validate_path(self, raw_path: str) -> Path:
        path = Path(raw_path).resolve()
        if not any(path.is_relative_to(root) for root in self.allowed_roots):
            raise PermissionError(
                f"Observation path is outside mounted artifact roots: {raw_path}"
            )
        if not path.is_file():
            raise FileNotFoundError(path)
        return path

    def _resolve_ffmpeg_executable(self) -> str:
        if self.ffmpeg_executable:
            return self.ffmpeg_executable
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            self.ffmpeg_executable = system_ffmpeg
            return system_ffmpeg
        from imageio_ffmpeg import get_ffmpeg_exe

        self.ffmpeg_executable = get_ffmpeg_exe()
        return self.ffmpeg_executable

    @staticmethod
    def _positive_float(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            candidate = float(value)
            if math.isfinite(candidate) and candidate > 0:
                return candidate
        return None

    @staticmethod
    def _positive_int(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int) and value > 0:
            return value
        return None

    def _video_attachment(
        self,
        path: Path,
        result: dict[str, Any],
    ) -> VideoAttachment:
        duration = self._positive_float(result.get("duration_seconds"))
        frame_rate = self._positive_float(result.get("frame_rate"))
        if frame_rate is None:
            frame_rate = self._positive_float(result.get("fps"))
        frame_count = self._positive_int(result.get("frame_count"))

        if duration is None or frame_rate is None:
            from imageio_ffmpeg import read_frames

            reader = read_frames(str(path))
            try:
                metadata = next(reader)
            finally:
                reader.close()
            if duration is None:
                duration = self._positive_float(metadata.get("duration"))
            if frame_rate is None:
                frame_rate = self._positive_float(metadata.get("fps"))
            if frame_count is None:
                frame_count = self._positive_int(metadata.get("nframes"))

        if duration is None:
            raise ValueError(f"Cannot determine video duration for {path}")
        if frame_count is None and frame_rate is not None:
            frame_count = max(1, int(round(duration * frame_rate)))

        sha256 = result.get("sha256")
        if not isinstance(sha256, str) or not sha256:
            sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

        mime_type = result.get("mime_type")
        if not isinstance(mime_type, str) or not mime_type:
            mime_type = "video/mp4"

        return VideoAttachment(
            path=path,
            mime_type=mime_type,
            duration_seconds=duration,
            frame_rate=frame_rate,
            frame_count=frame_count,
            sha256=sha256,
        )

    def _convert_frames_to_webp(
        self,
        frame_paths: tuple[Path, ...],
    ) -> tuple[Path, ...]:
        """Re-encode extracted PNG frames as lossless WebP, in parallel.

        The PNG frames are the ones every other delivery sends, so the WebP
        frames decode to exactly their pixels. libwebp encodes one frame per
        process at ~1 s for 1280x1718; running several keeps a 64-frame
        delivery close to the PNG path's latency.
        """
        ffmpeg = self._resolve_ffmpeg_executable()

        def convert(png: Path) -> Path:
            webp = png.with_suffix(".webp")
            self.run_command(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    # ffmpeg sizes its thread pools from the host's cores;
                    # one image needs one thread, and eight processes must
                    # stay well inside the agent container's pid limit.
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-i",
                    str(png),
                    *WEBP_FRAME_OUTPUT_OPTIONS,
                    "-y",
                    str(webp),
                ],
                shell=False,
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            png.unlink()
            return webp

        with ThreadPoolExecutor(max_workers=WEBP_CONVERSION_WORKERS) as pool:
            return tuple(pool.map(convert, frame_paths))

    def _extract_all_requested_frames(
        self,
        video: VideoAttachment,
        result: dict[str, Any],
    ) -> tuple[tuple[ImageAttachment, ...], dict[str, Any]]:
        requested_fps = self._positive_float(
            result.get("requested_frame_fps")
        )
        target_fps = requested_fps or video.frame_rate
        if target_fps is None:
            raise ValueError(
                f"Cannot determine a frame rate for frame delivery: {video.path}"
            )

        if requested_fps is None and video.frame_count is not None:
            estimated_frames = video.frame_count
        else:
            estimated_frames = max(
                1,
                int(math.ceil(video.duration_seconds * target_fps)),
            )

        if estimated_frames > self.video_frame_budget:
            raise FrameBudgetExceeded(
                requested_frames=estimated_frames,
                maximum_frames=self.video_frame_budget,
                frame_rate=target_fps,
            )

        source_width = self._positive_int(result.get("width"))
        webp = (
            self.scaled_frame_format == "webp"
            and source_width is not None
            and source_width > FRAME_MAX_WIDTH
        )

        identity = hashlib.sha256(
            (
                f"{video.path}:{video.path.stat().st_size}:"
                f"{video.path.stat().st_mtime_ns}:{requested_fps}:"
                f"{self.video_frame_budget}" + (":webp" if webp else "")
            ).encode()
        ).hexdigest()[:16]
        output_dir = self.frame_root / identity
        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_pattern = output_dir / "frame_%06d.png"

        filters = []
        if requested_fps is not None:
            filters.append(f"fps={requested_fps:.8f}")
        filters.append(f"scale=min({FRAME_MAX_WIDTH}\\,iw):-2")

        self.run_command(
            [
                self._resolve_ffmpeg_executable(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video.path),
                "-map",
                "0:v:0",
                "-vf",
                ",".join(filters),
                # Every filtered frame is written as it comes. -fps_mode is
                # what ffmpeg 5.1+ calls the old -vsync, which ffmpeg 9
                # removed; "passthrough" is -vsync 0 (identical frames,
                # checked byte for byte on ffmpeg 7.0.2, 2026-11-02).
                "-fps_mode",
                "passthrough",
                "-y",
                str(output_pattern),
            ],
            shell=False,
            check=True,
            capture_output=True,
            text=True,
            timeout=max(60, int(video.duration_seconds * 3) + 30),
        )

        frame_paths = tuple(sorted(output_dir.glob("frame_*.png")))
        if not frame_paths:
            shutil.rmtree(output_dir)
            raise NoFramesInClip(
                duration_seconds=video.duration_seconds,
                frame_rate=target_fps,
            )
        if len(frame_paths) > self.video_frame_budget:
            shutil.rmtree(output_dir)
            raise FrameBudgetExceeded(
                requested_frames=len(frame_paths),
                maximum_frames=self.video_frame_budget,
                frame_rate=target_fps,
            )
        if webp:
            frame_paths = self._convert_frames_to_webp(frame_paths)

        clip_start = self._positive_float(result.get("start_time_seconds")) or 0.0
        interval = 1.0 / target_fps
        attachments = tuple(
            ImageAttachment(
                path=path,
                label=f"video_frame_{index:06d}",
                timestamp_seconds=min(
                    index * interval,
                    max(video.duration_seconds - 0.000001, 0.0),
                ),
                source_timestamp_seconds=clip_start
                + min(
                    index * interval,
                    max(video.duration_seconds - 0.000001, 0.0),
                ),
            )
            for index, path in enumerate(frame_paths)
        )

        reported_source_count = self._positive_int(
            result.get("frame_count")
        )
        source_count = (
            len(attachments)
            if requested_fps is None and reported_source_count is None
            else reported_source_count
        )
        lossless = (
            requested_fps is None
            and (
                reported_source_count is None
                or reported_source_count == len(attachments)
            )
        )
        delivery = {
            "mode": "frames",
            "status": "delivered",
            "source_video_path": str(video.path),
            "source_sha256": video.sha256,
            "source_duration_seconds": video.duration_seconds,
            "source_frame_rate": video.frame_rate,
            "source_frame_count": source_count,
            "requested_frame_fps": requested_fps,
            "delivered_frame_count": len(attachments),
            "delivered_timestamps_seconds": [
                attachment.timestamp_seconds for attachment in attachments
            ],
            "source_timestamps_seconds": [
                attachment.source_timestamp_seconds for attachment in attachments
            ],
            "lossless_within_selected_clip": lossless,
            "timestamps_are_estimated": True,
        }
        return attachments, delivery

    def from_tool_result(
        self,
        result: dict[str, Any],
        *,
        video_delivery: VideoDeliveryMode | None = None,
    ) -> BridgeObservation:
        """Encode one tool result.

        ``video_delivery`` overrides the bridge's mode for this result only,
        for a runtime whose model chooses per call how a clip reaches it.
        """
        if video_delivery is not None and video_delivery not in {"native_video", "frames"}:
            raise ValueError(f"Unsupported video delivery mode: {video_delivery}")
        delivery_mode = video_delivery or self.video_delivery
        images: list[ImageAttachment] = []
        image_path = result.get("image_path")
        if isinstance(image_path, str):
            path = self._validate_path(image_path)
            images.append(ImageAttachment(path=path, label=path.stem))
        image_paths = result.get("image_paths")
        if isinstance(image_paths, list):
            for raw_path in image_paths:
                if isinstance(raw_path, str):
                    path = self._validate_path(raw_path)
                    images.append(ImageAttachment(path=path, label=path.stem))

        videos: list[VideoAttachment] = []
        delivery: dict[str, Any] | None = None
        tool_name = result.get("tool")
        video_path = result.get("video_path")
        if (
            result.get("ok") is True
            and tool_name in {"video_stop", "view_video"}
            and isinstance(video_path, str)
        ):
            video = self._video_attachment(
                self._validate_path(video_path),
                result,
            )
            videos.append(video)
            if delivery_mode == "native_video":
                delivery = {
                    "mode": "native_video",
                    "status": "delivered",
                    "source_video_path": str(video.path),
                    "source_sha256": video.sha256,
                    "source_duration_seconds": video.duration_seconds,
                    "source_frame_rate": video.frame_rate,
                    "source_frame_count": video.frame_count,
                    "delivered_video_count": 1,
                }
            else:
                try:
                    frame_images, delivery = self._extract_all_requested_frames(
                        video,
                        result,
                    )
                    images.extend(frame_images)
                except FrameBudgetExceeded as exc:
                    delivery = {
                        "mode": "frames",
                        "status": "frame_budget_exceeded",
                        "source_video_path": str(video.path),
                        "source_sha256": video.sha256,
                        "source_duration_seconds": video.duration_seconds,
                        "source_frame_rate": video.frame_rate,
                        "source_frame_count": video.frame_count,
                        "requested_frame_fps": self._positive_float(
                            result.get("requested_frame_fps")
                        ),
                        "requested_frames": exc.requested_frames,
                        "maximum_frames": exc.maximum_frames,
                        "suggested_max_duration_seconds": (
                            exc.suggested_max_duration
                        ),
                        "artifact_id": result.get("artifact_id"),
                        "source_reference": (
                            result.get("artifact_id")
                            or result.get("container_path")
                        ),
                        "message": (
                            "The selected clip is too dense for one model turn. "
                            "Call view_video again with the same path or "
                            "artifact_id and a shorter start_time/end_time "
                            "range, or explicitly request a lower frame_fps."
                        ),
                    }
                except NoFramesInClip as exc:
                    delivery = {
                        "mode": "frames",
                        "status": "no_frames_in_clip",
                        "source_video_path": str(video.path),
                        "source_sha256": video.sha256,
                        "source_duration_seconds": video.duration_seconds,
                        "source_frame_rate": video.frame_rate,
                        "source_frame_count": video.frame_count,
                        "requested_frame_fps": self._positive_float(
                            result.get("requested_frame_fps")
                        ),
                        "artifact_id": result.get("artifact_id"),
                        "source_reference": (
                            result.get("artifact_id")
                            or result.get("container_path")
                        ),
                        "message": (
                            "No frame falls inside the selected clip at the "
                            "requested frame rate, so nothing was delivered. "
                            "Call view_video again with the same path or "
                            "artifact_id and a longer start_time/end_time "
                            "range, or explicitly request a higher frame_fps."
                        ),
                    }

        if isinstance(result.get("frames"), list) or "frames_omitted" in result:
            text, delivery = self._render_grid_frames(result)
        else:
            text = self._render_result_text(result)

        return BridgeObservation(
            text=text,
            image_attachments=tuple(images),
            video_attachments=tuple(videos),
            delivery=delivery,
        )

    def _render_grid_frames(
        self, result: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Render a delivery of text grids (grid recording or grid history).

        Every frame is shown whole, in order, with its time. A delivery over
        this adapter's per-turn budget -- or one the server already left the
        frames out of -- is not sampled down: the model is told the size and
        asked for a shorter interval, a lower frame_fps or a more compact
        format, as with video frames.
        """
        frames = result.get("frames")
        frames = frames if isinstance(frames, list) else []
        header = {
            key: value for key, value in result.items() if key != "frames"
        }
        columns = result.get("columns")
        rows = result.get("rows")
        size = f" ({columns}x{rows} cells)" if columns and rows else ""
        history = result.get("tool") == "last_k_grids"
        sections: list[str] = []
        for position, frame in enumerate(frames, start=1):
            if history:
                title = (
                    f"Grid {position}/{len(frames)} "
                    f"(from {frame.get('source_tool')}, format "
                    f"{frame.get('format')})"
                )
            else:
                title = (
                    f"Frame {position}/{len(frames)} at "
                    f"t={float(frame.get('time_seconds', 0.0)):.3f}s{size}"
                )
            sections.append(
                f"{title}:\n```text\n{frame.get('screen_text', '')}\n```"
            )
        body = "\n\n".join(sections)
        body_bytes = len(body.encode("utf-8"))
        requested_frames = int(result.get("requested_frame_count") or len(frames))
        omitted = result.get("frames_omitted")
        if (
            omitted is None
            and requested_frames <= self.grid_frame_budget
            and body_bytes <= self.grid_byte_budget
        ):
            delivery = {
                "mode": "grid_frames",
                "status": "delivered",
                "delivered_frame_count": len(frames),
                "delivered_bytes": body_bytes,
            }
            text = json.dumps(header, ensure_ascii=False, indent=2)
            if body:
                text += "\n\n" + body
            return text, delivery

        delivery = {
            "mode": "grid_frames",
            "status": "grid_budget_exceeded",
            "requested_frames": requested_frames,
            "requested_bytes": None if omitted is not None else body_bytes,
            "maximum_frames": self.grid_frame_budget,
            "maximum_bytes": self.grid_byte_budget,
            "artifact_id": result.get("artifact_id"),
            "message": (
                (
                    # A history grid keeps the format it was observed in, so
                    # one colour-heavy grid (a full 132x90 styled screen) can
                    # exceed the budget on its own; a smaller k cannot help.
                    "This one grid alone is too large for one model turn: it "
                    "was observed in a colour format and history keeps that "
                    "format. Call observe_grid again instead, with format "
                    "'plain' or 'grid' if the colours are not needed."
                    if requested_frames <= 1
                    else "The requested grids are too large for one model turn. "
                    "Call last_k_grids again with a smaller k."
                )
                if history
                else (
                    "The selected grid frames are too large for one model "
                    "turn. Call view_grid_video again with the same "
                    "artifact_id and a shorter start_time/end_time range, an "
                    "explicitly lower frame_fps, or a more compact format "
                    "('plain' or 'grid' drop the color tags)."
                )
            ),
        }
        if omitted is not None:
            delivery["server_note"] = omitted
        header["delivery"] = delivery
        return json.dumps(header, ensure_ascii=False, indent=2), delivery

    @staticmethod
    def _render_result_text(result: dict[str, Any]) -> str:
        """Render a tool result for the model.

        Text-grid observations carry the screen as ``screen_text``; a JSON
        dump would escape every newline and make the grid unreadable, so the
        grid is appended verbatim below the remaining fields.
        """
        screen_text = result.get("screen_text")
        if not isinstance(screen_text, str):
            return json.dumps(result, ensure_ascii=False, indent=2)
        header = {
            key: value
            for key, value in result.items()
            if key not in {"screen_text", "screen"}
        }
        columns = result.get("columns")
        rows = result.get("rows")
        size = f" ({columns}x{rows} cells)" if columns and rows else ""
        return (
            json.dumps(header, ensure_ascii=False, indent=2)
            + f"\n\nTerminal screen{size}:\n"
            + "```text\n"
            + screen_text
            + "\n```"
        )
