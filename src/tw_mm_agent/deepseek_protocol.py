"""Text-only DSML recovery for DeepSeek; shared agent parsing stays unchanged.

This translates an explicitly named call, never plans or runs one. JSON replies
retain the shared parser's precedence and validation. DSML values are consumed
before structural tags: VimGolf keys and JSON strings are not XML markup.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from pydantic import ValidationError

from tw_mm.tools.models import TEXT_CHANNEL_ARGUMENT_MODELS, TOOL_ARGUMENT_MODELS
from tw_mm_agent.protocol import AgentDecision, parse_decision


_PREFIX = r"[｜|]{1,2}DSML[｜|]{1,2}"
_NAMES = r"function_calls|tool_calls|calls|invoke|parameter"
_START = re.compile(rf"<{_PREFIX}\s*(?:{_NAMES})\b")
_TAG = re.compile(
    rf"<(?P<closing>/(?:<)?)?(?P<prefix>{_PREFIX})\s*"
    rf"(?P<name>{_NAMES})\b(?P<attrs>[^<>]*)>"
    r"|</(?P<bare>function_calls|tool_calls|calls|invoke|parameter|arguments)\s*>"
    r"|<parameter\b(?P<bare_attrs>[^<>]*)>"
    rf"|</(?P<nameless>{_PREFIX})\s*>"
    # A measured closing-tag typo: the leading '</' was omitted. Only
    # accepted where a closing tag is expected, never as an opening call.
    rf"|(?<![｜|])(?P<unbracketed>{_PREFIX})\s*"
    r"(?P<unbracketed_name>parameter|invoke|function_calls|tool_calls|calls)\s*>"
)
_ATTRIBUTE = re.compile(r'''\s*([a-z_]+)\s*=\s*("[^"]*"|'[^']*')''')
_HYBRID = re.compile(rf'<{_PREFIX}\s*invoke\s+name\s*=\s*(?=")')
_PARAMETER_START = re.compile(rf"(?:<{_PREFIX}\s*parameter\b|<parameter\s+name\s*=)")
_HYBRID_PARAMETER = re.compile(
    rf'<{_PREFIX}\s*parameter\s+name\s*=\s*"(?P<field>arguments|reason)"\s*:\s*'
)
_BLOCKS = {"calls", "tool_calls", "function_calls"}
_NO_REASON = "Recovered from DeepSeek DSML; no reason supplied."


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate DSML JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> Any:
    raise ValueError(f"Invalid DSML JSON constant: {value}")


_JSON = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


@dataclass(frozen=True)
class DeepSeekDecision:
    decision: AgentDecision
    source: str
    repairs: tuple[str, ...] = ()
    additional_calls_ignored: bool = False


@dataclass(frozen=True)
class _Tag:
    name: str
    closing: bool
    attrs: str


class _Reader:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.pending: _Tag | None = None
        self.repairs: list[str] = []

    def repair(self, name: str) -> None:
        if name not in self.repairs:
            self.repairs.append(name)

    def whitespace(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1

    def tag(self, *, consume: bool = True) -> _Tag | None:
        if self.pending is not None:
            tag = self.pending
            if consume:
                self.pending = None
            return tag
        self.whitespace()
        match = _TAG.match(self.text, self.pos)
        if match is None:
            return None
        if match["bare_attrs"] is not None:
            tag = _Tag("parameter", False, match["bare_attrs"])
            repair = "parameter_tag_spelling"
        elif match["nameless"]:
            tag = _Tag("", True, "")
            repair = "closing_tag_spelling"
        elif match["bare"] or match["unbracketed"]:
            tag = _Tag(match["bare"] or match["unbracketed_name"], True, "")
            repair = "closing_tag_spelling"
        else:
            tag = _Tag(match["name"], bool(match["closing"]), match["attrs"])
            repair = "closing_tag_spelling" if match["closing"] == "/<" else (
                "marker_variant" if match["prefix"] != "｜DSML｜" else None
            )
        if consume:
            self.pos = match.end()
            if repair:
                self.repair(repair)
        return tag

    @staticmethod
    def attributes(tag: _Tag, allowed: set[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        pos = 0
        while tag.attrs[pos:].strip():
            match = _ATTRIBUTE.match(tag.attrs, pos)
            if match is None or match[1] not in allowed or match[1] in result:
                raise ValueError("Malformed or duplicate DSML attribute")
            result[match[1]] = match[2][1:-1]
            pos = match.end()
        return result

    def decode(self) -> Any:
        self.whitespace()
        value, self.pos = _JSON.raw_decode(self.text, self.pos)
        return value

    def string_parameter(self, tool: str, name: str) -> bool:
        # A missing string flag is recoverable only from an unambiguous
        # existing schema. Never turn keys such as '123' or 'null' into JSON.
        if name in {"reason", "arguments"}:
            return name == "reason"
        for models in (TOOL_ARGUMENT_MODELS, TEXT_CHANNEL_ARGUMENT_MODELS):
            model = models.get(tool)
            if model is None:
                continue
            schema = model.model_json_schema().get("properties", {}).get(name)
            if schema is None:
                continue
            types = {s.get("type") for s in schema.get("anyOf", [schema])}
            types.discard("null")
            if types == {"string"}:
                return True
            if types and None not in types and "string" not in types:
                return False
        raise ValueError(f"DSML parameter {name!r} needs an explicit string flag")

    def parameter(self, tool: str) -> tuple[str, Any, dict[str, Any]]:
        hybrid = _HYBRID_PARAMETER.match(self.text, self.pos) if self.pending is None else None
        if hybrid:
            name = hybrid["field"]
            prefix = "{" + json.dumps(name) + ":"
            envelope, end = _JSON.raw_decode(prefix + self.text[hybrid.end():])
            allowed = {"arguments", "reason"} if name == "arguments" else {"reason"}
            if not isinstance(envelope, dict) or not set(envelope) <= allowed:
                raise ValueError("Ambiguous DSML arguments envelope")
            self.pos = hybrid.end() + end - len(prefix)
            value = envelope[name]
            extra = {key: item for key, item in envelope.items() if key != name}
            self.repair("parameter_json_envelope")
            self.parameter_end(name, is_string=False)
            return name, value, extra
        tag = self.tag()
        if tag is None:
            raise ValueError("DSML parameter has an incomplete header")
        attrs = self.attributes(tag, {"name", "string"})
        name = attrs.get("name")
        if not name:
            raise ValueError("DSML parameter has no name")
        flag = attrs.get("string")
        if flag not in {None, "true", "false"}:
            raise ValueError("Invalid DSML string flag")
        is_string = flag == "true" if flag else self.string_parameter(tool, name)
        if flag is None:
            self.repair("string_flag_from_schema")
        extra: dict[str, Any] = {}
        if is_string:
            end = _TAG.search(self.text, self.pos)
            if end is None:
                raise ValueError("Unterminated DSML string parameter")
            # Do not strip or unescape raw strings. This preserves spaces,
            # newlines, backslashes, <Esc>, <CR>, and literal XML/HTML.
            value = self.text[self.pos:end.start()]
            self.pos = end.start()
        else:
            self.whitespace()
            start = self.pos
            value = self.decode()
            self.whitespace()
            if name == "arguments" and self.text[self.pos:self.pos + 1] == ",":
                # Measured hybrid: {args...}, "reason": "..."}. Reframing
                # the complete envelope must succeed, with no unknown keys.
                prefix = '{"arguments":'
                envelope, end = _JSON.raw_decode(prefix + self.text[start:])
                if set(envelope) != {"arguments", "reason"}:
                    raise ValueError("Ambiguous DSML arguments envelope")
                value = envelope["arguments"]
                extra["reason"] = envelope["reason"]
                self.pos = start + end - len(prefix)
                self.repair("arguments_reason_envelope")
        self.parameter_end(name, is_string=is_string)
        return name, value, extra

    def parameter_end(self, name: str, *, is_string: bool) -> None:
        end_tag = self.tag(consume=False)
        if end_tag is not None and end_tag.closing and end_tag.name in {"", "parameter", "arguments"}:
            self.tag()
            if end_tag.name == "arguments":
                if name != "arguments":
                    raise ValueError("Mismatched DSML parameter closing tag")
                self.repair("closing_tag_spelling")
            if end_tag.attrs.strip():
                # Measured '</...parameter name="reason" string="true">':
                # it closes the old parameter and opens the named next one.
                following = self.attributes(end_tag, {"name", "string"})
                if "name" not in following:
                    raise ValueError("Malformed DSML parameter boundary")
                self.pending = _Tag("parameter", False, end_tag.attrs)
                self.repair("combined_parameter_boundary")
        elif (not is_string or name == "reason") and (
            self.pos == len(self.text)
            or end_tag is not None and (
                end_tag.name == "parameter" and not end_tag.closing
                or end_tag.closing and end_tag.name in _BLOCKS | {"invoke"}
            )
        ):
            # A JSON value is complete; only a delimiter is missing. The
            # audit-only reason may also end at the invoke close; never
            # infer a missing delimiter for a raw action string like keys.
            self.repair("missing_parameter_close")
        else:
            raise ValueError("Unterminated or ambiguous DSML parameter")

    def invocation(self) -> AgentDecision:
        self.whitespace()
        hybrid = _HYBRID.match(self.text, self.pos)
        if hybrid:
            _, end = _JSON.raw_decode(self.text, hybrid.end())
            suffix = self.text[end:].lstrip()
            if suffix.startswith(","):
                # name="tool", "arguments": {...}, "reason": "..."}
                # The tool name and entire JSON envelope must be present.
                prefix = '{"tool":'
                envelope, end = _JSON.raw_decode(prefix + self.text[hybrid.end():])
                self.pos = hybrid.end() + end - len(prefix)
                self.repair("invoke_json_envelope")
                return self.decision(envelope)
        tag = self.tag()
        if tag is None or tag.closing or tag.name != "invoke":
            raise ValueError("DSML response has no complete named invocation")
        attrs = self.attributes(tag, {"name"})
        tool = attrs.get("name")
        if not tool:
            raise ValueError("DSML invocation has no tool name")
        parameters: dict[str, Any] = {}
        while True:
            tag = self.tag(consume=False)
            if tag is not None and tag.name == "parameter" and tag.closing and tag.attrs.strip():
                # A parameter opener with an accidental '/'. It still has
                # to contain a complete name, type and value.
                self.attributes(tag, {"name", "string"})
                self.tag()
                self.pending = _Tag("parameter", False, tag.attrs)
                self.repair("parameter_open_slash")
                tag = self.pending
            if (tag is not None and tag.name == "parameter" and not tag.closing) or (
                self.pending is None and _PARAMETER_START.match(self.text, self.pos)
            ):
                name, value, extra = self.parameter(tool)
                for key, item in [(name, value), *extra.items()]:
                    if key in parameters:
                        raise ValueError(f"Duplicate DSML parameter: {key}")
                    parameters[key] = item
            elif tag is not None and tag.closing and tag.name == "invoke":
                self.tag()
                if tag.attrs.strip():
                    raise ValueError("Malformed DSML invocation closing tag")
                break
            elif parameters and tag is not None and tag.closing and tag.name in {"", "parameter", "arguments"}:
                # Duplicate empty closers after a fully consumed parameter
                # carry no new value. Named/nested calls are never skipped.
                self.tag()
                self.repair("redundant_parameter_close")
            elif tag is not None and tag.name == "invoke" and not tag.attrs.strip():
                # '<...invoke>' immediately before the outer close is a
                # measured missing-slash typo, not another named action.
                self.tag()
                following = self.tag(consume=False)
                if self.pos != len(self.text) and not (
                    following is not None and following.closing and following.name in _BLOCKS
                ):
                    raise ValueError("Nested or ambiguous DSML invocation")
                self.repair("invoke_close_slash")
                break
            elif self.pos == len(self.text) or (
                tag is not None and tag.closing and tag.name in _BLOCKS
            ):
                self.repair("missing_invoke_close")
                break
            else:
                raise ValueError("Nested or ambiguous DSML invocation")
        reason = parameters.pop("reason", _NO_REASON)
        if "arguments" in parameters:
            if set(parameters) != {"arguments"}:
                raise ValueError("DSML mixes arguments object and direct parameters")
            arguments = parameters["arguments"]
        else:
            arguments = parameters
        return self.decision({"tool": tool, "arguments": arguments, "reason": reason})

    def decision(self, payload: dict[str, Any]) -> AgentDecision:
        if "reason" not in payload or payload["reason"] == _NO_REASON:
            payload = {**payload, "reason": _NO_REASON}
            self.repair("missing_reason_metadata")
        return AgentDecision.model_validate(payload)

    def parse(self) -> DeepSeekDecision:
        start = _START.search(self.text)
        if start is None:
            raise ValueError("Agent response contains no DSML invocation")
        self.pos = start.start()
        tag = self.tag(consume=False)
        if tag is not None and tag.name in _BLOCKS and not tag.closing:
            if tag.attrs.strip():
                raise ValueError("Malformed DSML call block")
            self.tag()
        else:
            self.repair("missing_outer_block")
        decision = self.invocation()
        tag = self.tag(consume=False)
        # Match shared JSON's first-decision policy. Do not execute, queue,
        # or select a better call from any later invocations.
        additional = tag is not None and tag.name == "invoke" and not tag.closing
        return DeepSeekDecision(decision, "dsml", tuple(self.repairs), additional)


def parse_deepseek_decision(raw: str | None) -> DeepSeekDecision:
    """Keep existing JSON behavior; recover only text DSML as a fallback.

    Schema errors in a JSON decision are not a reason to reinterpret the
    reply. Argument validation and execution remain the runtime's job.
    """
    try:
        return DeepSeekDecision(parse_decision(raw, lenient=True), "json")
    except ValidationError:
        raise
    except ValueError:
        if not raw or _START.search(raw) is None:
            raise
    return _Reader(raw).parse()
