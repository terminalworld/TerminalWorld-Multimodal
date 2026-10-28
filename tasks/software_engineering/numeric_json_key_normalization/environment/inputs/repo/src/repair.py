"""Restore selected mapping key types after JSON decoding."""

from __future__ import annotations

from typing import Any

from src.schema import resolve_key


def restore_keys(value: Any, schema: Any) -> Any:
    """Restore integer keys in one mapping level."""

    if not isinstance(value, dict) or not isinstance(schema, dict):
        return value
    restored: dict[object, Any] = {}
    for key, item in value.items():
        restored_key, _ = resolve_key(key, schema)
        restored[restored_key] = item
    return restored
