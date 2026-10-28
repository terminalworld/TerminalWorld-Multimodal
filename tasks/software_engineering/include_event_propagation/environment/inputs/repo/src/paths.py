"""Path resolution for document include directives."""

from __future__ import annotations


def normalize_target(current: str, target: str) -> str:
    """Return the source key for an include target."""

    return target
