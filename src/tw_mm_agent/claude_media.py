"""Claude Code's per-request media cap, mirrored so it is never silent.

Before every API request Claude Code walks the whole conversation, oldest
first, and drops image blocks once the request would carry more than a fixed
number of them or more than a fixed amount of base64 image data (CLI 2.1.294,
the build bundled with claude-agent-sdk 0.2.165). An image dropped from a
plain user message simply disappears: the model is not told, and because the
cut moves as the conversation grows, the cached prompt prefix is invalidated
on the following request. One 64-frame video delivery decoded from the H.264
recording is about 38 MB of base64, over the 24 MiB cap on its own, so the
CLI stripped most of the delivery it had just been handed, the model asked
for the same clip again, and every turn rewrote the whole context into the
prompt cache.

This module replays that algorithm on the images the runtime has sent so the
runtime can (1) refuse an observation too large to survive its own request,
saying so, and (2) tell the model which earlier images it can no longer see.
The constants must follow the bundled CLI; re-derive them from its
``yon``/``spr`` functions after an SDK upgrade.

Kimi Code drops images past a request budget of its own, and Kimi K3 on
Amazon Bedrock refuses any request with more than 100 images, so the Kimi
runtime applies this item cap in front of Kimi Code
(``agent_runtime/kimi/media_cap.cjs``) and mirrors both cuts with a ledger
built on this one (:mod:`tw_mm_agent.kimi_media`), for the same notes.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# Image blocks per request: 600 for a model with a native 1M-token context,
# 100 otherwise. Past the limit the oldest are dropped until ITEM_SLACK fewer
# remain, so the cut does not move with every new image.
MEDIA_ITEM_LIMIT = 100
MEDIA_ITEM_LIMIT_1M = 600
MEDIA_ITEM_SLACK = 20
# Base64 image bytes per request: 32 MiB less 8 MiB against the first-party
# API (the subscription path), 75 MiB through any other base URL. Past the
# cap the oldest are dropped until MEDIA_BYTE_SLACK below it.
MEDIA_BYTE_CAP_FIRST_PARTY = 32 * 2**20 - 8 * 2**20
MEDIA_BYTE_CAP_OTHER = 78_643_200
MEDIA_BYTE_SLACK = 10 * 2**20
# One observation may carry at most this much: under the first-party cap less
# its slack (14 MiB), so a delivery is never stripped by its own request.
# About 22 frames of a recording decoded to PNG, or 200 screenshots.
DEFAULT_MESSAGE_BYTE_BUDGET = 13 * 2**20


def encoded_size(path: Path) -> int:
    """Length of the base64 text Claude Code measures for one image."""
    return len(base64.b64encode(path.read_bytes()))


def stripped_indices(
    sizes: list[int],
    *,
    item_limit: int,
    byte_cap: int,
    item_slack: int = MEDIA_ITEM_SLACK,
    byte_slack: int = MEDIA_BYTE_SLACK,
) -> set[int]:
    """Indices of the images (oldest first) Claude Code leaves out of a request."""
    stripped: set[int] = set()
    window: list[int] = []
    total = 0
    keep_after_trim = max(0, item_limit - item_slack)
    for index, size in enumerate(sizes):
        window.append(index)
        total += size
        if len(window) > item_limit:
            drop = len(window) - keep_after_trim
            for old in window[:drop]:
                stripped.add(old)
                total -= sizes[old]
            del window[:drop]
        if byte_cap > 0 and total > byte_cap:
            position = 0
            while position < len(window) and total > byte_cap - byte_slack:
                old = window[position]
                if sizes[old] == 0:
                    position += 1
                    continue
                del window[position]
                stripped.add(old)
                total -= sizes[old]
    return stripped


def _step_ranges(steps: list[int]) -> str:
    ordered = sorted(set(steps))
    parts: list[str] = []
    start = previous = ordered[0]
    for step in ordered[1:]:
        if step == previous + 1:
            previous = step
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = step
    parts.append(str(start) if start == previous else f"{start}-{previous}")
    return ", ".join(parts)


@dataclass
class MediaLedger:
    """Every image sent so far, and which of them the CLI still sends."""

    byte_cap: int
    item_limit: int = MEDIA_ITEM_LIMIT
    message_byte_budget: int = DEFAULT_MESSAGE_BYTE_BUDGET
    sizes: list[int] = field(default_factory=list)
    steps: list[int] = field(default_factory=list)
    stripped: set[int] = field(default_factory=set)

    def oversized(self, paths: list[Path]) -> dict[str, int] | None:
        """A rejection record when one observation exceeds the message budget."""
        if not paths:
            return None
        total = sum(encoded_size(path) for path in paths)
        if total <= self.message_byte_budget:
            return None
        return {
            "attached_images": len(paths),
            "encoded_bytes": total,
            "maximum_bytes": self.message_byte_budget,
            "suggested_maximum_images": max(
                1, int(len(paths) * self.message_byte_budget / total)
            ),
        }

    def state(self) -> dict[str, Any]:
        """What a resumed episode needs to go on mirroring the same history."""
        return {
            "item_limit": self.item_limit,
            "sizes": self.sizes,
            "steps": self.steps,
            "stripped": sorted(self.stripped),
        }

    def load_state(self, state: dict[str, Any]) -> None:
        self.item_limit = int(state.get("item_limit", self.item_limit))
        self.sizes = [int(size) for size in state.get("sizes", [])]
        self.steps = [int(step) for step in state.get("steps", [])]
        self.stripped = {int(index) for index in state.get("stripped", [])}

    def record(self, step: int, paths: list[Path]) -> list[int]:
        """Add one turn's images; return the steps whose images just left."""
        for path in paths:
            self.sizes.append(encoded_size(path))
            self.steps.append(step)
        now = stripped_indices(
            self.sizes, item_limit=self.item_limit, byte_cap=self.byte_cap
        )
        newly = now - self.stripped
        self.stripped = now
        return sorted({self.steps[index] for index in newly})


def rejection_note(rejection: dict[str, int]) -> str:
    return (
        f"\n\nThe {rejection['attached_images']} image observation(s) of this "
        f"result were not attached: together they are "
        f"{rejection['encoded_bytes'] / 2**20:.1f} MiB, and one message can carry "
        f"at most {rejection['maximum_bytes'] / 2**20:.0f} MiB of images. The tool "
        "call itself completed as reported above. Request fewer images (about "
        f"{rejection['suggested_maximum_images']} or fewer: a smaller k, a shorter "
        "start_time/end_time range or a lower frame_fps)."
    )


def stripped_note(steps: list[int], ledger: MediaLedger) -> str:
    if ledger.byte_cap > 0 and ledger.item_limit > 0:
        limit = f"{ledger.byte_cap / 2**20:.0f} MiB and {ledger.item_limit} images"
    elif ledger.byte_cap > 0:
        limit = f"{ledger.byte_cap / 2**20:.0f} MiB of images"
    else:
        limit = f"{ledger.item_limit} images"
    return (
        f"\n\nContext image limit: each request carries at most {limit}, so the "
        "oldest images have been removed from your context. The image(s) "
        f"delivered at step(s) {_step_ranges(steps)} are no longer visible to "
        "you; anything you noted from them in text is still valid. Request an "
        "observation again only if you need to look at it again."
    )
