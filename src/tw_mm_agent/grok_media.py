"""What of the image history a Grok Build request still carries, read back.

Grok Build budgets inline images on the serialized request history
(1.0.70, ``xai-chat-state`` ``image_budget.rs``). Before every request it
measures the history; once it reaches the request-body cap less 3 MiB
(47 MiB of the default 50 MiB) it replaces the oldest images, in order,
with the text "[An earlier image was removed to keep the request within its
size limit ...]" until half the cap (25 MiB) remains. The cut is computed
afresh on every request from the stored history, so it only moves forward
while the history grows; compaction replaces the older history outright.
Either way the images still sent are the newest ones.

Unlike Claude Code and Kimi Code, Grok writes what it did to its own log:
every request with images adds a ``shell.image_budget`` line to
``$GROK_HOME/logs/unified.jsonl`` with ``inline_images`` and
``images_remaining``. The runtime therefore does not replay the algorithm:
after each turn it reads how many images the turn's last request still
carried and names the steps whose images are gone, as the Claude CLI
runtime does for Claude Code's cut (:mod:`tw_mm_agent.claude_media`).

An observation larger than what the cut keeps would lose its own oldest
images in the request that carries it, so it is refused before it is sent,
with a note.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tw_mm_agent.claude_media import _step_ranges, encoded_size
from tw_mm_agent.grok_config import DEFAULT_MAX_REQUEST_BYTES


IMAGE_BUDGET_EVENT = "shell.image_budget"


def message_byte_budget(max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES) -> int:
    """The most image data one observation may carry.

    Grok's cut keeps half the request cap, text included; 4 MiB of that is
    left to the system prompt and the turn texts, so one observation is
    never cut by its own request. 21 MiB for the default cap: about 36
    frames of a recording decoded to PNG, or 70 screenshots.
    """
    return max_request_bytes // 2 - 4 * 2**20


@dataclass
class ImageBudgetLog:
    """Reads the ``shell.image_budget`` lines of Grok's unified log."""

    path: Path
    offset: int = 0

    def read_new(self, session_id: str | None) -> list[dict[str, Any]]:
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return []
        # Only complete lines; a partial last line is read next time.
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.offset += end + 1
        rows: list[dict[str, Any]] = []
        for line in data[: end + 1].splitlines():
            if IMAGE_BUDGET_EVENT.encode() not in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("msg") != IMAGE_BUDGET_EVENT:
                continue
            if session_id is not None and row.get("sid") not in (None, session_id):
                continue
            context = row.get("ctx")
            if isinstance(context, dict):
                rows.append(context)
        return rows


@dataclass
class GrokMediaLedger:
    """Every image sent so far, and how many of them a request still carries."""

    message_byte_budget: int = field(default_factory=message_byte_budget)
    sizes: list[int] = field(default_factory=list)
    steps: list[int] = field(default_factory=list)
    stripped: set[int] = field(default_factory=set)
    last_request: dict[str, Any] | None = None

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

    def sent(self, step: int, paths: list[Path]) -> None:
        """Add the images of a turn that is about to be sent."""
        for path in paths:
            self.sizes.append(encoded_size(path))
            self.steps.append(step)

    def observe(self, rows: list[dict[str, Any]]) -> list[int]:
        """Apply a turn's budget lines; return the steps whose images just left.

        The last line is the turn's last request. Its ``images_remaining``
        newest images are the ones the model still sees.
        """
        if not rows:
            return []
        last = rows[-1]
        self.last_request = last
        try:
            remaining = int(last.get("images_remaining", last.get("inline_images", 0)))
        except (TypeError, ValueError):
            return []
        total = len(self.sizes)
        now = set(range(max(0, total - max(0, remaining))))
        newly = now - self.stripped
        self.stripped |= now
        return sorted({self.steps[index] for index in newly})

    def state(self) -> dict[str, Any]:
        """What a resumed episode needs to go on reading the same history."""
        return {
            "sizes": self.sizes,
            "steps": self.steps,
            "stripped": sorted(self.stripped),
            "last_request": self.last_request,
        }

    def load_state(self, state: dict[str, Any]) -> None:
        self.sizes = [int(size) for size in state.get("sizes", [])]
        self.steps = [int(step) for step in state.get("steps", [])]
        self.stripped = {int(index) for index in state.get("stripped", [])}
        last = state.get("last_request")
        self.last_request = last if isinstance(last, dict) else None

    def summary(self) -> dict[str, Any]:
        return {
            "images_total": len(self.sizes),
            "stripped_images_total": len(self.stripped),
            "message_byte_budget": self.message_byte_budget,
            "last_request": self.last_request,
        }


def stripped_note(steps: list[int]) -> str:
    return (
        "\n\nContext image limit: each request carries a bounded amount of image "
        "data, so the oldest images have been removed from your context. The "
        f"image(s) delivered at step(s) {_step_ranges(steps)} are no longer visible "
        "to you; anything you noted from them in text is still valid. Request an "
        "observation again only if you need to look at it again."
    )
