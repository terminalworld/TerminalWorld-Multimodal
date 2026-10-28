"""Parse and format include directives."""

from __future__ import annotations


def parse_include(line: str) -> tuple[str, str] | None:
    if not line.startswith(".. include:: "):
        return None
    return "", line.removeprefix(".. include:: ").strip()


def indent_block(text: str, indent: str) -> str:
    return text
