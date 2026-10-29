from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ServerModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ToolRequest(ServerModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class HealthResponse(ServerModel):
    ok: bool
    task_id: str
    finished: bool


class AgentStateResponse(ServerModel):
    ok: bool
    task_id: str
    run_id: str
    finished: bool
    num_agent_observations: int
    action_count: int = 0
    max_actions: int | None = None
    remaining_actions: int | None = None


class AdminStateResponse(AgentStateResponse):
    evaluation_status: str
    result_available: bool
    output_dir: str
    logs_dir: str
    traj_dir: str
    trajectory_path: str
    tool_log_path: str
    agent_observations_path: str


class ServiceError(ServerModel):
    ok: Literal[False] = False
    error_type: str
    error: str
    validation_errors: list[dict[str, Any]] = Field(default_factory=list)
