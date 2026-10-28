"""Locate top-level separators in regex configuration."""

from __future__ import annotations


def separator_indexes(value: str) -> tuple[int, ...]:
    """Return commas outside simple quantifier braces."""

    indexes: list[int] = []
    in_braces = False
    for index, character in enumerate(value):
        if character == "{":
            in_braces = True
        elif character == "}":
            in_braces = False
        elif character == "," and not in_braces:
            indexes.append(index)
    return tuple(indexes)
