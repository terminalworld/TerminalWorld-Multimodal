from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class ActiveTool:
    name: str
    started_at: float


class ToolExecutionGate:
    """Allow at most one environment-facing tool call per session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active: ActiveTool | None = None

    def try_enter(self, tool_name: str) -> tuple[bool, ActiveTool | None]:
        if not self._lock.acquire(blocking=False):
            return False, self.snapshot()
        with self._state_lock:
            active = ActiveTool(name=tool_name, started_at=time.time())
            self._active = active
        return True, active

    def leave(self) -> None:
        with self._state_lock:
            self._active = None
        self._lock.release()

    def snapshot(self) -> ActiveTool | None:
        with self._state_lock:
            active = self._active
            if active is None:
                return None
            return ActiveTool(
                name=active.name,
                started_at=active.started_at,
            )
