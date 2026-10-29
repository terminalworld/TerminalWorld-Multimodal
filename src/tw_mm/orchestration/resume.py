"""Resume an interrupted episode by replaying the agent's own input actions.

An episode that died for an infrastructure reason (the Docker daemon stalled,
the controller crashed, a provider quota ran out) can continue instead of
starting over, for tasks whose state is a pure function of the input
sequence: turn-based and static applications. So can one that ran out of
budget before the agent called finish (time, turns, steps); it was scored
then, and its resume is given a new budget explicitly (``resume_budget``).
Only an episode the agent ended with finish is final. Nothing of the old
container survives, so the state is rebuilt in a fresh one:

1. The interrupted run's agent trace is read back. Its accepted input actions
   (keystrokes, clicks, drags, waits) are the replay; its screenshots are the
   checkpoints the replay is held to.
2. The replay stops before the first input whose outcome is unknown (a
   timeout or a transport error: the keys may or may not have reached the
   application) and then falls back to the last screenshot before it, so the
   resumed state is one the agent actually saw.
3. The controller sends the actions again through the same tool session the
   agent uses, so the action budget and the verifier's evidence count them
   exactly as before, and waits at every checkpoint for the screen to match
   the agent's own screenshot. The last checkpoint must match; any mismatch
   there aborts the resume before a new agent is started.
4. The new agent gets the remaining step and time budget, or the one given
   for the resume, and continues its saved conversation (or, without one, a
   log of its earlier tool calls with the reasons it gave).

A run that itself resumed another names it in ``traj/resume.json``; resuming
it again replays the whole chain.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from tw_mm.checkpoint_screens import CHECKPOINT_SCREENS
from tw_mm.tools.limits import ACTION_TOOLS
from tw_mm.trajectory import REPLAYABLE_TOOLS


RESUME_RECORD = "resume.json"
# Agent statuses that end an episode without finish but still deserve a
# verdict. Such an episode is scored, and may still be resumed with a budget
# given for the resume.
BUDGET_EXHAUSTED_STATUSES = frozenset(
    {"timeout", "max_turns", "max_steps", "context_exhausted", "invalid_output"}
)
# The budget a resumed agent is given, as recorded in traj/resume.json. Each
# may be set explicitly for a resume; one the interrupted run used up must be.
BUDGET_KEYS = ("max_turns", "max_steps", "timeout_seconds", "max_actions")
BUDGET_FLAGS = {
    "max_turns": "--resume-max-turns",
    "max_steps": "--resume-max-steps",
    "timeout_seconds": "--resume-timeout-seconds",
    "max_actions": "--resume-max-actions",
}
# A resumed agent with time left gets at least this much.
MIN_RESUME_SECONDS = 60
CHECKPOINT_TOOL = "current_shot"
# mouse_click / mouse_drag in screenshot pixels carry the capture they aim at.
PIXEL_CAPTURE_ARGUMENT = "based_on_capture_index"
# Error types returned before a tool sends anything: such a call left the
# application untouched and is simply skipped. Any other failed input is
# ambiguous and ends the replay. invalid_mouse_action is a ValueError from the
# mouse tools' argument and in-window checks, which run before the pointer
# moves; once the input is recorded a failure is mouse_observation_error.
REJECTED_ERROR_TYPES = frozenset(
    {
        "action_budget_exhausted",
        "authentication_error",
        "episode_finished",
        "invalid_mouse_action",
        "request_validation_error",
        "tool_busy",
        "tool_configuration_error",
        "tool_disabled",
        "unknown_tool",
        "validation_error",
    }
)
# A pixel differs when any channel moves by more than this, which ignores
# rendering noise. The screen is compared in BLOCK x BLOCK tiles, smaller than
# one terminal cell: a tile differs when BLOCK_PIXELS of its pixels do, and a
# screen matches only when no tile does (DEFAULT_TOLERANCE). A pixel fraction
# would not do: one aircraft one cell away moves well under 0.1% of a screen.
PIXEL_THRESHOLD = 32
BLOCK = 8
BLOCK_PIXELS = 3
DEFAULT_TOLERANCE = 0
# How long the replay waits for an intermediate checkpoint (it only paces the
# replay) and for the final one (it decides whether the resume may go on).
INTERMEDIATE_TIMEOUT_SECONDS = 15.0
FINAL_TIMEOUT_SECONDS = 60.0
POLL_SECONDS = 0.5
# Consecutive inputs with no checkpoint between them keep their original
# spacing, up to this, so a slow application gets the time it had before.
MAX_INPUT_GAP_SECONDS = 3.0
# History lines given to the resumed agent; older ones are summarised. The
# note also stays under MAX_NOTE_BYTES: ZCode takes a turn's text as one
# argument of at most 120 kB.
MAX_NOTE_CALLS = 1000
MAX_NOTE_BYTES = 96_000


class ResumeError(RuntimeError):
    """The run cannot be resumed (wrong task, has a verdict, no evidence)."""


class ResumeDiverged(RuntimeError):
    """The replayed environment does not match what the agent saw."""


@dataclass(frozen=True)
class PriorCall:
    step: int
    tool: str
    arguments: dict[str, Any]
    reason: str
    ok: bool
    timestamp: float
    image_path: Path | None = None
    # The character grid behind the screenshot, when the run recorded it
    # (tw_mm.checkpoint_screens).
    screen_text: str | None = None

    @property
    def is_input(self) -> bool:
        return self.tool in REPLAYABLE_TOOLS

    @property
    def is_checkpoint(self) -> bool:
        return self.ok and self.tool == CHECKPOINT_TOOL and self.image_path is not None


@dataclass
class ResumePlan:
    source_run_dir: Path
    source_run_id: str
    chain: list[str]
    calls: list[PriorCall]
    prior_elapsed_seconds: float
    dropped_steps: int = 0
    # Answers before the resume point that produced no tool call (invalid
    # decisions); with the calls, they are the model turns already spent.
    prior_invalid_turns: int = 0
    truncated_reason: str | None = None
    # The interrupted run's own calls after the resume point: done (or tried)
    # by the agent, then undone because they could not be replayed safely.
    rolled_back: list[PriorCall] = field(default_factory=list)
    # Video recordings the agent stopped before the resume point (video_stop
    # results), which the resumed episode makes viewable again.
    recordings: list[dict[str, Any]] = field(default_factory=list)
    # Recordings the interrupted run's agent started and never stopped: they
    # did not survive (by recording id, as the agent knows them).
    lost_recordings: list[str] = field(default_factory=list)
    # How the interrupted run's agent ended (its AgentRunResult status, or
    # the episode status when no agent result was written), and whether the
    # episode was scored all the same (a budget ran out before finish).
    source_status: str | None = None
    scored: bool = False
    # When the interrupted run itself resumed another: the budget it was
    # given, and the turns, steps and seconds already spent before it.
    granted: dict[str, Any] | None = None
    base_turns: int = 0
    base_steps: int = 0
    base_elapsed_seconds: float = 0.0

    @property
    def prior_steps(self) -> int:
        return len(self.calls)

    @property
    def prior_turns(self) -> int:
        return len(self.calls) + self.prior_invalid_turns

    @property
    def replay_actions(self) -> list[PriorCall]:
        return [call for call in self.calls if call.is_input and call.ok]

    def record(self) -> dict[str, Any]:
        return {
            "from_run_dir": str(self.source_run_dir),
            "from_run_id": self.source_run_id,
            "chain": self.chain,
            "prior_steps": self.prior_steps,
            "prior_turns": self.prior_turns,
            "prior_invalid_turns": self.prior_invalid_turns,
            "prior_elapsed_seconds": round(self.prior_elapsed_seconds, 3),
            "replayed_actions": len(self.replay_actions),
            "checkpoints": sum(1 for call in self.calls if call.is_checkpoint),
            "dropped_steps": self.dropped_steps,
            "truncated_reason": self.truncated_reason,
            "recordings": self.recordings,
            "source_status": self.source_status,
            "source_scored": self.scored,
            "calls": [
                {
                    "step": call.step,
                    "tool": call.tool,
                    "arguments": call.arguments,
                    "reason": call.reason,
                    "ok": call.ok,
                    "timestamp": call.timestamp,
                    "image_path": str(call.image_path) if call.image_path else None,
                    "screen_text": call.screen_text,
                }
                for call in self.calls
            ],
        }


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _trace_events(trace_path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _calls_from_record(record: dict[str, Any]) -> list[PriorCall]:
    return [
        PriorCall(
            step=int(call["step"]),
            tool=str(call["tool"]),
            arguments=dict(call.get("arguments") or {}),
            reason=str(call.get("reason") or ""),
            ok=bool(call.get("ok")),
            timestamp=float(call.get("timestamp") or 0.0),
            image_path=Path(call["image_path"]) if call.get("image_path") else None,
            screen_text=call.get("screen_text"),
        )
        for call in record.get("calls", [])
    ]


def _checkpoint_screens(run_dir: Path) -> dict[str, str]:
    """Screenshot path -> the grid recorded with it, when the run kept them."""
    screens: dict[str, str] = {}
    path = run_dir / "logs" / CHECKPOINT_SCREENS
    if not path.is_file():
        return screens
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("text"), str):
            screens[str(record.get("image_path"))] = record["text"]
    return screens


def load_resume_plan(run_dir: str | Path, *, task_id: str) -> ResumePlan:
    """Read an interrupted run (and the runs it resumed) into a replay plan."""
    run_dir = Path(run_dir).resolve()
    result = _read_json(run_dir / "logs" / "episode_result.json") or {}
    if result.get("task_id") not in (None, task_id):
        raise ResumeError(
            f"{run_dir} is a run of {result.get('task_id')!r}, not {task_id!r}"
        )
    agent = result.get("agent") if isinstance(result.get("agent"), dict) else {}
    source_status = agent.get("status") or result.get("status")
    scored = result.get("status") == "evaluated"
    if scored and (agent.get("finish_called") or source_status not in BUDGET_EXHAUSTED_STATUSES):
        raise ResumeError(
            f"{run_dir} already has a verdict (reward {result.get('reward')}); "
            "only a run that ended without finish can be resumed"
        )
    trace_path = run_dir / "agent" / "result" / "agent_trace.jsonl"
    if not trace_path.is_file():
        raise ResumeError(f"{run_dir} has no agent trace to resume from")

    calls: list[PriorCall] = []
    chain: list[str] = []
    elapsed = 0.0
    granted: dict[str, Any] | None = None
    earlier = _read_json(run_dir / "traj" / RESUME_RECORD)
    if earlier is not None:
        # This run itself resumed another: everything that was replayed into
        # it comes first, in its original order.
        calls = _calls_from_record(earlier)
        chain = list(earlier.get("chain") or [])
        elapsed = float(earlier.get("prior_elapsed_seconds") or 0.0)
        invalid_turns = int(earlier.get("prior_invalid_turns") or 0)
        recordings = list(earlier.get("recordings") or [])
        if isinstance(earlier.get("budget"), dict):
            granted = dict(earlier["budget"])
    else:
        invalid_turns = 0
        recordings = []
    base_turns, base_steps, base_elapsed = len(calls) + invalid_turns, len(calls), elapsed
    chain.append(run_dir.name)
    screens = _checkpoint_screens(run_dir)

    events = _trace_events(trace_path)
    if scored and any(
        event.get("event") == "tool_call" and event.get("tool") == "finish" and event.get("ok")
        for event in events
    ):
        raise ResumeError(
            f"{run_dir} already has a verdict (reward {result.get('reward')}) and "
            "its agent called finish; only a run that ended without finish can be resumed"
        )
    started = next(
        (float(event["timestamp"]) for event in events if "timestamp" in event),
        None,
    )
    own: list[PriorCall] = []
    ambiguous = False
    for event in events:
        if event.get("event") != "tool_call":
            continue
        result_payload = event.get("result") or {}
        image = result_payload.get("image_path") if isinstance(result_payload, dict) else None
        own.append(
            PriorCall(
                step=len(calls) + len(own) + 1,
                tool=str(event.get("tool")),
                arguments=dict(event.get("arguments") or {}),
                reason=str(event.get("reason") or ""),
                ok=bool(event.get("ok")),
                timestamp=float(event.get("timestamp") or 0.0),
                image_path=Path(image) if isinstance(image, str) else None,
                screen_text=screens.get(image) if isinstance(image, str) else None,
            )
        )
        if own[-1].is_input and not own[-1].ok:
            error_type = (
                result_payload.get("error_type") if isinstance(result_payload, dict) else None
            )
            if error_type not in REJECTED_ERROR_TYPES:
                ambiguous = True
                break

    truncated_reason = None
    cut = len(own)
    if ambiguous:
        failed = own[-1]
        truncated_reason = (
            f"step {failed.step} ({failed.tool}) failed with an unknown outcome"
        )
        cut = len(own) - 1
    # Fall back to the last screenshot at or before the cut: the resumed
    # state must be one the agent saw and the replay can be checked against.
    last_checkpoint = max(
        (index for index in range(cut) if own[index].is_checkpoint),
        default=None,
    )
    if last_checkpoint is None:
        if not calls:
            raise ResumeError(
                f"{run_dir} has no screenshot before the interruption to check "
                "a replay against"
            )
        kept: list[PriorCall] = []
    else:
        kept = own[: last_checkpoint + 1]
    dropped = len(own) - len(kept)
    if dropped and truncated_reason is None:
        truncated_reason = (
            f"{dropped} step(s) after the last screenshot cannot be checked"
        )
    if kept and started is not None:
        elapsed += max(0.0, kept[-1].timestamp - started)
    if cut:
        # A recording leaves the application as it was, so every one the
        # agent stopped before the interruption comes back, including one
        # stopped after the last screenshot.
        recordings += [
            {key: value for key, value in event["result"].items() if key != "message"}
            for event in events
            if event.get("event") == "tool_call"
            and event.get("tool") == "video_stop"
            and event.get("ok")
            and isinstance(event.get("result"), dict)
            and event["result"].get("recording_id")
            and event["result"].get("video_path")
            and float(event.get("timestamp") or 0.0) <= own[cut - 1].timestamp
        ]
    started_recordings: list[str] = []
    for event in events:
        result_payload = event.get("result")
        if event.get("event") != "tool_call" or not event.get("ok") or not isinstance(result_payload, dict):
            continue
        recording = result_payload.get("recording_id")
        if not recording:
            continue
        if event.get("tool") == "video_start":
            started_recordings.append(str(recording))
        elif event.get("tool") == "video_stop" and str(recording) in started_recordings:
            started_recordings.remove(str(recording))
    if kept:
        invalid_turns += sum(
            1
            for event in events
            if event.get("event") == "invalid_decision"
            and float(event.get("timestamp") or 0.0) <= kept[-1].timestamp
        )

    return ResumePlan(
        source_run_dir=run_dir,
        source_run_id=run_dir.name,
        chain=chain,
        calls=calls + kept,
        prior_elapsed_seconds=elapsed,
        dropped_steps=dropped,
        prior_invalid_turns=invalid_turns,
        truncated_reason=truncated_reason,
        rolled_back=own[len(kept):],
        recordings=recordings,
        lost_recordings=started_recordings,
        source_status=source_status,
        scored=scored,
        granted=granted,
        base_turns=base_turns,
        base_steps=base_steps,
        base_elapsed_seconds=base_elapsed,
    )


@dataclass(frozen=True)
class ResumeBudget:
    """What a resumed agent is given; 0 (None for actions) means no limit."""

    max_turns: int
    max_steps: int
    timeout_seconds: int
    # The tool session's whole input-action budget: the replayed actions
    # count against it again, so it is what they used plus what is left.
    max_actions: int | None
    # Values given for the resume, and whether any gives more than remained.
    explicit: dict[str, int] = field(default_factory=dict)
    extended: bool = False

    def record(self) -> dict[str, Any]:
        return {
            "max_turns": self.max_turns,
            "max_steps": self.max_steps,
            "timeout_seconds": self.timeout_seconds,
            "max_actions": self.max_actions,
            "explicit": dict(self.explicit),
            "extended": self.extended,
        }


def resume_budget(
    plan: ResumePlan,
    *,
    max_turns: int,
    max_steps: int,
    timeout_seconds: int,
    max_actions: int | None,
    explicit: dict[str, int] | None = None,
) -> ResumeBudget:
    """The resumed agent's budget: what the interrupted run had left.

    The limits passed are the episode's own (0 or None: no limit). A run that
    itself resumed another had the budget its resume recorded instead, and
    only its own spending counts against that. ``explicit`` replaces any of
    them for this resume (BUDGET_KEYS; 0 lifts the limit). One the
    interrupted run used up -- the turns of a run that ended on max_turns,
    the time of one that timed out -- must be given there, or the resume is
    refused: the interrupted run was scored, and how much more it gets is a
    decision, not a default.
    """
    explicit = {key: int(value) for key, value in (explicit or {}).items() if value is not None}
    unknown = set(explicit) - set(BUDGET_KEYS)
    if unknown:
        raise ValueError(f"unknown resume budget(s): {sorted(unknown)}")
    if any(value < 0 for value in explicit.values()):
        raise ValueError("a resume budget cannot be negative")
    granted = plan.granted or {}
    missing: list[str] = []
    extended = False

    def left(key: str, total: Any, spent_in_chain: float, spent_before: float) -> tuple[Any, float]:
        if key in granted:
            return granted[key], spent_in_chain - spent_before
        return total, spent_in_chain

    def decide(key: str, limit: int, spent: float, status: str, floor: int) -> int:
        nonlocal extended
        remaining = limit - spent
        exhausted = bool(limit) and (remaining <= 0 or plan.source_status == status)
        if key in explicit:
            value = explicit[key]
            if exhausted or not limit or value == 0 or value > remaining:
                extended = True
            return value
        if exhausted:
            missing.append(key)
            return 0
        return max(floor, int(remaining)) if limit else 0

    limit, spent = left("max_turns", max_turns, plan.prior_turns, plan.base_turns)
    turns = decide("max_turns", int(limit or 0), spent, "max_turns", 1)
    limit, spent = left("max_steps", max_steps, plan.prior_steps, plan.base_steps)
    steps = decide("max_steps", int(limit or 0), spent, "max_steps", 1)
    limit, spent = left(
        "timeout_seconds", timeout_seconds, plan.prior_elapsed_seconds, plan.base_elapsed_seconds
    )
    seconds = decide("timeout_seconds", int(limit or 0), spent, "timeout", MIN_RESUME_SECONDS)

    # The tool session counts every replayed input action again, the whole
    # chain's, so its budget is a total over the chain.
    replayed = sum(1 for call in plan.replay_actions if call.tool in ACTION_TOOLS)
    action_limit = granted["max_actions"] if "max_actions" in granted else max_actions
    if "max_actions" in explicit:
        actions = replayed + explicit["max_actions"] if explicit["max_actions"] else None
        if action_limit is None or actions is None or actions > action_limit:
            extended = True
    elif action_limit is not None and action_limit - replayed <= 0:
        missing.append("max_actions")
        actions = None
    else:
        actions = action_limit

    if missing:
        flags = ", ".join(BUDGET_FLAGS[key] for key in missing)
        raise ResumeError(
            f"{plan.source_run_dir} ended without finish having used up its "
            f"{', '.join(missing)} (agent status {plan.source_status!r}); a resume "
            f"must give the new agent that budget explicitly: {flags}"
        )
    return ResumeBudget(
        max_turns=turns,
        max_steps=steps,
        timeout_seconds=seconds,
        max_actions=actions,
        explicit=explicit,
        extended=extended,
    )


def screen_difference(current: Image.Image, reference: Image.Image) -> int:
    """Number of BLOCK-pixel tiles that differ; every tile when sizes differ."""
    width, height = reference.size
    tiles = -(-width // BLOCK) * -(-height // BLOCK)
    if current.size != reference.size:
        return tiles
    a = np.asarray(current.convert("RGB"), dtype=np.int16)
    b = np.asarray(reference.convert("RGB"), dtype=np.int16)
    changed = (np.abs(a - b).max(axis=2) > PIXEL_THRESHOLD).astype(np.int32)
    padded = np.zeros(
        (-(-height // BLOCK) * BLOCK, -(-width // BLOCK) * BLOCK), dtype=np.int32
    )
    padded[:height, :width] = changed
    per_tile = padded.reshape(
        padded.shape[0] // BLOCK, BLOCK, padded.shape[1] // BLOCK, BLOCK
    ).sum(axis=(1, 3))
    return int((per_tile >= BLOCK_PIXELS).sum())


@dataclass
class ReplayReport:
    actions: int = 0
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    duration_seconds: float = 0.0

    def record(self) -> dict[str, Any]:
        return {
            "actions": self.actions,
            "checkpoints_checked": len(self.checkpoints),
            "checkpoints_matched": sum(1 for c in self.checkpoints if c["matched"]),
            "final_differing_tiles": (
                self.checkpoints[-1]["differing_tiles"] if self.checkpoints else None
            ),
            "duration_seconds": round(self.duration_seconds, 3),
            "checkpoint_details": self.checkpoints,
        }


ToolCaller = Callable[[str, dict[str, Any]], dict[str, Any]]
Capture = Callable[[], Image.Image]


def replay_plan(
    plan: ResumePlan,
    *,
    call_tool: ToolCaller,
    capture: Capture,
    tolerance: int = DEFAULT_TOLERANCE,
    intermediate_timeout: float = INTERMEDIATE_TIMEOUT_SECONDS,
    final_timeout: float = FINAL_TIMEOUT_SECONDS,
    poll_seconds: float = POLL_SECONDS,
    max_input_gap: float = MAX_INPUT_GAP_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    capture_text: Callable[[], str] | None = None,
) -> ReplayReport:
    """Send the plan's inputs again, held to its screenshots.

    With ``capture_text`` a checkpoint whose grid the run recorded is held to
    that grid, character for character, instead of to the screenshot's
    pixels; one without falls back to the pixels.
    """
    report = ReplayReport()
    started = now()
    checkpoints = [index for index, call in enumerate(plan.calls) if call.is_checkpoint]
    final_index = checkpoints[-1] if checkpoints else None
    # The first checkpoint is held as strictly as the last: a screen laid out
    # differently from the start will never converge, so the attempt ends
    # before the whole replay is spent on it.
    strict = {checkpoints[0], final_index} if checkpoints else set()
    previous_input: PriorCall | None = None
    checked_since_input = True

    for index, call in enumerate(plan.calls):
        if call.is_input and call.ok:
            if previous_input is not None and not checked_since_input:
                gap = call.timestamp - previous_input.timestamp
                if gap > 0:
                    sleep(min(gap, max_input_gap))
            arguments = dict(call.arguments)
            if arguments.get(PIXEL_CAPTURE_ARGUMENT) is not None:
                # (A cell-addressed click names no screenshot and is sent as is.)
                # A pixel-addressed click names the screenshot it was aimed
                # at, and the session refuses any but its latest one. The
                # replay's numbering differs from the agent's, so it takes
                # its own screenshot of the screen it just checked and aims
                # at that instead.
                shot = call_tool(CHECKPOINT_TOOL, {})
                if not shot.get("ok") or "capture_index" not in shot:
                    raise ResumeDiverged(
                        f"replaying step {call.step} ({call.tool}) needs a "
                        f"screenshot first, which failed: {shot.get('error', shot)}"
                    )
                arguments[PIXEL_CAPTURE_ARGUMENT] = shot["capture_index"]
            result = call_tool(call.tool, arguments)
            if not result.get("ok"):
                raise ResumeDiverged(
                    f"replaying step {call.step} ({call.tool}) failed: "
                    f"{result.get('error', result)}"
                )
            report.actions += 1
            previous_input = call
            checked_since_input = False
            continue
        if not call.is_checkpoint:
            continue
        assert call.image_path is not None
        is_final = index == final_index
        is_strict = index in strict
        by_text = capture_text is not None and call.screen_text is not None
        if by_text:
            # Cells are matched over the whole wait, not in one sample: an
            # animation that only cycles a cell's glyph (brogue's water
            # between "~" and blank) shows the expected one sooner or later,
            # while a cell whose content really differs never does.
            pending = _TextCells((call.screen_text or "").split("\n"))

            def measure() -> int:
                assert capture_text is not None
                return pending.observe(capture_text().split("\n"))

            allowed = 0
        else:
            if not call.image_path.is_file():
                if is_strict:
                    raise ResumeDiverged(
                        f"the checkpoint screenshot {call.image_path} is missing"
                    )
                continue
            with Image.open(call.image_path) as opened:
                reference = opened.convert("RGB")

            def measure() -> int:
                return screen_difference(capture(), reference)

            allowed = tolerance
        deadline = now() + (final_timeout if is_strict else intermediate_timeout)
        waited_from = now()
        while True:
            difference = measure()
            if difference <= allowed or now() >= deadline:
                break
            sleep(poll_seconds)
        matched = difference <= allowed
        report.checkpoints.append(
            {
                "step": call.step,
                "compared": "text" if by_text else "pixels",
                ("differing_rows" if by_text else "differing_tiles"): difference,
                "matched": matched,
                "waited_seconds": round(now() - waited_from, 3),
                "final": is_final,
            }
        )
        checked_since_input = True
        if is_strict and not matched:
            report.duration_seconds = now() - started
            what = (
                f"{difference} row(s) of the terminal's text"
                if by_text
                else f"{difference} {BLOCK}x{BLOCK}-pixel tile(s) (tolerance {tolerance})"
            )
            raise ResumeDiverged(
                f"after replaying to step {call.step} the screen differs from the "
                f"agent's screenshot in {what}; the task's state is not a pure "
                "function of its inputs, an input was lost, or the application "
                "laid its screen out differently"
            )
    report.duration_seconds = now() - started
    return report


class _TextCells:
    """The expected grid's cells not yet seen in any sample."""

    def __init__(self, expected: list[str]) -> None:
        self.expected = [row.rstrip() for row in expected]
        width = max((len(row) for row in self.expected), default=0)
        self.pending = {
            (y, x)
            for y, row in enumerate(self.expected)
            for x in range(max(width, len(row)))
        }
        self.width = width

    def observe(self, sample: list[str]) -> int:
        """Mark the cells this sample shows as expected; rows still pending."""
        for y, x in list(self.pending):
            want = self.expected[y][x] if x < len(self.expected[y]) else " "
            row = sample[y].rstrip() if y < len(sample) else ""
            have = row[x] if x < len(row) else " "
            if have == want:
                self.pending.discard((y, x))
        # A sample with content where the expected grid has no row at all
        # can never match.
        extra = sum(1 for row in sample[len(self.expected):] if row.strip())
        return len({y for y, _ in self.pending}) + extra


# What a resumed agent is told is kept to what it needs to go on correctly,
# and is the same whatever stopped the episode (an infrastructure failure, a
# provider limit, a budget that ran out): no reason, no account of how the
# terminal was restored, no budget (the agent's prompt never states one
# either). It learns only what differs from what it remembers -- input
# actions that did not take effect, a fresh start, a recording no longer
# running -- and that it should look before acting, since the result of its
# last call may never have reached it.
CONTINUE_SENTENCE = "Continue the task from where you left off."
FRESH_START_SENTENCE = (
    "The application has started again from its beginning: whatever it shows "
    "before your first input plays again."
)
OBSERVE_SENTENCE = "Take a fresh observation before your next input."


def _closing_lines(plan: ResumePlan) -> list[str]:
    lines = []
    if plan.lost_recordings:
        lines += [
            "",
            "The video recording(s) you started and had not stopped "
            f"({', '.join(plan.lost_recordings)}) are no longer running.",
        ]
    return lines + ["", OBSERVE_SENTENCE]


def _call_arguments(call: PriorCall) -> str:
    arguments = json.dumps(call.arguments, ensure_ascii=False)
    return arguments if len(arguments) <= 300 else arguments[:297] + "..."


def memory_resume_note(
    plan: ResumePlan,
    *,
    remaining_turns: int | None,
    remaining_seconds: int | None,
    fresh_start: bool = False,
) -> str:
    """The next message of a resumed agent that kept its conversation.

    The budgets are accepted so callers pass them in one place; they are
    never shown to the agent.
    """
    del remaining_turns, remaining_seconds
    lines = [CONTINUE_SENTENCE]
    inputs = [call for call in plan.rolled_back if call.is_input]
    if fresh_start:
        lines += ["", FRESH_START_SENTENCE]
    elif inputs:
        lines += [
            "",
            "These input actions of yours did not take effect; the terminal is "
            "as it was before them:",
        ]
        lines += [f"- {call.tool} {_call_arguments(call)}" for call in inputs]
    lines += _closing_lines(plan)
    return "\n".join(lines) + "\n"


def resume_note(
    plan: ResumePlan,
    *,
    remaining_turns: int | None,
    remaining_seconds: int | None,
    fresh_start: bool = False,
) -> str:
    """The first message of a resumed agent whose conversation was not saved:
    the task goes on, and its own earlier calls with the reasons it gave."""
    del remaining_turns, remaining_seconds
    lines = [
        CONTINUE_SENTENCE + " Your earlier conversation is not available. These "
        "were your tool calls so far, with the reasons you gave:",
        "",
    ]
    entries = []
    for call in plan.calls:
        reason = call.reason.strip().replace("\n", " ")
        if len(reason) > 300:
            reason = reason[:297] + "..."
        status = "" if call.ok else " [failed]"
        entries.append(f"{call.step}. {call.tool} {_call_arguments(call)}{status} - {reason}")
    omitted = max(0, len(entries) - MAX_NOTE_CALLS)
    budget = MAX_NOTE_BYTES - 2000
    while omitted < len(entries) and sum(len(e.encode()) + 1 for e in entries[omitted:]) > budget:
        omitted += max(1, (len(entries) - omitted) // 20)
    if omitted:
        lines.append(f"(steps 1-{plan.calls[omitted - 1].step} omitted)")
    lines += entries[omitted:]
    lines += [
        "",
        FRESH_START_SENTENCE if fresh_start else "The terminal is as it was after the last of them.",
    ]
    lines += _closing_lines(plan)
    return "\n".join(lines) + "\n"
