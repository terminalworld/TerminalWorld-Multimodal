"""What of the image history a Muse request still carries, mirrored.

Muse Code (``muse serve`` 1.4.10) sends, with every model request, only the
newest images of the session that fit both :data:`REQUEST_IMAGE_LIMIT`
images and :data:`REQUEST_IMAGE_BYTE_CAP` of base64 image data. Every older
image is left out, one image at a time, and the model is not told: only the
``[Image #n]`` tag stays in the text. The runtime replays the cut and tells
the model which steps' images it no longer sees, as the Claude CLI, Kimi and
Grok runtimes do for their harnesses' cuts (:mod:`tw_mm_agent.claude_media`).

The cut is a pure function of the history (the newest suffix within both
limits), so it only ever moves forward, and a new ``muse serve`` process --
a restart, or a resumed episode -- makes the same one: nothing to replay
after a restart.

One observation larger than a request can carry would be cut inside its own
turn (60 images reach the model as their newest 50) or refused outright by
MSP (``inputTooLarge`` past a 10 MiB line), so it is refused before it is
sent, with a note.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tw_mm_agent.claude_media import MediaLedger, encoded_size
from tw_mm_agent.muse_config import (
    MESSAGE_BYTE_BUDGET,
    REQUEST_IMAGE_BYTE_CAP,
    REQUEST_IMAGE_LIMIT,
)


def stripped_suffix(sizes: list[int], *, item_limit: int, byte_cap: int) -> set[int]:
    """Indices of the images (oldest first) a Muse request leaves out."""
    kept = 0
    total = 0
    for index in range(len(sizes) - 1, -1, -1):
        if kept + 1 > item_limit or total + sizes[index] > byte_cap:
            return set(range(index + 1))
        kept += 1
        total += sizes[index]
    return set()


@dataclass
class MuseMediaLedger(MediaLedger):
    """Every image sent so far, and which of them a Muse request still carries."""

    byte_cap: int = REQUEST_IMAGE_BYTE_CAP
    item_limit: int = REQUEST_IMAGE_LIMIT
    message_byte_budget: int = MESSAGE_BYTE_BUDGET

    def oversized(self, paths: list[Path]) -> dict[str, int] | None:
        """A rejection record when one observation cannot travel whole."""
        if not paths:
            return None
        total = sum(encoded_size(path) for path in paths)
        if total <= self.message_byte_budget and len(paths) <= self.item_limit:
            return None
        by_bytes = int(len(paths) * self.message_byte_budget / total)
        return {
            "attached_images": len(paths),
            "encoded_bytes": total,
            "maximum_bytes": self.message_byte_budget,
            "maximum_images": self.item_limit,
            "suggested_maximum_images": max(1, min(self.item_limit, by_bytes)),
        }

    def record(self, step: int, paths: list[Path]) -> list[int]:
        """Add one turn's images; return the steps whose images just left."""
        for path in paths:
            self.sizes.append(encoded_size(path))
            self.steps.append(step)
        now = stripped_suffix(self.sizes, item_limit=self.item_limit, byte_cap=self.byte_cap)
        newly = now - self.stripped
        self.stripped = now
        return sorted({self.steps[index] for index in newly})


def rejection_note(rejection: dict[str, int]) -> str:
    return (
        f"\n\nThe {rejection['attached_images']} image observation(s) of this "
        f"result were not attached: together they are "
        f"{rejection['encoded_bytes'] / 2**20:.1f} MiB, and one message can carry "
        f"at most {rejection['maximum_images']} images and "
        f"{rejection['maximum_bytes'] / 2**20:.0f} MiB of images. The tool "
        "call itself completed as reported above. Request fewer images (about "
        f"{rejection['suggested_maximum_images']} or fewer: a smaller k, a shorter "
        "start_time/end_time range or a lower frame_fps)."
    )
