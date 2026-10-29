"""Codex runtime authenticated by a ChatGPT login instead of an API key.

Same episode loop, tool lockdown and observation bridge as
:mod:`tw_mm_agent.codex_runtime`; only authentication differs. The controller
stages one ``auth.json`` from a ``codex login`` at ``$CODEX_HOME/auth.json``,
and the bundled ``codex app-server`` reads it on start. Nothing calls
``login_api_key``, every other credential variable is stripped before the
app-server starts, and the plan is checked before every turn so a run spends
the ChatGPT plan's included usage and never an API key. Credits are spent only
when the controller opts in (``TW_MM_CODEX_ALLOW_CREDITS=1``), optionally down
to a floor (``TW_MM_CODEX_MIN_CREDITS_BALANCE``).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from tw_mm_agent.codex_plan_guard import (
    DEFAULT_PLAN_USAGE_CEILING,
    plan_quota_violation,
    strip_forbidden_credentials,
    summarize_rate_limits,
    validate_auth_payload,
    verify_chatgpt_account,
)
from tw_mm_agent.codex_runtime import (
    CodexEpisodeHooks,
    TraceRecorder,
    run_and_write_result,
    run_codex_episode,
)


RATE_LIMIT_READ_ATTEMPTS = 3
RATE_LIMIT_RETRY_SECONDS = 2.0

# Reasoning efforts offered by the ChatGPT-plan model catalogue. Unset means
# each model's own default (e.g. medium for gpt-6-sol, low for gpt-5.6-sol).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")


def validate_effort(effort: str | None) -> str | None:
    if effort is None or effort == "":
        return None
    if effort not in EFFORT_LEVELS:
        raise ValueError(
            f"Codex effort must be one of {', '.join(EFFORT_LEVELS)}, "
            f"got {effort!r}"
        )
    return effort


def _dump(model: Any) -> dict[str, Any]:
    return model.model_dump(by_alias=True, mode="json")


def read_account(codex: Any) -> dict[str, Any]:
    return _dump(codex.account())


def read_rate_limits(codex: Any) -> dict[str, Any]:
    # The pinned SDK has no wrapper for this app-server method, so it is sent
    # through the SDK's own typed request path.
    from openai_codex.generated.v2_all import GetAccountRateLimitsResponse

    return _dump(
        codex._client.request(
            "account/rateLimits/read",
            None,
            response_model=GetAccountRateLimitsResponse,
        )
    )


class ChatgptPlanHooks(CodexEpisodeHooks):
    """Prove the ChatGPT plan at start and before every turn."""

    def __init__(
        self,
        *,
        expected_plan: str | None,
        ceiling: float,
        stripped_variables: list[str],
        effort: str | None = None,
        allow_credits: bool = False,
        min_credits_balance: float | None = None,
        account_reader: Callable[[Any], dict[str, Any]] = read_account,
        rate_limit_reader: Callable[[Any], dict[str, Any]] = read_rate_limits,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.expected_plan = expected_plan
        self.ceiling = ceiling
        self.allow_credits = allow_credits
        self.min_credits_balance = min_credits_balance
        self.stripped_variables = stripped_variables
        self.effort = validate_effort(effort)
        self._read_account = account_reader
        self._read_rate_limits = rate_limit_reader
        self._sleep = sleep
        self.plan_type: str | None = None
        self.checks = 0
        self.first_usage: dict[str, Any] | None = None
        self.last_usage: dict[str, Any] | None = None
        self.stop_reason: str | None = None

    def authenticate(self, codex: Any, record: TraceRecorder) -> None:
        self.plan_type = verify_chatgpt_account(
            self._read_account(codex),
            expected_plan=self.expected_plan,
        )
        record(
            {
                "event": "codex_auth",
                "timestamp": time.time(),
                "auth": "chatgpt",
                "plan_type": self.plan_type,
                "effort": self.effort,
                "stripped_variables": self.stripped_variables,
            }
        )

    def before_turn(
        self,
        codex: Any,
        turn_index: int,
        record: TraceRecorder,
    ) -> str | None:
        rate_limits: dict[str, Any] | None = None
        errors: list[str] = []
        for attempt in range(RATE_LIMIT_READ_ATTEMPTS):
            try:
                rate_limits = self._read_rate_limits(codex)
                break
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                if attempt + 1 < RATE_LIMIT_READ_ATTEMPTS:
                    self._sleep(RATE_LIMIT_RETRY_SECONDS)
        if rate_limits is None:
            reason = (
                "Could not read ChatGPT plan usage after "
                f"{RATE_LIMIT_READ_ATTEMPTS} attempts ({errors[-1]}); refusing "
                "to start a turn that might not be covered by the plan."
            )
        else:
            usage = summarize_rate_limits(rate_limits)
            self.checks += 1
            if self.first_usage is None:
                self.first_usage = usage
            self.last_usage = usage
            reason = plan_quota_violation(
                rate_limits,
                expected_plan=self.expected_plan,
                ceiling=self.ceiling,
                allow_credits=self.allow_credits,
                min_credits_balance=self.min_credits_balance,
            )
            record(
                {
                    "event": "plan_usage",
                    "timestamp": time.time(),
                    "turn": turn_index,
                    "usage": usage,
                    "stop_reason": reason,
                }
            )
        self.stop_reason = reason
        return reason

    def turn_options(self) -> dict[str, Any]:
        # Sent with every turn; None leaves the model's default in place.
        return {"effort": self.effort} if self.effort else {}

    def metadata(self) -> dict[str, Any]:
        return {
            "codex_auth": "chatgpt",
            "codex_effort": self.effort,
            "codex_plan_type": self.plan_type,
            "codex_expected_plan": self.expected_plan,
            "codex_plan_usage_ceiling": self.ceiling,
            "codex_allow_credits": self.allow_credits,
            "codex_min_credits_balance": self.min_credits_balance,
            "codex_plan_usage_checks": self.checks,
            "codex_plan_usage_first": self.first_usage,
            "codex_plan_usage_last": self.last_usage,
            "codex_plan_stop_reason": self.stop_reason,
            "codex_stripped_variables": self.stripped_variables,
        }


def build_hooks() -> ChatgptPlanHooks:
    stripped = strip_forbidden_credentials(os.environ)
    codex_home = Path(
        os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    )
    auth_path = codex_home / "auth.json"
    if not auth_path.is_file():
        raise RuntimeError(f"No staged ChatGPT login at {auth_path}")
    validate_auth_payload(json.loads(auth_path.read_text(encoding="utf-8")))

    ceiling = float(
        os.environ.get("TW_MM_CODEX_PLAN_USAGE_CEILING")
        or DEFAULT_PLAN_USAGE_CEILING
    )
    floor = os.environ.get("TW_MM_CODEX_MIN_CREDITS_BALANCE")
    hooks = ChatgptPlanHooks(
        expected_plan=os.environ.get("TW_MM_CODEX_EXPECTED_PLAN") or None,
        ceiling=ceiling,
        stripped_variables=stripped,
        effort=os.environ.get("TW_MM_CODEX_EFFORT") or None,
        allow_credits=os.environ.get("TW_MM_CODEX_ALLOW_CREDITS") == "1",
        min_credits_balance=float(floor) if floor else None,
    )
    return hooks


def run_codex_cli_agent() -> dict[str, Any]:
    return run_codex_episode(build_hooks())


def main() -> int:
    built: list[ChatgptPlanHooks] = []

    def run() -> dict[str, Any]:
        built.append(build_hooks())
        return run_codex_episode(built[0])

    # A failure after authentication (e.g. the model is refused) still
    # reports the plan and effort the run had established.
    return run_and_write_result(
        run,
        metadata=lambda: built[0].metadata() if built else {},
    )


if __name__ == "__main__":
    raise SystemExit(main())
