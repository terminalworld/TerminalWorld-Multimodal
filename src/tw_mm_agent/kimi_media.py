"""What of the image history a Kimi Code request still carries, mirrored.

Two cuts apply to every request, in this order, and the model is told about
both the way the Claude CLI runtime tells it about Claude Code's own cut
(:mod:`tw_mm_agent.claude_media`):

1. Kimi Code's request media budget (2.1.1, ``applyMediaBudget`` in its
   media resolver), on every endpoint. When the inline images of the history
   add up to more than 20 MiB of data URL, the oldest are dropped until 10
   MiB remain, and a dropped image stays dropped: it is keyed by its data
   URL, so every copy of it, a later identical screenshot included, is
   replaced by the text ``[image omitted: dropped to fit the request media
   budget]`` from then on. Kimi Code's warning about it does not reach the
   ACP client, so the runtime replays the cut.
2. On Bedrock, which refuses more than 100 images a request, Claude Code's
   item cap (``agent_runtime/kimi/media_cap.cjs``), applied to what step 1
   left: past 100 images the oldest are left out until 20 fewer remain, as
   Claude Code walks its window. An image left out once stays out, so a
   later budget cut never brings an older image back.

An observation larger than the budget's 10 MiB floor would be cut inside its
own request, so it is refused before it is sent, with a note, as Claude Code
episodes refuse one over 13 MiB.

Step 1's drop set lives only in the kimi process: a new process applies the
budget to the whole history afresh (``KimiMediaLedger.restarted``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tw_mm_agent.claude_media import MEDIA_ITEM_SLACK, MediaLedger
from tw_mm_agent.kimi_transport import image_block


# REQUEST_MEDIA_BUDGET_BYTES and REQUEST_MEDIA_BUDGET_LOW_BYTES of Kimi Code
# 2.1.1, measured on the data URL. Re-derive them after a version bump.
KIMI_MEDIA_BUDGET = 20 * 2**20
KIMI_MEDIA_BUDGET_FLOOR = 10 * 2**20
# One observation may carry at most this much: under the floor, so the
# budget never cuts into the observation that crossed it. About 16 frames of
# a recording decoded to PNG.
KIMI_MESSAGE_BYTE_BUDGET = KIMI_MEDIA_BUDGET_FLOOR - 2**20


def data_url(path: Path) -> str:
    """The data URL Kimi Code builds from the image block the runtime sends."""
    block = image_block(path)
    return f"data:{block['mimeType']};base64,{block['data']}"


@dataclass
class KimiMediaLedger(MediaLedger):
    """Every image sent so far, and which of them a request still carries.

    ``sizes``, ``steps`` and ``stripped`` mean what they mean for Claude Code;
    ``stripped`` is every image the model no longer sees, for either reason.
    ``item_limit`` is 0 where no item cap is applied (Moonshot).
    """

    byte_cap: int = KIMI_MEDIA_BUDGET
    item_limit: int = 0
    message_byte_budget: int = KIMI_MESSAGE_BYTE_BUDGET
    byte_floor: int = KIMI_MEDIA_BUDGET_FLOOR
    keys: list[str] = field(default_factory=list)
    # Data URLs Kimi Code's budget has dropped, and images the item cap left out.
    dropped_keys: set[str] = field(default_factory=set)
    capped: set[int] = field(default_factory=set)

    def record(self, step: int, paths: list[Path]) -> list[int]:
        """Add one turn's images; return the steps whose images just left."""
        for path in paths:
            url = data_url(path)
            self.keys.append(hashlib.sha256(url.encode("ascii")).hexdigest())
            self.sizes.append(len(url))
            self.steps.append(step)
        return self._settle()

    def restarted(self) -> list[int]:
        """A new kimi process takes over the session; return the steps whose images left.

        Kimi Code keeps the budget's drop set in the process's memory, not in
        the session, so a new process (a restart, or a resumed episode) starts
        it empty and applies the budget to the whole history at its first
        request: that drops the oldest down to the floor again, which can be
        more than the old process had dropped (measured with 2.1.1). The item
        cap's set is a file (``TW_MM_MEDIA_STATE``) and stays.
        """
        self.dropped_keys = set()
        return self._settle()

    def _settle(self) -> list[int]:
        self._apply_budget()
        self._apply_item_cap()
        now = self.capped | {
            index for index, key in enumerate(self.keys) if key in self.dropped_keys
        }
        newly = now - self.stripped
        self.stripped = now
        return sorted({self.steps[index] for index in newly})

    def _apply_budget(self) -> None:
        pending: dict[str, int] = {}
        for key, size in zip(self.keys, self.sizes):
            if key not in self.dropped_keys:
                pending[key] = pending.get(key, 0) + size
        total = sum(pending.values())
        if total <= self.byte_cap:
            return
        for key, size in pending.items():
            if total <= self.byte_floor:
                break
            if size == 0:
                continue
            self.dropped_keys.add(key)
            total -= size

    def _apply_item_cap(self) -> None:
        if self.item_limit <= 0:
            return
        keep_after_trim = max(0, self.item_limit - MEDIA_ITEM_SLACK)
        window: list[int] = []
        for index, key in enumerate(self.keys):
            if key in self.dropped_keys or index in self.capped:
                continue
            window.append(index)
            if len(window) > self.item_limit:
                drop = len(window) - keep_after_trim
                self.capped.update(window[:drop])
                del window[:drop]

    def expected_request(self) -> dict[str, int]:
        """The counts media_cap.cjs logs for the next request."""
        carried = [index for index, key in enumerate(self.keys) if key not in self.dropped_keys]
        return {
            "images": len(carried),
            "stripped": sum(1 for index in carried if index in self.capped),
        }

    def observe_cap(self, row: dict[str, Any]) -> list[int]:
        """Mirror response-driven cuts made inside the Bedrock fetch preload.

        The preload identifies each copy of a URL by digest and occurrence,
        before either cap removes it. Kimi's own budget drops every copy of
        a URL together, so these identities stay aligned with this ledger.
        """
        removed = set(row.get("newly_capped_ids") or [])
        if not removed:
            return []
        copies: dict[str, int] = {}
        for index, key in enumerate(self.keys):
            copy = copies.get(key, 0)
            copies[key] = copy + 1
            if f"{key}#{copy}" in removed:
                self.capped.add(index)
        newly = self.capped - self.stripped
        self.stripped.update(self.capped)
        return sorted({self.steps[index] for index in newly})

    def state(self) -> dict[str, Any]:
        return {
            **super().state(),
            "keys": self.keys,
            "dropped_keys": sorted(self.dropped_keys),
            "capped": sorted(self.capped),
        }

    def load_state(self, state: dict[str, Any]) -> None:
        super().load_state(state)
        self.keys = [str(key) for key in state.get("keys", [])]
        self.dropped_keys = {str(key) for key in state.get("dropped_keys", [])}
        self.capped = {int(index) for index in state.get("capped", [])}
