from __future__ import annotations

import time
from typing import Any

from pydantic import ValidationError

from tw_mm.tool_session import ActionBudgetExhausted, ToolSession
from tw_mm.tools.functions import FUNCTIONS
from tw_mm.tools.limits import ACTION_TOOLS
from tw_mm.tools.models import TOOL_ARGUMENT_MODELS, argument_models_for


def _run_with_budget(
    session: ToolSession,
    tool_name: str,
    arguments: dict[str, Any],
    validated: Any,
    start: float,
) -> dict[str, Any]:
    """Enforce the input-action budget around one tool function.

    Order matters and mirrors the upstream TUI suite: budget check, then the
    validated call, then count -- only when the input actually reached the
    terminal. Observations never pass through here.
    """
    if tool_name in ACTION_TOOLS:
        check = getattr(session, "check_action_budget", None)
        if check is not None:
            try:
                check()
            except ActionBudgetExhausted as exc:
                result = {
                    "ok": False,
                    "tool": tool_name,
                    "error_type": "action_budget_exhausted",
                    "error": str(exc),
                    "max_actions": exc.max_actions,
                    "action_count": getattr(session, "action_count", None),
                }
                session.log_tool_call(
                    tool_name=tool_name,
                    arguments=arguments,
                    result=result,
                    start_time=start,
                    end_time=time.time(),
                    error=result["error"],
                )
                return result
    result = FUNCTIONS[tool_name](session, **validated.model_dump())
    if tool_name in ACTION_TOOLS and (
        result.get("ok") is True or result.get("action_ok") is True
    ):
        consume = getattr(session, "consume_action", None)
        if consume is not None:
            count = consume(tool_name)
            result["action_count"] = count
            remaining = getattr(session, "remaining_actions", None)
            if remaining is not None:
                result["remaining_actions"] = remaining()
    return result


def call_tool(
    session: ToolSession,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    start = time.time()

    if arguments is None:
        arguments = {}

    if tool_name not in FUNCTIONS:
        result = {
            "ok": False,
            "error_type": "unknown_tool",
            "error": f"Unknown tool: {tool_name}",
            "available_tools": sorted(FUNCTIONS.keys()),
        }
        session.log_tool_call(
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            start_time=start,
            end_time=time.time(),
            error=result["error"],
        )
        return result

    enabled_tools = getattr(session, "enabled_tools", None)
    if enabled_tools is not None and tool_name not in enabled_tools:
        result = {
            "ok": False,
            "tool": tool_name,
            "error_type": "tool_disabled",
            "error": f"Tool is disabled for this task: {tool_name}",
            "enabled_tools": sorted(enabled_tools),
        }
        session.log_tool_call(
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            start_time=start,
            end_time=time.time(),
            error=result["error"],
        )
        return result

    # An episode without screenshots validates against the text-channel form
    # of a tool (mouse_click by terminal cell only), the form its catalogue shows.
    argument_models = (
        TOOL_ARGUMENT_MODELS
        if enabled_tools is None
        else argument_models_for(enabled_tools)
    )
    argument_model = argument_models.get(tool_name)
    if argument_model is None:
        result = {
            "ok": False,
            "error_type": "tool_configuration_error",
            "error": f"No argument model is registered for tool: {tool_name}",
        }
        session.log_tool_call(
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            start_time=start,
            end_time=time.time(),
            error=result["error"],
        )
        return result

    try:
        validated = argument_model.model_validate(arguments)
    except ValidationError as exc:
        result = {
            "ok": False,
            "tool": tool_name,
            "error_type": "validation_error",
            "error": f"Invalid arguments for tool: {tool_name}",
            "validation_errors": exc.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            ),
        }
        session.log_tool_call(
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            start_time=start,
            end_time=time.time(),
            error=result["error"],
        )
        return result

    gate = getattr(session, "tool_gate", None)
    if gate is None:
        return _run_with_budget(session, tool_name, arguments, validated, start)

    acquired, active = gate.try_enter(tool_name)
    if not acquired:
        active_name = active.name if active is not None else "unknown"
        active_since = active.started_at if active is not None else None
        result = {
            "ok": False,
            "tool": tool_name,
            "error_type": "tool_busy",
            "error": (
                "Another tool is still executing: "
                f"{active_name}. Wait before calling another tool."
            ),
            "active_tool": active_name,
            "active_since": active_since,
            "retry_after_seconds": 1.0,
        }
        end = time.time()
        session.log_tool_call(
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            start_time=start,
            end_time=end,
            error=result["error"],
        )
        return result

    try:
        if getattr(session, "finished", False):
            result = {
                "ok": False,
                "tool": tool_name,
                "error_type": "episode_finished",
                "error": "The agent episode is finished; no further tools are allowed.",
            }
            session.log_tool_call(
                tool_name=tool_name,
                arguments=arguments,
                result=result,
                start_time=start,
                end_time=time.time(),
                error=result["error"],
            )
            return result

        return _run_with_budget(session, tool_name, arguments, validated, start)
    finally:
        gate.leave()
