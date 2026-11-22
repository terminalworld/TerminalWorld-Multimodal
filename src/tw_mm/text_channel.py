"""Rendered text-grid observation channel fed by the xterm PTY byte stream.

Inside the visual container xterm does not run the task's launch command
directly. It runs ``tw-visual-launch.sh``, which wraps the command in
util-linux ``script`` so that every byte the application writes to its PTY is
copied into ``/tmp/tw_mm/pty.log`` while xterm renders it. This module
streams that log into a pyte-based :class:`~tw_mm.screen.TerminalScreen` on
the controller, giving a character grid with styles that describes the same
terminal, at the same moment, as the screenshot channel.

By default the channel is pull-based: :meth:`sync` fetches only the bytes
appended since the previous pull. That leaves the emulator to parse everything
the application drew since the last observation on the observation's own
clock -- for a full-screen game hundreds of kilobytes, a second or more per
observation. An episode that observes the grid therefore calls
:meth:`start_follow`, which streams the log continuously (one long-lived
``tail -F`` exec) into the emulator on a background thread; an observation then
only confirms the follower has consumed every byte written so far. Nothing here
is exposed to the agent directly; the tool layer decides which renderings
(plain text, numbered grid, styled grid, JSON) it returns.
"""

from __future__ import annotations

import codecs
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from tw_mm.screen import (
    TerminalScreen,
    visible_markup,
    visible_styled_grid,
    visible_text,
)
from tw_mm.screen_models import ScreenState, dump_model

CONTAINER_TMP_DIR = "/tmp/tw_mm"
PTY_LOG_PATH = f"{CONTAINER_TMP_DIR}/pty.log"
PTY_SIZE_PATH = f"{CONTAINER_TMP_DIR}/pty.size"
PTY_EXIT_PATH = f"{CONTAINER_TMP_DIR}/pty.exit"

_SCRIPT_HEADER_PREFIX = b"Script started on"
_SIZE_PATTERN = re.compile(rb"^\s*(\d+)\s+(\d+)\s*$")

# What one read of the PTY tee log is allowed to take. The default matches the
# executor's own and is sized for the small incremental pulls a text episode
# makes. A pixel-only episode never pulls while it runs, so the controller's
# read at finish carries the entire log at once; that one is allowed extra
# time in proportion to its size, up to a ceiling, so a slow read degrades
# instead of failing the whole episode in evaluation.
_READ_TIMEOUT_SECONDS = 10.0
_BULK_READ_BYTES = 8 * 1024 * 1024
_READ_TIMEOUT_CEILING_SECONDS = 120.0

# How long an observation waits for the follower to consume the bytes the log
# held when the observation began. The follower normally trails the writer by
# milliseconds; this only bounds the wait if the controller is starved of CPU.
_FOLLOW_CATCH_UP_SECONDS = 2.0
# A size probe also reads the exit file, so process_state() can answer from it
# instead of paying its own exec right after a capture.
_PROBE_FRESH_SECONDS = 0.5
_FOLLOW_POLL_SECONDS = "0.02"

CaptureMode = Literal["immediate", "delay", "quiet", "quiet_or_timeout"]
GridFormat = Literal["plain", "grid", "styled-grid", "markup", "json"]
GRID_FORMATS: tuple[str, ...] = ("plain", "grid", "styled-grid", "markup", "json")


class BytesExecutor(Protocol):
    """The one container capability the channel needs: run argv, get bytes."""

    def exec_bytes(self, argv: list[str], timeout: float = 10.0) -> tuple[int, bytes]:
        ...


class ClosableStream(Protocol):
    """An exec's stdout as it is produced; what ``exec_stream`` returns."""

    def __iter__(self) -> Any:
        ...

    def close(self) -> None:
        ...


@dataclass(frozen=True)
class CapturePolicy:
    """When to take an observation after the terminal has been touched.

    ``quiet_or_timeout`` is the general default because animated TUIs never go
    idle: wait until no new bytes arrive for ``quiet_ms``, but give up after
    ``timeout_ms`` and capture whatever is on screen.
    """

    mode: CaptureMode = "quiet_or_timeout"
    delay_ms: int = 100
    quiet_ms: int = 200
    timeout_ms: int = 2500

    def __post_init__(self) -> None:
        if self.mode not in ("immediate", "delay", "quiet", "quiet_or_timeout"):
            raise ValueError(f"Unsupported capture mode: {self.mode}")
        if self.delay_ms < 0:
            raise ValueError("delay_ms cannot be negative")
        if self.quiet_ms <= 0 or self.timeout_ms <= 0:
            raise ValueError("quiet_ms and timeout_ms must be positive")


@dataclass(frozen=True)
class SettleResult:
    mode: str
    settled: bool
    waited_ms: int
    bytes_seen: int


def render_grid(state: ScreenState, fmt: str) -> str | dict[str, Any]:
    if fmt == "plain":
        return visible_text(state)
    if fmt == "grid":
        row_width = max(2, len(str(state.rows - 1)))
        return "\n".join(
            f"{index:0{row_width}d}|{row.text.rstrip()}"
            for index, row in enumerate(state.grid)
        )
    if fmt == "styled-grid":
        return visible_styled_grid(state)
    if fmt == "markup":
        return visible_markup(state)
    if fmt == "json":
        return dump_model(state)
    raise ValueError(
        f"Unsupported grid format: {fmt!r}. Choose one of {', '.join(GRID_FORMATS)}."
    )


class TextChannel:
    """Stream the tee'd PTY bytes of one episode into a terminal emulator."""

    def __init__(
        self,
        executor: BytesExecutor,
        *,
        columns: int,
        rows: int,
        log_path: str = PTY_LOG_PATH,
        size_path: str = PTY_SIZE_PATH,
        exit_path: str = PTY_EXIT_PATH,
        poll_interval_ms: int = 50,
    ) -> None:
        if columns <= 0 or rows <= 0:
            raise ValueError("terminal geometry must be positive")
        if poll_interval_ms <= 0:
            raise ValueError("poll_interval_ms must be positive")
        self.executor = executor
        self.log_path = log_path
        self.size_path = size_path
        self.exit_path = exit_path
        self.poll_interval_ms = poll_interval_ms
        self.requested_columns = columns
        self.requested_rows = rows
        self.screen = TerminalScreen(columns, rows)
        self.offset = 0
        self.bytes_total = 0
        self.event_index = 0
        self.started_at = time.monotonic()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._header_handled = False
        self._size_confirmed = False
        self._measured_size: tuple[int, int] | None = None
        self._exit_code: int | None = None
        # Follow mode. The lock guards the emulator and the offset, which the
        # follower thread advances while tool calls read them.
        self._lock = threading.Condition(threading.RLock())
        self._follower: threading.Thread | None = None
        self._follow_stream: ClosableStream | None = None
        self._follow_unavailable = False
        self._probed_running_at: float | None = None

    # ------------------------------------------------------------------
    # Container reads
    # ------------------------------------------------------------------

    def _read_size(self) -> int | None:
        code, output = self.executor.exec_bytes(["stat", "-c", "%s", self.log_path])
        if code != 0:
            return None
        try:
            return int(output.strip() or b"0")
        except ValueError:
            return None

    def log_exists(self) -> bool:
        return self._read_size() is not None

    def _read_from(self, offset: int, pending: int | None = None) -> bytes:
        # A pixel-only episode never pulls the channel while it runs, so the
        # controller's read at finish is the first one and carries the whole
        # log -- tens of megabytes for an application that draws in Sixel. The
        # default ceiling is sized for the incremental reads a text episode
        # makes; give a bulk read time proportional to what it actually has to
        # move so a slow read degrades instead of failing the episode.
        timeout = _READ_TIMEOUT_SECONDS
        if pending and pending > _BULK_READ_BYTES:
            extra = pending / _BULK_READ_BYTES * _READ_TIMEOUT_SECONDS
            timeout = min(_READ_TIMEOUT_CEILING_SECONDS, timeout + extra)
        code, output = self.executor.exec_bytes(
            ["tail", "-c", f"+{offset + 1}", self.log_path], timeout=timeout
        )
        if code != 0:
            return b""
        return output

    def measured_size(self) -> tuple[int, int] | None:
        """``(columns, rows)`` as the wrapper measured them with ``stty size``.

        Reads only the few-byte size file, never the PTY log, so it is cheap
        at any point of an episode. None until the wrapper has written it.
        """
        if self._measured_size is None:
            code, output = self.executor.exec_bytes(["cat", self.size_path])
            if code != 0:
                return None
            match = _SIZE_PATTERN.match(output)
            if match is None:
                return None
            rows, columns = int(match.group(1)), int(match.group(2))
            self._measured_size = (columns, rows)
        return self._measured_size

    def _confirm_size(self) -> None:
        """Adopt the geometry the wrapper measured with ``stty size``.

        xterm honors ``-geometry COLSxROWS`` exactly, so this normally matches
        the requested geometry; reading it keeps the emulator honest if a task
        image forces a different font or the window manager clamps the window.
        """
        size = self.measured_size()
        if size is None:
            return
        columns, rows = size
        if rows > 0 and columns > 0 and (
            columns != self.screen.screen.columns or rows != self.screen.screen.lines
        ):
            self.screen.resize(columns, rows)
        self._size_confirmed = True

    def _strip_header(self, data: bytes) -> bytes:
        """Drop util-linux ``script``'s one-line ``Script started on ...`` header."""
        if self._header_handled:
            return data
        if not data:
            return data
        self._header_handled = True
        if data.startswith(_SCRIPT_HEADER_PREFIX):
            newline = data.find(b"\n")
            if newline == -1:
                # Header not fully written yet: keep waiting for its newline.
                self._header_handled = False
                return b""
            return data[newline + 1 :]
        return data

    # ------------------------------------------------------------------
    # Emulator state
    # ------------------------------------------------------------------

    @property
    def columns(self) -> int:
        return self.screen.screen.columns

    @property
    def rows(self) -> int:
        return self.screen.screen.lines

    def sync(self) -> int:
        """Bring the emulator up to every byte written so far. Returns bytes consumed."""
        with self._lock:
            if self._follower is None:
                return self._pull()
        size = self._probe_size()
        if size is None:
            return 0
        deadline = time.monotonic() + _FOLLOW_CATCH_UP_SECONDS
        with self._lock:
            before = self.offset
            while self._follower is not None and self.offset < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._lock.wait(remaining)
            if self._follower is None:
                # The stream ended (container gone, exec failed); finish the
                # catch-up the pull way. Safe: nothing else feeds the emulator.
                self._pull()
            return self.offset - before

    def _pull(self) -> int:
        """Feed every byte appended since the last pull, read in one exec."""
        if not self._size_confirmed:
            self._confirm_size()
        size = self._read_size()
        if size is None or size <= self.offset:
            return 0
        chunk = self._read_from(self.offset, pending=size - self.offset)
        if not chunk:
            return 0
        consumed = len(chunk)
        self.offset += consumed
        self.bytes_total += consumed
        payload = self._strip_header(chunk)
        if not self._header_handled:
            # Header incomplete: rewind so the next sync re-reads it whole.
            self.offset -= consumed
            self.bytes_total -= consumed
            return 0
        if payload:
            self.screen.write(self._decoder.decode(payload))
            self.event_index += 1
        return consumed

    # ------------------------------------------------------------------
    # Follow mode
    # ------------------------------------------------------------------

    @property
    def following(self) -> bool:
        return self._follower is not None

    def start_follow(self) -> bool:
        """Stream the log into the emulator from now on. Returns whether it is.

        Catches up by one pull first, so the follower starts after the
        ``script`` header and at a known offset. Needs an executor with
        ``exec_stream``; without one, or if the stream cannot be opened, the
        channel stays pull-based and every call still works.
        """
        with self._lock:
            if self._follower is not None:
                return True
            open_stream = getattr(self.executor, "exec_stream", None)
            if open_stream is None or self._follow_unavailable:
                return False
            self._pull()
            if not self._header_handled:
                return False
            # tail -F gets no inotify events for the log in task containers
            # and falls back to polling, once a second by default -- the grid
            # would then trail the screen by up to a second. Poll every 20 ms.
            try:
                stream = open_stream(
                    [
                        "tail",
                        "-c",
                        f"+{self.offset + 1}",
                        "-F",
                        "-s",
                        _FOLLOW_POLL_SECONDS,
                        self.log_path,
                    ]
                )
            except Exception:
                self._follow_unavailable = True
                return False
            thread = threading.Thread(
                target=self._follow,
                args=(stream,),
                name="tw-mm-pty-follow",
                daemon=True,
            )
            self._follow_stream = stream
            self._follower = thread
            thread.start()
            return True

    def stop_follow(self) -> None:
        """Close the stream; the follower thread ends with it."""
        with self._lock:
            stream = self._follow_stream
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass

    def _follow(self, stream: Iterable[bytes]) -> None:
        try:
            for chunk in stream:
                if not chunk:
                    continue
                with self._lock:
                    self.offset += len(chunk)
                    self.bytes_total += len(chunk)
                    self.screen.write(self._decoder.decode(chunk))
                    self.event_index += 1
                    self._lock.notify_all()
        except Exception:
            pass
        finally:
            with self._lock:
                if self._follower is threading.current_thread():
                    self._follower = None
                    self._follow_stream = None
                self._lock.notify_all()

    def _probe_size(self) -> int | None:
        """Log size and, if the application exited, its code -- in one exec."""
        code, output = self.executor.exec_bytes(
            [
                "sh",
                "-c",
                'stat -c %s "$1" || exit 1; cat "$2" 2>/dev/null; exit 0',
                "sh",
                self.log_path,
                self.exit_path,
            ]
        )
        lines = output.split(b"\n", 1) if code == 0 else []
        try:
            size = int(lines[0].strip())
        except (IndexError, ValueError):
            return self._read_size()
        exit_text = lines[1].strip() if len(lines) > 1 else b""
        if exit_text:
            try:
                self._exit_code = int(exit_text)
            except ValueError:
                self._exit_code = -1
        else:
            self._probed_running_at = time.monotonic()
        return size

    def capture(self) -> ScreenState:
        self.sync()
        timestamp_ms = (time.monotonic() - self.started_at) * 1000
        with self._lock:
            return self.screen.capture(timestamp_ms, self.event_index)

    def snapshot(self) -> ScreenState:
        """The screen as the emulator holds it now, without a catch-up probe.

        For sampling at a fixed rate (grid recordings): the follower keeps the
        emulator within one poll of the log, so the size probe that
        :meth:`capture` pays per call would only slow the sampler down. A
        channel that is not following has no such guarantee and pulls first.
        """
        if self._follower is None:
            return self.capture()
        timestamp_ms = (time.monotonic() - self.started_at) * 1000
        with self._lock:
            return self.screen.capture(timestamp_ms, self.event_index)

    def process_state(self) -> tuple[str, int | None]:
        """Return ("running", None) or ("exited", code) for the launch command."""
        if self._exit_code is not None:
            return "exited", self._exit_code
        probed = self._probed_running_at
        if probed is not None and time.monotonic() - probed < _PROBE_FRESH_SECONDS:
            return "running", None
        code, output = self.executor.exec_bytes(["cat", self.exit_path])
        if code != 0:
            return "running", None
        try:
            self._exit_code = int(output.strip() or b"-1")
        except ValueError:
            self._exit_code = -1
        return "exited", self._exit_code

    # ------------------------------------------------------------------
    # Capture policy
    # ------------------------------------------------------------------

    def wait_for_quiet(self, quiet_ms: int, timeout_ms: int) -> SettleResult:
        """Block until no new bytes arrive for ``quiet_ms`` or ``timeout_ms`` passes."""
        started = time.monotonic()
        deadline = started + timeout_ms / 1000
        last_size = self._read_size() or 0
        last_change = time.monotonic()
        bytes_seen = 0
        while True:
            now = time.monotonic()
            if (now - last_change) * 1000 >= quiet_ms:
                return SettleResult(
                    mode="quiet",
                    settled=True,
                    waited_ms=int((now - started) * 1000),
                    bytes_seen=bytes_seen,
                )
            if now >= deadline:
                return SettleResult(
                    mode="quiet",
                    settled=False,
                    waited_ms=int((now - started) * 1000),
                    bytes_seen=bytes_seen,
                )
            time.sleep(self.poll_interval_ms / 1000)
            size = self._read_size() or last_size
            if size != last_size:
                bytes_seen += max(0, size - last_size)
                last_size = size
                last_change = time.monotonic()

    def settle(self, policy: CapturePolicy) -> SettleResult:
        if policy.mode == "immediate":
            return SettleResult(mode="immediate", settled=True, waited_ms=0, bytes_seen=0)
        if policy.mode == "delay":
            time.sleep(policy.delay_ms / 1000)
            return SettleResult(
                mode="delay", settled=True, waited_ms=policy.delay_ms, bytes_seen=0
            )
        result = self.wait_for_quiet(policy.quiet_ms, policy.timeout_ms)
        if policy.mode == "quiet" and not result.settled:
            raise TimeoutError(
                f"Terminal output did not go quiet within {policy.timeout_ms}ms"
            )
        return result

    # ------------------------------------------------------------------
    # Wait conditions (ported from the source suite)
    # ------------------------------------------------------------------

    def wait_for(
        self,
        *,
        mode: str,
        timeout_ms: int,
        duration_ms: int | None = None,
        idle_ms: int | None = None,
        value: str | None = None,
    ) -> tuple[ScreenState, bool]:
        """Wait for one visible or timing condition; returns (state, matched)."""
        if mode == "delay":
            time.sleep((duration_ms or 0) / 1000)
            return self.capture(), True
        if mode == "idle":
            result = self.wait_for_quiet(idle_ms or 1, timeout_ms)
            return self.capture(), result.settled

        baseline = self.capture()
        pattern = re.compile(value or "") if mode == "regex" else None
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            state = self.capture()
            text = visible_text(state, trim_right=False)
            if mode == "change":
                matched = state.hash != baseline.hash
            elif mode == "text":
                matched = (value or "") in text
            elif mode == "regex":
                matched = pattern is not None and pattern.search(text) is not None
            else:
                raise ValueError(f"Unsupported wait mode: {mode}")
            if matched:
                return state, True
            if time.monotonic() >= deadline:
                return state, False
            state_now, _ = self.process_state()
            if state_now == "exited":
                return state, False
            time.sleep(self.poll_interval_ms / 1000)
