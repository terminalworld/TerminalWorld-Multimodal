"""Host-side adapter for ZCode (``zcode``), Z.ai's agent harness for GLM.

Structurally identical to :class:`~tw_mm.agents.kimi.KimiAdapter`: the
vendor's own agent harness runs inside a read-only, capability-dropped
container that can reach the episode only through the MM tool server,
authenticated with a Z.ai (or BigModel) API key. The in-container runtime
runs ZCode's headless prompt mode once per turn on one persisted session
(see :mod:`tw_mm_agent.glm_runtime`). Z.ai publishes no Linux CLI build, so
the agent image builds ZCode from a pinned source commit, and with it the
resident host that keeps one ZCode process per episode.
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
    SESSION_HOME_TMPFS_SIZE,
    AgentCapabilities,
    AgentRunResult,
    AgentRunSpec,
    session_mount,
)
from tw_mm_agent.glm_config import (
    DEFAULT_MISTRAL_MODEL,
    ENDPOINTS,
    MISTRAL_ENDPOINT,
    ZAI_ENDPOINT,
    zcode_model_for,
)


AGENT_UID = 10001
AGENT_GID = 10001
DEFAULT_MODEL = "GLM-5.3-Flash"
# ZCode's data directory (config.json, the provider config, the SQLite
# session store, the node compile cache) is HOME, in one tmpfs. The workspace
# is zcode's working directory and holds only AGENTS.md and an empty .env.
# Nothing else is writable. The home is sized for the session mirror: ZCode
# keeps every attached image there as a data URL for the whole episode.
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
        repository_root / "agent_runtime" / "glm" / "Dockerfile",
        repository_root / "agent_runtime" / "glm" / "build_check.py",
        repository_root / "agent_runtime" / "glm" / "egress_guard.cjs",
        repository_root / "agent_runtime" / "glm" / "zcode_warm.ts",
        repository_root / "agent_runtime" / "glm" / "build_zcode_warm.mjs",
        repository_root / "agent_runtime" / "glm" / "pyproject.toml",
        repository_root / "agent_runtime" / "glm" / "requirements.txt",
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


class GlmAgentImageBuilder:
    """Build the minimal ZCode runtime without controller code."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-glm-agent:latest",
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
                dockerfile="agent_runtime/glm/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest},
                labels={
                    "org.terminalworld-mm.role": "agent",
                    "org.terminalworld-mm.provider": "glm",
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


class GlmAdapter:
    """Launch the ZCode runtime in a restricted container."""

    provider = "glm"
    # The runtime continues a saved session (tw_mm.orchestration.resume).
    supports_resume = True
    capabilities = AgentCapabilities(
        native_video=False,
        frame_sequence=True,
        video_delivery_mode="frames",
    )

    def __init__(
        self,
        *,
        api_key: str,
        model: str | None = None,
        base_url: str | None = None,
        effort: str | None = None,
        endpoint: str = ZAI_ENDPOINT,
        turn_timeout_seconds: int | None = None,
        transport: str = "warm",
        client: Any | None = None,
        image_builder: GlmAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        # The 4 GiB home tmpfs is charged to the container's memory, so the
        # limit is the former 4 GiB plus the larger tmpfs.
        memory_limit: str = "8g",
        pids_limit: int = 512,
    ) -> None:
        if endpoint not in ENDPOINTS:
            raise ValueError(f"endpoint must be one of {list(ENDPOINTS)}, got {endpoint!r}")
        self.endpoint = endpoint
        if not api_key:
            raise ValueError(
                "A non-empty Mistral API key is required" if endpoint == MISTRAL_ENDPOINT
                else "A non-empty Z.ai API key is required"
            )
        self.api_key = api_key
        # Resolved here rather than in the container so the run directory and
        # the batch ledger name the model that actually ran (on Mistral, by
        # Mistral's own id).
        self.model = model or (DEFAULT_MISTRAL_MODEL if endpoint == MISTRAL_ENDPOINT else DEFAULT_MODEL)
        zcode_model_for(endpoint, self.model)
        if base_url and endpoint == MISTRAL_ENDPOINT:
            raise ValueError("base_url (ZAI_BASE_URL) applies to the Z.ai endpoint only")
        if base_url:
            parsed = urlparse(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                # A stray .env comment ("KEY=   # note") arrives as the value.
                raise ValueError(f"ZAI_BASE_URL must be an http(s) URL, got {base_url!r}")
        self.base_url = base_url or None
        self.effort = effort
        if turn_timeout_seconds is not None and turn_timeout_seconds <= 0:
            raise ValueError("turn_timeout_seconds must be positive")
        self.turn_timeout_seconds = turn_timeout_seconds
        if transport not in {"warm", "exec"}:
            raise ValueError("transport must be 'warm' or 'exec'")
        self.transport = transport
        self.client = client or docker.from_env()
        self.image_builder = image_builder or GlmAgentImageBuilder(client=self.client)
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
            f"tw-mm-glm-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        environment = {
            ("MISTRAL_API_KEY" if self.endpoint == MISTRAL_ENDPOINT else "ZAI_API_KEY"): self.api_key,
            "TW_MM_GLM_ENDPOINT": self.endpoint,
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
            "TW_MM_GLM_MODEL": self.model,
            "TW_MM_GLM_TRANSPORT": self.transport,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/home/agent",
        }
        if self.base_url:
            environment["ZAI_BASE_URL"] = self.base_url
        if self.effort:
            environment["TW_MM_GLM_EFFORT"] = self.effort
        if self.turn_timeout_seconds is not None:
            environment["TW_MM_GLM_TURN_TIMEOUT"] = str(self.turn_timeout_seconds)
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
        # ZCode keeps its session in the home tmpfs for the session mirror.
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
                error = f"GLM agent exceeded {spec.timeout_seconds} seconds"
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
