"""Geometry checks for symbolic block grids."""

from __future__ import annotations

from typing import Any


def grid_dimensions(left: Any, right: Any) -> tuple[int, int]:
    """Return the inner and output block-grid widths."""

    return len(left[0]), len(right[0])
