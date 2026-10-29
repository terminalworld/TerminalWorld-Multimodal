from __future__ import annotations

from collections.abc import Iterable, Iterator
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tw_mm.tools.models import (
    TEXT_CHANNEL_ARGUMENT_MODELS,
    TOOL_ARGUMENT_MODELS,
    argument_models_for,
)


# The episode budget is counted in model turns. A turn is one answer the
# model gave: a tool call, plain text, malformed or truncated output alike,
# so a model pays for every reply whether or not it became an action. A
# request that produced no answer (a rate limit, a server error, an empty
# completion) is retried without costing a turn. Every runtime records a
# counted turn as exactly one ``tool_call`` or ``invalid_decision`` trace
# event, which is how a resumed episode recovers what was already spent.
# A step is one tool the runtime ran; a step cap is still available but off
# by default.
DEFAULT_MAX_TURNS = 600


def budget_exhausted_reason(
    *, steps: int, max_steps: int, turns: int, max_turns: int
) -> str:
    """Why a run ended without ``finish``: the turn budget or a step cap."""
    if max_turns and turns >= max_turns:
        return (
            f"Agent did not call finish within {max_turns} model turns "
            f"({steps} tool steps, {turns - steps} turns without a tool call)"
        )
    return f"Agent did not call finish within {max_steps} tool steps"


def budget_exhausted_status(*, turns: int, max_turns: int) -> str:
    """Agent status for a loop that ran out of budget."""
    return "max_turns" if max_turns and turns >= max_turns else "max_steps"


# Requests that produced no answer cost no turn, so a provider that kept
# failing would loop until the wall clock ran out (or forever with no time
# limit). This many unanswered requests in one episode end it as failed.
MAX_UNANSWERED_REQUESTS = 100

# The opening of a reply that was not a decision, kept with its
# invalid_decision event so the turn can be audited after the provider's own
# session (often in the agent container's tmpfs) is gone. Kimi K3's
# prose-only replies ran 40-120 characters; 300 also keeps the start of a
# malformed or truncated JSON object.
INVALID_RESPONSE_EXCERPT_CHARS = 300


def invalid_response_fields(response: Any) -> dict[str, Any]:
    """Length and opening of the reply an invalid_decision event refers to."""
    if response is None:
        text = ""
    elif isinstance(response, str):
        text = response
    else:
        text = json.dumps(response, ensure_ascii=False)
    return {
        "response_chars": len(text),
        "response_excerpt": text[:INVALID_RESPONSE_EXCERPT_CHARS],
    }


def check_unanswered_requests(requests: int, turns: int) -> None:
    """Raise once ``requests`` sent have left too many without an answer."""
    unanswered = requests - turns
    if unanswered >= MAX_UNANSWERED_REQUESTS:
        raise RuntimeError(
            f"{unanswered} model requests produced no answer "
            f"({turns} answered); giving up on the provider"
        )


class AgentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=1000)

    def validated_arguments(self) -> dict[str, Any]:
        model = TOOL_ARGUMENT_MODELS.get(self.tool)
        if model is None:
            raise ValueError(f"Unknown agent tool: {self.tool}")
        supplied = {
            name: value
            for name, value in self.arguments.items()
            if value is not None
        }
        try:
            return model.model_validate(supplied).model_dump()
        except ValidationError:
            # A tool whose text-channel form is a different model (mouse_drag
            # by terminal cell) is valid in that form too. Which form an
            # episode accepts is the tool server's call: it validates against
            # the episode's own catalogue (argument_models_for).
            text_model = TEXT_CHANNEL_ARGUMENT_MODELS.get(self.tool)
            if text_model is None or text_model is model:
                raise
            try:
                return text_model.model_validate(supplied).model_dump()
            except ValidationError:
                # Report the form the reply was written in.
                if set(supplied) <= set(text_model.model_fields) and not (
                    set(supplied) <= set(model.model_fields)
                ):
                    raise
            raise


def _without_schema_annotations(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_schema_annotations(item)
            for key, item in value.items()
            if key not in {"default", "title"}
        }
    if isinstance(value, list):
        return [_without_schema_annotations(item) for item in value]
    return value


def _allows_null(schema: dict[str, Any]) -> bool:
    schema_type = schema.get("type")
    if schema_type == "null":
        return True
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    return any(
        isinstance(option, dict) and _allows_null(option)
        for option in schema.get("anyOf", [])
    )


# Fields a model's cross-field validator can demand even though the field
# itself carries a default. Without ``strict`` these stay in ``required``: a
# provider that does not enforce the strict form would otherwise be told the
# field is optional and then have the runtime refuse the reply. Observed for
# ``mouse_click``, which MiniMax answered with x and y alone 11 times.
# Keyed by tool name; the values name the fields each validator can require.
CONDITIONALLY_REQUIRED_ARGUMENTS: dict[str, frozenset[str]] = {
    # validate_addressing: (x, y, based_on_capture_index) or (column, row).
    # JSON Schema cannot express the exclusive choice, so every addressing
    # field is required and the unused group is sent as nulls, which is what
    # the strict form makes Codex and the Claude CLI do.
    "mouse_click": frozenset({"x", "y", "based_on_capture_index", "column", "row"}),
    # validate_condition: mode 'delay' requires duration_ms, 'text' and
    # 'regex' require value.
    "wait": frozenset({"duration_ms", "value"}),
    # validate_video_request: exactly one of path or artifact_id.
    "view_video": frozenset({"path", "artifact_id"}),
}

# Tools whose validator constrains values rather than presence, so the
# non-strict schema needs nothing extra from them: keystroke bounds the
# sequence size, mouse_drag refuses identical endpoints, view_grid_video
# refuses an interval that ends before it starts.
VALUE_ONLY_ARGUMENT_VALIDATORS: frozenset[str] = frozenset(
    {"keystroke", "mouse_drag", "view_grid_video"}
)


def _tool_arguments_schema(
    tool_name: str,
    model: type[BaseModel],
    *,
    strict: bool,
) -> dict[str, Any]:
    """One tool's ``arguments`` branch.

    ``strict`` is the OpenAI structured-output convention Codex and the
    Claude CLI are given: every property is listed in ``required``, and an
    optional one accepts ``null``. Providers that enforce it make the model
    spell out every field.

    Without ``strict``, only the genuinely required fields are required. The
    null unions stay, so a reply in either style validates. MiniMax does not
    enforce the strict form, so its model writes only the fields it needs
    (observed: 27 of 58 turns of a real run were rejected over a missing
    ``delay_ms`` that has a default); this form accepts those replies and
    lets the provider's own validation do its job.
    """
    source = model.model_json_schema()
    source_properties = source.get("properties", {})
    originally_required = set(source.get("required", []))
    properties: dict[str, Any] = {}

    for name, raw_schema in source_properties.items():
        field_schema = _without_schema_annotations(raw_schema)
        if name not in originally_required and not _allows_null(field_schema):
            field_schema = {
                "anyOf": [field_schema, {"type": "null"}],
            }
        properties[name] = field_schema

    if strict:
        required = list(properties)
    else:
        keep = originally_required | CONDITIONALLY_REQUIRED_ARGUMENTS.get(tool_name, frozenset())
        required = [name for name in properties if name in keep]
    return {
        "type": "object",
        "description": f"Arguments for the {tool_name} tool.",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


# Tools whose result carries a video clip the runtime delivers to the model.
VIDEO_RESULT_TOOLS: tuple[str, ...] = ("video_stop", "view_video")
# The per-call delivery argument a runtime adds to those tools when its
# model takes video natively and the episode lets the model choose
# (``video_delivery_mode = "agent_choice"``). It belongs to the runtime, not
# the tool server: pop_video_delivery removes it before the decision is
# validated or executed, so the tools' own argument models never see it.
VIDEO_DELIVERY_ARGUMENT = "delivery"
VIDEO_DELIVERY_CHOICES: tuple[str, ...] = ("frames", "video")
VIDEO_DELIVERY_DESCRIPTION = (
    "How the runtime hands you the clip: 'frames' (default) extracts still "
    "frames at frame_fps, at most the per-turn frame budget; 'video' attaches "
    "the selected clip itself as one video input (frame_fps is ignored)."
)


def pop_video_delivery(decision: AgentDecision) -> tuple[AgentDecision, str | None]:
    """Split the runtime-only ``delivery`` choice off a video decision.

    Returns the decision the tool server will see and the requested delivery
    (``None`` when the model left it out). An invalid value, or the argument
    on any other tool, is a ValueError the runtime reports as an invalid
    decision.
    """
    if VIDEO_DELIVERY_ARGUMENT not in decision.arguments:
        return decision, None
    if decision.tool not in VIDEO_RESULT_TOOLS:
        raise ValueError(
            f"'{VIDEO_DELIVERY_ARGUMENT}' is only accepted by {', '.join(VIDEO_RESULT_TOOLS)}"
        )
    arguments = dict(decision.arguments)
    choice = arguments.pop(VIDEO_DELIVERY_ARGUMENT)
    if choice is not None and choice not in VIDEO_DELIVERY_CHOICES:
        raise ValueError(
            f"{VIDEO_DELIVERY_ARGUMENT} must be one of {list(VIDEO_DELIVERY_CHOICES)}, got {choice!r}"
        )
    return decision.model_copy(update={"arguments": arguments}), choice


def decision_output_schema(
    tool_names: Iterable[str] | None = None,
    *,
    strict: bool = True,
    video_delivery_choice: bool = False,
) -> dict[str, Any]:
    """The JSON schema of one agent decision.

    Whatever ``strict`` is, the ``tool`` enum admits only the episode's
    enabled tools, each argument branch forbids unknown properties, and a
    field a cross-field validator can demand stays required
    (:data:`CONDITIONALLY_REQUIRED_ARGUMENTS`). The
    branches are an ``anyOf`` that is not tied to the chosen ``tool``, so the
    authoritative argument check is :meth:`AgentDecision.validated_arguments`
    either way; the schema steers the reply and bounds the tool name.

    ``video_delivery_choice`` adds the runtime's optional ``delivery``
    argument to the video tools' branches (see :func:`pop_video_delivery`).
    """
    selected = (
        sorted(TOOL_ARGUMENT_MODELS)
        if tool_names is None
        else sorted(set(tool_names))
    )
    unknown = set(selected) - set(TOOL_ARGUMENT_MODELS)
    if unknown:
        raise ValueError(f"Unknown tools in output schema: {sorted(unknown)}")
    if not selected:
        raise ValueError("At least one tool is required in the output schema")
    # Without the screenshot channel a tool is offered in its text-channel
    # form (mouse_click by terminal cell only), matching the episode's catalogue.
    models = argument_models_for(selected)
    argument_schemas = [
        _tool_arguments_schema(tool_name, models[tool_name], strict=strict)
        for tool_name in selected
    ]
    if video_delivery_choice:
        for tool_name, branch in zip(selected, argument_schemas):
            if tool_name in VIDEO_RESULT_TOOLS:
                branch["properties"][VIDEO_DELIVERY_ARGUMENT] = {
                    "anyOf": [
                        {"type": "string", "enum": list(VIDEO_DELIVERY_CHOICES)},
                        {"type": "null"},
                    ],
                    "description": VIDEO_DELIVERY_DESCRIPTION,
                }
                if strict:
                    branch["required"].append(VIDEO_DELIVERY_ARGUMENT)
    return {
        "type": "object",
        "properties": {
            "tool": {
                "type": "string",
                "enum": selected,
            },
            "arguments": {"anyOf": argument_schemas},
            "reason": {"type": "string"},
        },
        "required": ["tool", "arguments", "reason"],
        "additionalProperties": False,
    }


def _balanced_objects(text: str) -> Iterator[str]:
    """Yield every outermost ``{...}`` span of ``text``, left to right.

    Brace counting that skips over string literals, so a brace inside a
    ``reason`` string does not end the object early.
    """
    depth = 0
    start: int | None = None
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                yield text[start : index + 1]
                start = None


def _embedded_decision(raw: str) -> dict[str, Any]:
    """The first embedded JSON object that looks like a decision.

    For providers that do not enforce the response schema. Two shapes were
    measured in real runs and both are recovered here: a sentence followed by
    the decision (MiniMax 146 turns, because mcode's own system prompt asks
    the model for a preamble before acting), and two decisions in one reply,
    of which the first is taken.
    """
    for span in _balanced_objects(raw):
        try:
            payload = json.loads(span)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "tool" in payload:
            return payload
    raise ValueError("Agent response contains no JSON object naming a tool")


def parse_decision(raw: str | None, *, lenient: bool = False) -> AgentDecision:
    """Parse one decision from a model reply.

    ``lenient`` additionally accepts a decision embedded in surrounding text,
    for the providers whose endpoint does not enforce the output schema
    (MiniMax, DeepSeek). Codex and the Claude CLI stay strict: their
    providers do enforce it, so a reply that is not a bare decision there is
    an anomaly worth reporting rather than salvaging.
    """
    if not raw:
        raise ValueError("Agent returned no final response")
    candidate = raw.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1)
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        if not lenient:
            raise ValueError("Agent response is not valid JSON") from exc
        payload = _embedded_decision(raw)
    return AgentDecision.model_validate(payload)
