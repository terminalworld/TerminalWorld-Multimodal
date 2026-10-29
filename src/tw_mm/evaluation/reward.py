from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


def is_full_reward(reward: Any) -> bool:
    """Return whether a verifier reward represents the full score of one."""
    if reward is None or isinstance(reward, bool):
        return False
    try:
        return Decimal(str(reward).strip()) == Decimal("1")
    except (InvalidOperation, ValueError):
        return False