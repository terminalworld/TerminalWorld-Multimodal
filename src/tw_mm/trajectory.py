"""Replay explicit tool calls and wait/mouse actions through the tool server.

Keyboard actions use the keystroke tool with VimGolf syntax. Legacy TUI
keyboard recordings require conversion or the pre-consolidation checkout;
see docs/text-grid-channel.md. Mouse actions remain cell-addressed.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from tw_mm.tools.models import TOOL_ARGUMENT_MODELS

ToolCaller = Callable[[str, dict[str, Any]], dict[str, Any]]

SUPPORTED_ACTION_TYPES: frozenset[str] = frozenset(
    {"wait", "mouse", "tool"}
)


class TrajectoryError(ValueError):
    """The trajectory file is malformed or uses an unsupported action."""


@dataclass(frozen=True)
class TrajectoryStep:
    action: dict[str, Any]
    settle_ms: int | None = None

    @property
    def type(self) -> str:
        return str(self.action.get("type", ""))


@dataclass(frozen=True)
class Trajectory:
    name: str
    steps: tuple[TrajectoryStep, ...]
    path: Path | None = None

    @classmethod
    def load(cls, path: str | Path) -> "Trajectory":
        path = Path(path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TrajectoryError(f"cannot read trajectory {path}: {exc}") from exc
        return cls.from_payload(payload, path=path)

    @classmethod
    def from_payload(
        cls, payload: Any, *, path: Path | None = None
    ) -> "Trajectory":
        if not isinstance(payload, dict):
            raise TrajectoryError("trajectory must be a JSON object")
        name = payload.get("name")
        if not isinstance(name, str) or not name:
            raise TrajectoryError("trajectory needs a non-empty name")
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list):
            raise TrajectoryError("trajectory steps must be a list")
        steps: list[TrajectoryStep] = []
        for index, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict) or not isinstance(raw.get("action"), dict):
                raise TrajectoryError(f"step {index} needs an action object")
            action = raw["action"]
            action_type = action.get("type")
            if action_type not in SUPPORTED_ACTION_TYPES:
                raise TrajectoryError(
                    f"step {index} uses unsupported action type {action_type!r}; "
                    f"supported: {sorted(SUPPORTED_ACTION_TYPES)}. "
                    "Keyboard actions must use tool=keystroke; see docs/text-grid-channel.md."
                )
            if action_type == "tool":
                tool = action.get("tool")
                if not isinstance(tool, str) or tool not in TOOL_ARGUMENT_MODELS:
                    raise TrajectoryError(
                        f"step {index} uses unsupported tool {tool!r}; "
                        "keyboard actions must use keystroke. See docs/text-grid-channel.md."
                    )
            settle = raw.get("settleMs", raw.get("settle_ms"))
            if settle is not None and (
                isinstance(settle, bool) or not isinstance(settle, int) or settle <= 0
            ):
                raise TrajectoryError(f"step {index} settleMs must be a positive integer")
            steps.append(TrajectoryStep(action=action, settle_ms=settle))
        return cls(name=name, steps=tuple(steps), path=path)

    def tool_calls(self) -> list[tuple[str, dict[str, Any]]]:
        """Translate every step into (tool_name, arguments)."""
        calls: list[tuple[str, dict[str, Any]]] = []
        for index, step in enumerate(self.steps, start=1):
            calls.extend(_action_to_tool_calls(step.action, index))
        return calls


# Input tools whose calls make up a replayable action trajectory. Observation
# tools are free and side-effect free, and ``finish`` is issued by whoever
# drives the replay, so neither belongs in the exported file.
REPLAYABLE_TOOLS = frozenset(
    {"keystroke", "mouse_click", "mouse_drag", "wait"}
)


def export_replay_trajectory(
    agent_steps_path: str | Path,
    output_path: str | Path,
    *,
    name: str = "replay",
) -> int:
    """Write the input actions an agent actually issued as a replayable file.

    Reads the agent trace (``tool_call`` events carrying validated arguments)
    and emits ``{"type": "tool", "tool": ..., "arguments": ...}`` steps for
    every accepted input action, in order. Returns the number of steps.
    """
    steps: list[dict[str, Any]] = []
    for line in Path(agent_steps_path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") != "tool_call" or not event.get("ok"):
            continue
        tool = event.get("tool")
        if tool not in TOOL_ARGUMENT_MODELS:
            raise TrajectoryError(
                f"Cannot export unsupported tool {tool!r}; see docs/text-grid-channel.md."
            )
        if tool not in REPLAYABLE_TOOLS:
            continue
        steps.append(
            {
                "action": {
                    "type": "tool",
                    "tool": tool,
                    "arguments": dict(event.get("arguments") or {}),
                },
                "step": event.get("step"),
                "turn": event.get("turn"),
            }
        )
    payload = {"schemaVersion": 1, "name": name, "steps": steps}
    Path(output_path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return len(steps)


def _action_to_tool_calls(
    action: dict[str, Any], index: int
) -> list[tuple[str, dict[str, Any]]]:
    action_type = action.get("type")
    if action_type == "tool":
        tool = action.get("tool")
        arguments = action.get("arguments")
        if not isinstance(tool, str) or not tool:
            raise TrajectoryError(f"step {index}: tool action needs a tool name")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise TrajectoryError(f"step {index}: tool arguments must be an object")
        return [(tool, dict(arguments))]
    if action_type == "wait":
        duration = int(action.get("duration_ms", action.get("durationMs", 0)))
        return [
            (
                "wait",
                {
                    "mode": "delay",
                    "duration_ms": duration,
                    "timeout_ms": max(duration, 1),
                },
            )
        ]
    if action_type == "mouse":
        event = action.get("event", "click")
        if event != "click":
            raise TrajectoryError(
                f"step {index}: mouse event {event!r} has no MM equivalent "
                "(only click is supported)"
            )
        if action.get("button", "left") != "left":
            raise TrajectoryError(f"step {index}: only left clicks are supported")
        count = int(action.get("count", 1))
        call = ("mouse_click", {"column": int(action["x"]), "row": int(action["y"])})
        return [call] * count
    raise TrajectoryError(f"step {index}: unsupported action type {action_type!r}")


@dataclass
class ReplayReport:
    name: str
    tool_calls: int = 0
    results: list[dict[str, Any]] = field(default_factory=list)
    duration_seconds: float = 0.0


def replay_trajectory(
    trajectory: Trajectory,
    call_tool: ToolCaller,
    *,
    stop_on_error: bool = True,
) -> ReplayReport:
    """Send every step through ``call_tool`` and stop at the first rejection."""
    started = time.time()
    report = ReplayReport(name=trajectory.name)
    for step_index, step in enumerate(trajectory.steps, start=1):
        for tool_name, arguments in _action_to_tool_calls(step.action, step_index):
            result = call_tool(tool_name, arguments)
            report.tool_calls += 1
            report.results.append(
                {
                    "step": step_index,
                    "tool": tool_name,
                    "arguments": arguments,
                    "ok": bool(result.get("ok")),
                    "error": result.get("error"),
                }
            )
            if not result.get("ok") and stop_on_error:
                report.duration_seconds = time.time() - started
                raise RuntimeError(
                    f"trajectory {trajectory.name!r} step {step_index} "
                    f"({tool_name}) was rejected: {result.get('error', result)}"
                )
        if step.settle_ms:
            time.sleep(step.settle_ms / 1000)
    report.duration_seconds = time.time() - started
    return report
