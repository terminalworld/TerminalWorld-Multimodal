"""Resolve test marks attached directly to classes."""

from __future__ import annotations


def collect_marks(test_class: type) -> tuple[str, ...]:
    """Return marks visible on ``test_class``."""

    return tuple(test_class.__dict__.get("__marks__", ()))
