from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from tw_mm.keystrokes import NUL_KEYSTROKE_ERROR
from tw_mm.tools.limits import (
    DEFAULT_TOOL_TIMEOUT_SECONDS,
    TOOL_SUBPROCESS_GRACE_SECONDS,
    timeout_for_tool,
)

from tw_mm_agent.protocol import AgentDecision


RunCommand = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class RestrictedCliExecutor:
    server_url: str
    timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    executable: str = "tw-mm"
    run_command: RunCommand = subprocess.run

    def _base_argv(self, timeout: float | None = None) -> list[str]:
        return [
            self.executable,
            "--server",
            self.server_url,
            "--timeout",
            str(self.timeout if timeout is None else timeout),
        ]

    def _argv(
        self,
        decision: AgentDecision,
        arguments: dict[str, Any],
        timeout: float,
    ) -> list[str]:
        tool = decision.tool
        argv = self._base_argv(timeout)

        if tool == "keystroke":
            return argv + [
                "keystroke",
                "--delay-ms",
                str(arguments["delay_ms"]),
                "--wait-after",
                str(arguments["wait_after"]),
                "--",
                arguments["keys"],
            ]
        if tool == "observe_grid":
            argv.extend(["observe-grid", "--format", str(arguments["format"])])
            if arguments.get("settle") is False:
                argv.append("--no-settle")
            return argv
        if tool == "wait":
            argv.extend(
                [
                    "wait",
                    str(arguments["mode"]),
                    "--timeout-ms",
                    str(arguments["timeout_ms"]),
                    "--format",
                    str(arguments["format"]),
                ]
            )
            if arguments.get("duration_ms") is not None:
                argv.extend(["--duration-ms", str(arguments["duration_ms"])])
            if arguments.get("idle_ms") is not None:
                argv.extend(["--idle-ms", str(arguments["idle_ms"])])
            if arguments.get("value") is not None:
                argv.extend(["--value", str(arguments["value"])])
            return argv
        if tool == "last_k_grids":
            return argv + ["last-k-grids", "--k", str(arguments["k"])]
        if tool == "grid_video_start":
            argv.extend(
                [
                    "grid-video-start",
                    "--fps",
                    str(arguments["fps"]),
                    "--max-seconds",
                    str(arguments["max_seconds"]),
                ]
            )
            if arguments["label"] is not None:
                argv.extend(["--label", arguments["label"]])
            return argv
        if tool == "grid_video_status":
            return argv + ["grid-video-status"]
        if tool == "grid_video_stop":
            argv.extend(["grid-video-stop", "--format", str(arguments["format"])])
            if arguments["frame_fps"] is not None:
                argv.extend(["--frame-fps", str(arguments["frame_fps"])])
            return argv
        if tool == "view_grid_video":
            argv.extend(
                [
                    "view-grid-video",
                    arguments["artifact_id"],
                    "--start-time",
                    str(arguments["start_time"]),
                    "--format",
                    str(arguments["format"]),
                ]
            )
            if arguments["end_time"] is not None:
                argv.extend(["--end-time", str(arguments["end_time"])])
            if arguments["frame_fps"] is not None:
                argv.extend(["--frame-fps", str(arguments["frame_fps"])])
            if arguments["label"] is not None:
                argv.extend(["--label", arguments["label"]])
            return argv
        if tool == "terminal_scroll":
            return argv + [
                "terminal-scroll",
                arguments["direction"],
                "--amount",
                str(arguments["amount"]),
                "--wait-after",
                str(arguments["wait_after"]),
            ]
        if tool == "mouse_click":
            argv.append("mouse-click")
            if arguments.get("column") is not None and arguments.get("row") is not None:
                argv.extend(["--cell", str(arguments["column"]), str(arguments["row"])])
            else:
                argv.extend(
                    [
                        str(arguments["x"]),
                        str(arguments["y"]),
                        "--capture-index",
                        str(arguments["based_on_capture_index"]),
                    ]
                )
            return argv + [
                "--button",
                arguments["button"],
                "--clicks",
                str(arguments["clicks"]),
                "--wait-after",
                str(arguments["wait_after"]),
            ]
        if tool == "mouse_drag" and arguments.get("start_column") is not None:
            return argv + [
                "mouse-drag",
                "--from-cell",
                str(arguments["start_column"]),
                str(arguments["start_row"]),
                "--to-cell",
                str(arguments["end_column"]),
                str(arguments["end_row"]),
                "--button",
                arguments["button"],
                "--duration-ms",
                str(arguments["duration_ms"]),
                "--steps",
                str(arguments["steps"]),
                "--wait-after",
                str(arguments["wait_after"]),
            ]
        if tool == "mouse_drag":
            return argv + [
                "mouse-drag",
                str(arguments["start_x"]),
                str(arguments["start_y"]),
                str(arguments["end_x"]),
                str(arguments["end_y"]),
                "--capture-index",
                str(arguments["based_on_capture_index"]),
                "--button",
                arguments["button"],
                "--duration-ms",
                str(arguments["duration_ms"]),
                "--steps",
                str(arguments["steps"]),
                "--wait-after",
                str(arguments["wait_after"]),
            ]
        if tool == "current_shot":
            return argv + ["current-shot"]
        if tool == "last_k_frames":
            return argv + ["last-k-frames", "--k", str(arguments["k"])]
        if tool == "view_image":
            argv.extend(["view-image", arguments["path"]])
            if arguments["label"] is not None:
                argv.extend(["--label", arguments["label"]])
            return argv
        if tool == "view_video":
            argv.append("view-video")
            if arguments["path"] is not None:
                argv.append(arguments["path"])
            if arguments["artifact_id"] is not None:
                argv.extend(["--artifact-id", arguments["artifact_id"]])
            argv.extend(["--start-time", str(arguments["start_time"])])
            if arguments["end_time"] is not None:
                argv.extend(["--end-time", str(arguments["end_time"])])
            if arguments["frame_fps"] is not None:
                argv.extend(["--frame-fps", str(arguments["frame_fps"])])
            if arguments["label"] is not None:
                argv.extend(["--label", arguments["label"]])
            return argv
        if tool == "video_start":
            argv.extend(
                [
                    "video-start",
                    "--fps",
                    str(arguments["fps"]),
                    "--max-seconds",
                    str(arguments["max_seconds"]),
                ]
            )
            if arguments["label"] is not None:
                argv.extend(["--label", arguments["label"]])
            return argv
        if tool == "video_status":
            return argv + ["video-status"]
        if tool == "video_stop":
            argv.append("video-stop")
            if arguments["frame_fps"] is not None:
                argv.extend(["--frame-fps", str(arguments["frame_fps"])])
            return argv
        if tool == "finish":
            return argv + ["finish"]
        raise ValueError(f"Tool is not exposed by the restricted CLI: {tool}")

    def _execute_argv(
        self,
        argv: list[str],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        request_timeout = self.timeout if timeout is None else timeout
        completed = self.run_command(
            argv,
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=request_timeout + TOOL_SUBPROCESS_GRACE_SECONDS,
            env=dict(os.environ),
        )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "Restricted CLI returned invalid JSON "
                f"(exit_code={completed.returncode}): {completed.stderr.strip()}"
            ) from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Restricted CLI returned non-object JSON")
        payload.setdefault("cli_exit_code", completed.returncode)
        return payload

    def health(self) -> dict[str, Any]:
        return self._execute_argv(self._base_argv() + ["health"])

    def tools(self) -> dict[str, Any]:
        return self._execute_argv(self._base_argv() + ["tools"])

    def execute(self, decision: AgentDecision) -> dict[str, Any]:
        # The runtimes validate decisions before reaching this executor. Keep
        # direct callers recoverable too, without attempting to spawn a CLI.
        keys = decision.arguments.get("keys")
        if decision.tool == "keystroke" and isinstance(keys, str) and "\x00" in keys:
            return {
                "ok": False,
                "tool": decision.tool,
                "error_type": "validation_error",
                "error": NUL_KEYSTROKE_ERROR,
            }
        arguments = decision.validated_arguments()
        timeout = timeout_for_tool(
            decision.tool,
            arguments,
            default=self.timeout,
        )
        return self._execute_argv(
            self._argv(decision, arguments, timeout),
            timeout=timeout,
        )
