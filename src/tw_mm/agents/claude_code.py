from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import docker

from tw_mm.agents.base import AgentCapabilities, AgentRunResult, AgentRunSpec


AGENT_UID = 10001
AGENT_GID = 10001
AGENT_TMPFS = {
    "/tmp": "rw,nosuid,nodev,size=1g,mode=1777",
    "/home/agent/.claude": (
        f"rw,nosuid,nodev,size=256m,uid={AGENT_UID},gid={AGENT_GID},mode=0700"
    ),
}


def _source_digest(repository_root: Path) -> str:
    digest = hashlib.sha256()
    inputs = [
        repository_root / "agent_runtime" / "claude" / "Dockerfile",
        repository_root / "agent_runtime" / "claude" / "pyproject.toml",
        repository_root / "agent_runtime" / "claude" / "requirements.txt",
        repository_root / "src" / "tw_mm" / "__init__.py",
        repository_root / "src" / "tw_mm" / "client" / "__init__.py",
        repository_root / "src" / "tw_mm" / "client" / "http_client.py",
        repository_root / "src" / "tw_mm" / "cli" / "tool_cli.py",
        repository_root / "src" / "tw_mm" / "keystrokes.py",
        repository_root / "src" / "tw_mm" / "tools" / "limits.py",
        repository_root / "src" / "tw_mm" / "tools" / "models.py",
        repository_root / "src" / "tw_mm" / "tools" / "schemas.py",
    ]
    inputs.extend(
        sorted((repository_root / "src" / "tw_mm_agent").glob("*.py"))
    )
    for path in inputs:
        digest.update(str(path.relative_to(repository_root)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class ClaudeCodeAgentImageBuilder:
    """Build the minimal Claude Code runtime without controller code."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-claude-code-agent:latest",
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
                or labels.get("org.terminalworld-mm.source-digest")
                != source_digest
            )
        except docker.errors.ImageNotFound:
            should_build = True

        if should_build:
            self.client.images.build(
                path=str(self.repository_root),
                dockerfile="agent_runtime/claude/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest},
                labels={
                    "org.terminalworld-mm.role": "agent",
                    "org.terminalworld-mm.provider": "claude_code",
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


class ClaudeCodeAdapter:
    """Launch the Claude Agent SDK runtime in a restricted container."""

    provider = "claude_code"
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
        client: Any | None = None,
        image_builder: ClaudeCodeAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        memory_limit: str = "4g",
        pids_limit: int = 512,
        video_frame_budget: int = 64,
    ) -> None:
        if not api_key:
            raise ValueError("A non-empty Anthropic API key is required")
        self.api_key = api_key
        self.model = model
        self.client = client or docker.from_env()
        self.image_builder = image_builder or ClaudeCodeAgentImageBuilder(
            client=self.client
        )
        self.rebuild_image = rebuild_image
        self.remove_image_after_run = remove_image_after_run
        self.memory_limit = memory_limit
        self.pids_limit = pids_limit
        if video_frame_budget <= 0 or video_frame_budget > 512:
            raise ValueError("video_frame_budget must be between 1 and 512")
        self.video_frame_budget = video_frame_budget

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

    def _run_with_image(
        self,
        spec: AgentRunSpec,
        image_name: str,
    ) -> AgentRunResult:
        agent_dir = spec.run_dir / "agent"
        config_dir = agent_dir / "config"
        result_dir = agent_dir / "result"
        config_dir.mkdir(parents=True, exist_ok=True)
        result_dir.mkdir(parents=True, exist_ok=True)
        result_dir.chmod(0o733)

        instruction_path = config_dir / "instruction.md"
        instruction_path.write_text(spec.instruction, encoding="utf-8")
        result_path = result_dir / "agent_result.json"
        stdout_path = agent_dir / "container.log"

        container_name = (
            f"tw-mm-claude-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        environment = {
            "ANTHROPIC_API_KEY": self.api_key,
            "TW_MM_AGENT_TOKEN": spec.agent_token,
            "TW_MM_SERVER": spec.server_url,
            "TW_MM_TASK_ID": spec.task_id,
            "TW_MM_INSTRUCTION_FILE": "/run/tw-mm-config/instruction.md",
            "TW_MM_RESULT_FILE": "/run/tw-mm-result/agent_result.json",
            "TW_MM_MAX_TURNS": str(spec.max_turns),
            "TW_MM_MAX_STEPS": str(spec.max_steps),
            "TW_MM_VIDEO_DELIVERY": self.capabilities.video_delivery_mode,
            "TW_MM_VIDEO_FRAME_BUDGET": str(self.video_frame_budget),
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            "CLAUDE_CONFIG_DIR": "/home/agent/.claude",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/home/agent",
        }
        if self.model:
            environment["TW_MM_CLAUDE_MODEL"] = self.model

        volumes: dict[str, dict[str, str]] = {
            str(config_dir.resolve()): {
                "bind": "/run/tw-mm-config",
                "mode": "ro",
            },
            str(result_dir.resolve()): {
                "bind": "/run/tw-mm-result",
                "mode": "rw",
            },
        }
        for artifact_dir in spec.artifact_dirs:
            resolved = artifact_dir.resolve()
            resolved.mkdir(parents=True, exist_ok=True)
            volumes[str(resolved)] = {
                "bind": str(resolved),
                "mode": "ro",
            }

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
            deadline = (
                started_at + spec.timeout_seconds if spec.has_timeout else None
            )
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
                error = f"Claude Code agent exceeded {spec.timeout_seconds} seconds"
            elif payload:
                status = str(payload.get("status", "failed"))
                error = payload.get("error")
            else:
                status = "failed"
                error = wait_error or "Agent container produced no result"

            if status not in {"completed", "max_turns", "max_steps", "timeout", "failed"}:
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
