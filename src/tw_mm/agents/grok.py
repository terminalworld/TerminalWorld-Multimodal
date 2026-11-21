"""Host-side adapter for Grok Build CLI (``grok``).

Structurally identical to :class:`~tw_mm.agents.kimi.KimiAdapter`: the
vendor's own agent harness runs inside a read-only, capability-dropped
container that can reach the episode only through the MM tool server. The
in-container runtime keeps one ``grok agent stdio`` process per episode and
speaks the Agent Client Protocol to it (see :mod:`tw_mm_agent.grok_runtime`).

The model is Grok 4.7 on Amazon Bedrock (``global.xai.grok-4.7`` or
``us.xai.grok-4.7``), authenticated with a Bedrock API key.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import docker

from tw_mm.agents.base import (
    SESSION_HOME_TMPFS_SIZE, AgentCapabilities, AgentRunResult, AgentRunSpec, session_mount,
)
from tw_mm_agent.grok_config import API_BACKENDS, BEDROCK_MODELS
from tw_mm_agent.grok_config import DEFAULT_MODEL as GROK_DEFAULT_MODEL


AGENT_UID = 10001
AGENT_GID = 10001
DEFAULT_MODEL = GROK_DEFAULT_MODEL
# Grok's home (config.toml, the agent profile, the session store with a copy
# of every image the model saw, its unified log) and HOME live in one tmpfs.
# The workspace is grok's working directory and stays empty. Nothing else is
# writable.
AGENT_TMPFS = {
    "/tmp": "rw,nosuid,nodev,size=1g,mode=1777",
    "/home/agent": (
        f"rw,nosuid,nodev,size={SESSION_HOME_TMPFS_SIZE},uid={AGENT_UID},gid={AGENT_GID},mode=0700"
    ),
    "/workspace": (
        f"rw,nosuid,nodev,size=16m,uid={AGENT_UID},gid={AGENT_GID},mode=0700"
    ),
}


def _source_digest(repository_root: Path) -> str:
    digest = hashlib.sha256()
    inputs = [
        repository_root / "agent_runtime" / "grok" / "Dockerfile",
        repository_root / "agent_runtime" / "grok" / "build_check.py",
        repository_root / "agent_runtime" / "grok" / "pyproject.toml",
        repository_root / "agent_runtime" / "grok" / "requirements.txt",
        repository_root / "src" / "tw_mm" / "__init__.py",
        repository_root / "src" / "tw_mm" / "client" / "__init__.py",
        repository_root / "src" / "tw_mm" / "client" / "http_client.py",
        repository_root / "src" / "tw_mm" / "cli" / "tool_cli.py",
        repository_root / "src" / "tw_mm" / "keystrokes.py",
        repository_root / "src" / "tw_mm" / "tools" / "limits.py",
        repository_root / "src" / "tw_mm" / "tools" / "models.py",
        repository_root / "src" / "tw_mm" / "tools" / "schemas.py",
    ]
    inputs.extend(sorted((repository_root / "src" / "tw_mm_agent").glob("*.py")))
    for path in inputs:
        digest.update(str(path.relative_to(repository_root)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class GrokAgentImageBuilder:
    """Build the minimal Grok Build runtime without controller code."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-grok-agent:latest",
    ) -> None:
        self.client = client or docker.from_env()
        self.repository_root = (
            Path(repository_root)
            if repository_root is not None
            else Path(__file__).resolve().parents[3]
        )
        self.image_name = image_name

    def ensure(self, *, rebuild: bool = False) -> str:
        source_digest = _source_digest(self.repository_root)
        should_build = rebuild
        try:
            image = self.client.images.get(self.image_name)
            labels = image.attrs.get("Config", {}).get("Labels", {}) or {}
            should_build = (
                should_build
                or labels.get("org.terminalworld-mm.source-digest") != source_digest
            )
        except docker.errors.ImageNotFound:
            should_build = True

        if should_build:
            self.client.images.build(
                path=str(self.repository_root),
                dockerfile="agent_runtime/grok/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest},
                labels={
                    "org.terminalworld-mm.role": "agent",
                    "org.terminalworld-mm.provider": "grok",
                    "org.terminalworld-mm.source-digest": source_digest,
                },
                rm=True,
                forcerm=True,
            )
        return self.image_name

    def remove(self) -> None:
        try:
            self.client.images.remove(self.image_name, force=True)
        except docker.errors.ImageNotFound:
            pass


class GrokAdapter:
    """Launch the Grok Build runtime in a restricted container."""

    provider = "grok"
    # The runtime continues a saved session (tw_mm.orchestration.resume).
    supports_resume = True
    capabilities = AgentCapabilities(
        native_video=False,
        frame_sequence=True,
        video_delivery_mode="frames",
    )
    api_key_variable = "AWS_BEARER_TOKEN_BEDROCK"
    base_url_variable = "TW_MM_GROK_BEDROCK_BASE_URL"

    def __init__(
        self,
        *,
        api_key: str,
        model: str | None = None,
        base_url: str | None = None,
        effort: str | None = None,
        api_backend: str | None = None,
        max_request_bytes: int | None = None,
        turn_timeout_seconds: int | None = None,
        client: Any | None = None,
        image_builder: GrokAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        # The 4 GiB home tmpfs is charged to the container's memory, so the
        # limit is the Kimi container's 4 GiB plus the larger tmpfs.
        memory_limit: str = "8g",
        pids_limit: int = 512,
    ) -> None:
        # Resolved here rather than in the container so the run directory and
        # the batch ledger name the model that actually ran.
        self.model = model or DEFAULT_MODEL
        info = BEDROCK_MODELS.get(self.model)
        if info is None:
            raise ValueError(
                f"Unknown Grok model {self.model!r}; known: {', '.join(sorted(BEDROCK_MODELS))}"
            )
        if not api_key:
            raise ValueError("A non-empty Bedrock API key is required")
        self.api_key = api_key
        if base_url:
            parsed = urlparse(base_url)
            if parsed.scheme != "https" or not parsed.netloc:
                # A stray .env comment ("KEY=   # note") arrives as the value.
                raise ValueError(
                    f"{self.base_url_variable} must be an https URL, got {base_url!r}"
                )
        self.base_url = base_url or None
        if effort and effort not in info.efforts:
            raise ValueError(f"effort must be one of {list(info.efforts)}, got {effort!r}")
        self.effort = effort or None
        if api_backend and api_backend not in API_BACKENDS:
            raise ValueError(f"api_backend must be one of {list(API_BACKENDS)}, got {api_backend!r}")
        self.api_backend = api_backend or None
        if max_request_bytes is not None and max_request_bytes <= 0:
            raise ValueError("max_request_bytes must be positive")
        self.max_request_bytes = max_request_bytes
        if turn_timeout_seconds is not None and turn_timeout_seconds <= 0:
            raise ValueError("turn_timeout_seconds must be positive")
        self.turn_timeout_seconds = turn_timeout_seconds
        self.client = client or docker.from_env()
        self.image_builder = image_builder or GrokAgentImageBuilder(client=self.client)
        self.rebuild_image = rebuild_image
        self.remove_image_after_run = remove_image_after_run
        self.memory_limit = memory_limit
        self.pids_limit = pids_limit

    @staticmethod
    def _safe_name(task_id: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", task_id).strip("-.")
        return slug or "task"

    @staticmethod
    def _read_result(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Agent result must be a JSON object")
        return payload

    def run(self, spec: AgentRunSpec) -> AgentRunResult:
        image_name = self.image_builder.ensure(rebuild=self.rebuild_image)
        try:
            return self._run_with_image(spec, image_name)
        finally:
            if self.remove_image_after_run:
                self.image_builder.remove()

    def _run_with_image(self, spec: AgentRunSpec, image_name: str) -> AgentRunResult:
        agent_dir = spec.run_dir / "agent"
        config_dir = agent_dir / "config"
        result_dir = agent_dir / "result"
        config_dir.mkdir(parents=True, exist_ok=True)
        result_dir.mkdir(parents=True, exist_ok=True)
        result_dir.chmod(0o733)

        instruction_path = config_dir / "instruction.md"
        instruction_path.write_text(spec.instruction, encoding="utf-8")
        resume_path = config_dir / "resume.md"
        if spec.resume_note is not None:
            resume_path.write_text(spec.resume_note, encoding="utf-8")
        result_path = result_dir / "agent_result.json"
        stdout_path = agent_dir / "container.log"

        container_name = (
            f"tw-mm-grok-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        environment = {
            self.api_key_variable: self.api_key,
            "TW_MM_AGENT_TOKEN": spec.agent_token,
            "TW_MM_SERVER": spec.server_url,
            "TW_MM_TASK_ID": spec.task_id,
            "TW_MM_INSTRUCTION_FILE": "/run/tw-mm-config/instruction.md",
            "TW_MM_RESULT_FILE": "/run/tw-mm-result/agent_result.json",
            "TW_MM_MAX_TURNS": str(spec.max_turns),
            "TW_MM_MAX_STEPS": str(spec.max_steps),
            "TW_MM_VIDEO_DELIVERY": self.capabilities.video_delivery_mode,
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            "TW_MM_GROK_MODEL": self.model,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/home/agent",
            "GROK_HOME": "/home/agent/.grok",
        }
        if self.base_url:
            environment[self.base_url_variable] = self.base_url
        if self.effort:
            environment["TW_MM_GROK_EFFORT"] = self.effort
        if self.api_backend:
            environment["TW_MM_GROK_API_BACKEND"] = self.api_backend
        if self.max_request_bytes is not None:
            environment["TW_MM_GROK_MAX_REQUEST_BYTES"] = str(self.max_request_bytes)
        if self.turn_timeout_seconds is not None:
            environment["TW_MM_GROK_TURN_TIMEOUT"] = str(self.turn_timeout_seconds)
        if spec.resume_note is not None:
            environment["TW_MM_RESUME_FILE"] = "/run/tw-mm-config/resume.md"

        volumes: dict[str, dict[str, str]] = {
            str(config_dir.resolve()): {"bind": "/run/tw-mm-config", "mode": "ro"},
            str(result_dir.resolve()): {"bind": "/run/tw-mm-result", "mode": "rw"},
        }
        for artifact_dir in spec.artifact_dirs:
            resolved = artifact_dir.resolve()
            resolved.mkdir(parents=True, exist_ok=True)
            volumes[str(resolved)] = {"bind": str(resolved), "mode": "ro"}
        # Grok keeps its session in the home tmpfs for the session mirror.
        session_volumes, session_environment = session_mount(spec)
        volumes.update(session_volumes)
        environment.update(session_environment)

        started_at = time.time()
        try:
            container = self.client.containers.run(
                image_name,
                name=container_name,
                detach=True,
                environment=environment,
                volumes=volumes,
                extra_hosts={"host.docker.internal": "host-gateway"},
                read_only=True,
                tmpfs=dict(AGENT_TMPFS),
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                pids_limit=self.pids_limit,
                mem_limit=self.memory_limit,
            )
        except Exception:
            try:
                result_dir.chmod(0o700)
            except OSError:
                pass
            raise

        timed_out = False
        wait_error: str | None = None
        try:
            deadline = started_at + spec.timeout_seconds if spec.has_timeout else None
            while deadline is None or time.time() < deadline:
                container.reload()
                if container.status in {"exited", "dead"}:
                    break
                time.sleep(0.5)
            else:
                timed_out = True
                container.kill()

            try:
                stdout_path.write_bytes(container.logs(stdout=True, stderr=True))
            except Exception as exc:
                wait_error = f"Could not collect agent logs: {exc}"

            payload = self._read_result(result_path)
            finished_at = time.time()
            if timed_out:
                status = "timeout"
                error = f"Grok agent exceeded {spec.timeout_seconds} seconds"
            elif payload:
                status = str(payload.get("status", "failed"))
                error = payload.get("error")
            else:
                status = "failed"
                error = wait_error or "Agent container produced no result"

            if status not in {"completed", "max_turns", "max_steps", "timeout", "context_exhausted", "failed"}:
                status = "failed"
                error = f"Agent returned invalid status: {payload.get('status')}"

            metadata = dict(payload.get("metadata") or {})
            if "trace_path" in metadata:
                metadata["trace_path"] = str(result_dir / "agent_trace.jsonl")
            metadata["container_log_path"] = str(stdout_path)
            if wait_error:
                metadata["log_collection_error"] = wait_error

            return AgentRunResult(
                status=status,
                finish_called=bool(payload.get("finish_called", False)),
                steps=int(payload.get("steps", 0)),
                started_at=started_at,
                finished_at=finished_at,
                provider=self.provider,
                model=payload.get("model") or self.model,
                container_id=container.id,
                thread_id=payload.get("thread_id"),
                final_response=payload.get("final_response"),
                error=error,
                metadata=metadata,
            )
        finally:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass
            try:
                result_dir.chmod(0o700)
            except OSError:
                pass
