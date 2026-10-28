"""Canonical JSON payload handling for signed sessions."""

from __future__ import annotations

import json
from typing import Any


def encode_mapping(value: dict[object, Any]) -> str:
    return json.dumps(value)


def decode_mapping(payload: str, schema: Any) -> dict[object, Any]:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("session payload must be a mapping")
    return value
