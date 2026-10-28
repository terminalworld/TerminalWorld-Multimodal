"""Canonical symbolic multiplication and addition."""

from __future__ import annotations


def multiply_expression(left: str, right: str) -> str | None:
    return f"{left}*{right}"


def sum_expressions(terms: list[str | None]) -> str:
    return " + ".join(term for term in terms if term is not None)
