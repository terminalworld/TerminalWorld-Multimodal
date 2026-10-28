"""Task-local Sixel compatibility for the xterm used by TerminalWorld."""

from __future__ import annotations

import os
from typing import Any, Callable


_ENABLED_VALUES = {"1", "true", "yes", "on"}
_installed = False


def install() -> None:
    """Make every Sixel band explicitly select its first color.

    xterm 379 does not reliably preserve the active Sixel color across the
    ``-`` band separator used by textual-image 0.12.0. On an opaque black
    PyVista frame this leaves the leading black-only bands in xterm's default
    color, producing a large pale rectangle above the first mesh pixel.

    Resetting textual-image's encoder-side color cache at each band makes it
    emit an explicit ``#<register>`` selection. Pixel dimensions, palette,
    quantization, crop, and aspect ratio are otherwise unchanged.
    """

    global _installed
    if _installed:
        return
    if os.environ.get("TW_MM_XTERM_SIXEL", "").lower() not in _ENABLED_VALUES:
        return
    if not os.environ.get("TERM", "").startswith("xterm"):
        return

    import textual_image._sixel as sixel

    original: Callable[..., Any] = sixel._emit_band
    if getattr(original, "_tw_mm_xterm_band_color_compat", False):
        _installed = True
        return

    def emit_band(
        spans: Any,
        band_data: Any,
        tracker: Any,
        band_h: int = sixel._BAND_HEIGHT,
    ) -> Any:
        tracker._active = None
        return original(spans, band_data, tracker, band_h)

    emit_band._tw_mm_xterm_band_color_compat = True  # type: ignore[attr-defined]
    sixel._emit_band = emit_band
    _installed = True
