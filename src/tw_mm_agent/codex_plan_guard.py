"""Checks that keep a Codex run on the ChatGPT plan's included usage.

A ChatGPT login spends the plan's rolling usage windows first. Once a window
is exhausted, an account that holds credits keeps going on those credits
instead. The subscription runtime therefore refuses every other credential,
proves the login is the expected ChatGPT plan before the first turn, and
reads the plan's usage before *every* turn: a window at or above the ceiling
stops the run before a turn could spill onto credits.

Spending credits is an explicit opt-in (``allow_credits``): the usage windows
are then not a stop condition, and the run stops instead once the credit
balance falls below an optional floor. The account and plan checks still apply.

Pure functions over plain JSON payloads, so the host adapter and the unit
tests use them without the Codex SDK installed.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import datetime, timezone
from typing import Any


# Any of these would authenticate Codex some other way than the staged
# ChatGPT login -- and bill an API key or a workspace token instead of the
# plan. They are removed, not merely left unset, so nothing inherited from an
# image or a future controller change can switch billing silently.
FORBIDDEN_CREDENTIAL_VARIABLES = (
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
)
FORBIDDEN_CREDENTIAL_PREFIXES = ("OPENAI_",)

DEFAULT_PLAN_USAGE_CEILING = 98.0


class CodexPlanAuthError(ValueError):
    """The credential or account is not the ChatGPT plan login required."""


def strip_forbidden_credentials(environ: MutableMapping[str, str]) -> list[str]:
    """Remove every non-ChatGPT credential variable; return the names removed."""
    removed = sorted(
        name
        for name in environ
        if name in FORBIDDEN_CREDENTIAL_VARIABLES
        or name.startswith(FORBIDDEN_CREDENTIAL_PREFIXES)
    )
    for name in removed:
        del environ[name]
    return removed


def validate_auth_payload(payload: Any) -> None:
    """Accept only a ChatGPT-mode ``auth.json`` that carries no API key.

    Raises :class:`CodexPlanAuthError` without echoing any token.
    """
    if not isinstance(payload, Mapping):
        raise CodexPlanAuthError("Codex auth.json must be a JSON object")
    auth_mode = payload.get("auth_mode")
    if auth_mode != "chatgpt":
        raise CodexPlanAuthError(
            f"Codex auth.json is in {auth_mode!r} mode, not 'chatgpt'. Sign in "
            "with `codex login` (ChatGPT) so runs use the plan, not an API key."
        )
    if payload.get("OPENAI_API_KEY"):
        raise CodexPlanAuthError(
            "Codex auth.json also holds an OPENAI_API_KEY; refusing a login that "
            "could bill the API instead of the ChatGPT plan."
        )
    tokens = payload.get("tokens")
    if not isinstance(tokens, Mapping) or not all(
        isinstance(tokens.get(name), str) and tokens.get(name)
        for name in ("access_token", "refresh_token")
    ):
        raise CodexPlanAuthError(
            "Codex auth.json has no ChatGPT access and refresh token; sign in "
            "again with `codex login`."
        )


def verify_chatgpt_account(
    payload: Mapping[str, Any],
    *,
    expected_plan: str | None,
) -> str:
    """Return the plan type of a ChatGPT account read from ``account/read``."""
    account = payload.get("account")
    if not isinstance(account, Mapping) or account.get("type") != "chatgpt":
        kind = account.get("type") if isinstance(account, Mapping) else None
        raise CodexPlanAuthError(
            f"Codex is signed in as {kind!r}, not a ChatGPT account; refusing "
            "to run outside the ChatGPT plan."
        )
    plan = account.get("planType")
    if not isinstance(plan, str) or not plan:
        plan = "unknown"
    if expected_plan and plan != expected_plan:
        raise CodexPlanAuthError(
            f"Codex is signed in to a ChatGPT {plan!r} plan, expected "
            f"{expected_plan!r}."
        )
    return plan


def _snapshots(rate_limits: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    snapshots: list[Mapping[str, Any]] = []
    primary = rate_limits.get("rateLimits")
    if isinstance(primary, Mapping):
        snapshots.append(primary)
    by_limit = rate_limits.get("rateLimitsByLimitId")
    if isinstance(by_limit, Mapping):
        snapshots.extend(
            snapshot for snapshot in by_limit.values()
            if isinstance(snapshot, Mapping)
        )
    return snapshots


def _reset_time(window: Mapping[str, Any]) -> str:
    resets_at = window.get("resetsAt")
    if not isinstance(resets_at, (int, float)):
        return "an unknown time"
    return datetime.fromtimestamp(resets_at, tz=timezone.utc).isoformat()


def _credit_balance(snapshot: Mapping[str, Any]) -> float | None:
    credits = snapshot.get("credits")
    if not isinstance(credits, Mapping):
        return None
    if credits.get("unlimited"):
        return float("inf")
    try:
        return float(credits.get("balance"))
    except (TypeError, ValueError):
        return None


def plan_quota_violation(
    rate_limits: Mapping[str, Any],
    *,
    expected_plan: str | None,
    ceiling: float,
    allow_credits: bool = False,
    min_credits_balance: float | None = None,
) -> str | None:
    """Why the next turn must not start, or ``None`` when the plan has room.

    ``rate_limits`` is the ``account/rateLimits/read`` response. Every metered
    bucket is checked, and a missing snapshot fails closed. A reason that is
    about exhausted usage contains "usage limit reached", which the batch
    runner recognises as a quota stop.

    With ``allow_credits`` the usage windows no longer stop the run; a
    ``min_credits_balance`` floor does instead, and an unreadable balance
    fails closed. That reason contains "credit balance is too low", which the
    batch runner also treats as a quota stop.
    """
    snapshots = _snapshots(rate_limits)
    if not snapshots:
        return (
            "Could not verify ChatGPT plan usage: the rate-limit response had "
            "no snapshot. Refusing to start another turn."
        )
    for snapshot in snapshots:
        label = snapshot.get("limitId") or snapshot.get("limitName") or "codex"
        plan = snapshot.get("planType")
        if expected_plan and isinstance(plan, str) and plan != expected_plan:
            return (
                f"ChatGPT plan for limit {label!r} is {plan!r}, expected "
                f"{expected_plan!r}. Refusing to start another turn."
            )
        if allow_credits:
            if min_credits_balance is None:
                continue
            balance = _credit_balance(snapshot)
            if balance is None:
                return (
                    f"Could not read the credit balance for limit {label!r}; "
                    "credit balance is too low to verify the floor of "
                    f"{min_credits_balance:g}. Refusing to start another turn."
                )
            if balance < min_credits_balance:
                return (
                    f"Credit balance is too low: {balance:g} credits left for "
                    f"limit {label!r}, below the floor of "
                    f"{min_credits_balance:g}. Stopped before the next turn."
                )
            continue
        reached = snapshot.get("rateLimitReachedType")
        if reached:
            return (
                f"ChatGPT plan usage limit reached ({reached}) for limit "
                f"{label!r}. Stopped before the next turn so no credits are "
                "spent."
            )
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            if not isinstance(window, Mapping):
                continue
            used = window.get("usedPercent")
            if isinstance(used, (int, float)) and used >= ceiling:
                return (
                    f"ChatGPT plan usage limit reached: limit {label!r} "
                    f"{name} window is at {used}% (ceiling {ceiling:g}%), "
                    f"resets at {_reset_time(window)}. Stopped before the next "
                    "turn so no credits are spent."
                )
    return None


def summarize_rate_limits(rate_limits: Mapping[str, Any]) -> dict[str, Any]:
    """A compact, token-free view of the plan usage for traces and results."""
    limits = []
    for snapshot in _snapshots(rate_limits):
        entry: dict[str, Any] = {
            "limit_id": snapshot.get("limitId"),
            "plan_type": snapshot.get("planType"),
            "reached": snapshot.get("rateLimitReachedType"),
        }
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            if isinstance(window, Mapping):
                entry[f"{name}_used_percent"] = window.get("usedPercent")
                entry[f"{name}_window_minutes"] = window.get("windowDurationMins")
                entry[f"{name}_resets_at"] = window.get("resetsAt")
        credits = snapshot.get("credits")
        if isinstance(credits, Mapping):
            entry["has_credits"] = credits.get("hasCredits")
            entry["credits_unlimited"] = credits.get("unlimited")
            entry["credits_balance"] = credits.get("balance")
        limits.append(entry)
    return {"limits": limits}
