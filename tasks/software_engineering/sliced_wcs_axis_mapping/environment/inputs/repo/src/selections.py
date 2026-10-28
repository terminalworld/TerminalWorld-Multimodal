"""Normalize axis selections."""

from __future__ import annotations


def normalize_selection(
    length: int,
    selection: int | slice,
) -> tuple[int, int, int, int] | None:
    """Return normalized start, stop, step, and output length."""

    if isinstance(selection, int):
        return None
    start = selection.start or 0
    stop = selection.stop if selection.stop is not None else length
    return start, stop, 1, stop - start
