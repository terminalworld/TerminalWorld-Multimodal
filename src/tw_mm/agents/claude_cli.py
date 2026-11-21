"""Host-side adapter for the subscription-authenticated `claude -p` runtime.

Same isolation model as :class:`~tw_mm.agents.claude_code.ClaudeCodeAdapter`
-- a read-only, capability-dropped container that can only reach the episode
through the MM tool server -- with one difference: the agent authenticates as
a logged-in Claude Code CLI instead of with an Anthropic API key, so the run
bills a Claude subscription.

Two credentials are supported:

``oauth_token``
    A long-lived token from ``claude setup-token``. Preferred: it is passed as
    an environment variable, needs no writable state, and leaves the
    container's config directory as an empty tmpfs exactly as the API-key
    adapter does.

``credentials_file``
    A logged-in ``.credentials.json``. A private per-run copy of just that
    file is bind mounted read-write into the container's config directory,
    which stays an ephemeral tmpfs otherwise. Read-write because the CLI
    refreshes a short-lived access token in place; only the copy is
    rewritten, never the host login. Mounting the single file rather than a
    whole directory also keeps every other thing the CLI writes (its config
    file, its backups) inside the tmpfs, so a run leaves nothing behind that
    the host user cannot delete.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

import docker

from tw_mm.agents.base import (
    SESSION_HOME_TMPFS_SIZE,
    AgentCapabilities,
    AgentRunResult,
    AgentRunSpec,
    session_mount,
)
from tw_mm.agents.claude_code import AGENT_GID, AGENT_TMPFS, AGENT_UID


CONTAINER_CONFIG_DIR = "/home/agent/.claude"


def _source_digest(repository_root: Path) -> str:
    digest = hashlib.sha256()
    inputs = [
        repository_root / "agent_runtime" / "claude_cli" / "Dockerfile",
        repository_root / "agent_runtime" / "claude_cli" / "pyproject.toml",
        repository_root / "agent_runtime" / "claude_cli" / "requirements.txt",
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


class ClaudeCliAgentImageBuilder:
    """Build the `claude -p` runtime image.

    The image is the API-key image's sibling and installs the same
    ``claude-agent-sdk`` wheel, whose bundled native CLI binary is what
    ``claude -p`` actually runs. No Node.js or npm install is needed.
    """

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-claude-cli-agent:latest",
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
                dockerfile="agent_runtime/claude_cli/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest},
                labels={
                    "org.terminalworld-mm.role": "agent",
                    "org.terminalworld-mm.provider": "claude_cli",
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


class ClaudeCliAdapter:
    """Launch the `claude -p` runtime in a restricted container."""

    provider = "claude_cli"
    # The runtime reads TW_MM_RESUME_FILE into its first prompt.
    supports_resume = True
    capabilities = AgentCapabilities(
        native_video=False,
        frame_sequence=True,
        video_delivery_mode="frames",
    )

    def __init__(
        self,
        *,
        oauth_token: str | None = None,
        credentials_file: str | Path | None = None,
        model: str | None = None,
        client: Any | None = None,
        image_builder: ClaudeCliAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        memory_limit: str = "6g",
        pids_limit: int = 512,
        video_frame_budget: int = 64,
        turn_timeout_seconds: int = 7200,
        effort: str | None = None,
        anthropic_base_url: str | None = None,
        anthropic_auth_token: str | None = None,
        provider_name: str | None = None,
    ) -> None:
        # Third mode: an Anthropic-compatible endpoint of another provider
        # (Z.ai, MiniMax, Moonshot ...) driven by the same Claude Code CLI,
        # authenticated with that provider's token instead of a subscription.
        if bool(anthropic_base_url) != bool(anthropic_auth_token):
            raise ValueError("anthropic_base_url and anthropic_auth_token go together")
        self.anthropic_base_url = anthropic_base_url or None
        self.anthropic_auth_token = anthropic_auth_token or None
        self.provider_name = provider_name or ("anthropic-compatible" if anthropic_base_url else None)
        if self.anthropic_base_url:
            oauth_token, credentials_file = None, None
        elif not oauth_token and credentials_file is None:
            raise ValueError(
                "A Claude subscription credential is required: pass "
                "oauth_token (from `claude setup-token`) or credentials_file "
                "(a logged-in .credentials.json), or an Anthropic-compatible "
                "endpoint with its token"
            )
        self.oauth_token = oauth_token or None
        self.credentials_file = (
            Path(credentials_file).expanduser()
            if credentials_file is not None
            else None
        )
        if self.credentials_file is not None and not self.credentials_file.is_file():
            raise ValueError(
                f"Claude credentials file not found: {self.credentials_file}"
            )
        self.model = model
        self.client = client or docker.from_env()
        self.image_builder = image_builder or ClaudeCliAgentImageBuilder(
            client=self.client
        )
        self.rebuild_image = rebuild_image
        self.remove_image_after_run = remove_image_after_run
        self.memory_limit = memory_limit
        self.pids_limit = pids_limit
        if video_frame_budget <= 0 or video_frame_budget > 512:
            raise ValueError("video_frame_budget must be between 1 and 512")
        self.video_frame_budget = video_frame_budget
        if turn_timeout_seconds <= 0:
            raise ValueError("turn_timeout_seconds must be positive")
        self.turn_timeout_seconds = turn_timeout_seconds
        self.effort = effort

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

    def _stage_credentials(self, agent_dir: Path) -> Path | None:
        """Stage a private copy of the credentials for this run.

        The container user is uid ``AGENT_UID``, which does not match the host
        user, so the copy has to be writable by another uid for the CLI to
        refresh its access token. It lives in this run's own directory and is
        never the host login itself.
        """
        if self.credentials_file is None:
            return None
        config_home = agent_dir / "claude-home"
        config_home.mkdir(parents=True, exist_ok=True)
        staged = config_home / ".credentials.json"
        shutil.copyfile(self.credentials_file, staged)
        staged.chmod(0o666)
        return staged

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
        staged_credentials = self._stage_credentials(agent_dir)

        instruction_path = config_dir / "instruction.md"
        instruction_path.write_text(spec.instruction, encoding="utf-8")
        resume_path = config_dir / "resume.md"
        if spec.resume_note is not None:
            resume_path.write_text(spec.resume_note, encoding="utf-8")
        result_path = result_dir / "agent_result.json"
        stdout_path = agent_dir / "container.log"

        container_name = (
            f"tw-mm-claude-cli-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        environment = {
            "TW_MM_AGENT_TOKEN": spec.agent_token,
            "TW_MM_SERVER": spec.server_url,
            "TW_MM_TASK_ID": spec.task_id,
            "TW_MM_INSTRUCTION_FILE": "/run/tw-mm-config/instruction.md",
            "TW_MM_RESULT_FILE": "/run/tw-mm-result/agent_result.json",
            "TW_MM_MAX_TURNS": str(spec.max_turns),
            "TW_MM_MAX_STEPS": str(spec.max_steps),
            "TW_MM_VIDEO_DELIVERY": self.capabilities.video_delivery_mode,
            "TW_MM_VIDEO_FRAME_BUDGET": str(self.video_frame_budget),
            "TW_MM_CLAUDE_TURN_TIMEOUT": str(self.turn_timeout_seconds),
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            "CLAUDE_CONFIG_DIR": CONTAINER_CONFIG_DIR,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/home/agent",
        }
        if self.oauth_token:
            environment["CLAUDE_CODE_OAUTH_TOKEN"] = self.oauth_token
        if self.anthropic_base_url:
            environment["ANTHROPIC_BASE_URL"] = self.anthropic_base_url
            environment["ANTHROPIC_AUTH_TOKEN"] = self.anthropic_auth_token
            environment["TW_MM_CLAUDE_PROVIDER"] = self.provider_name
        if spec.resume_note is not None:
            environment["TW_MM_RESUME_FILE"] = "/run/tw-mm-config/resume.md"
        if self.model:
            environment["TW_MM_CLAUDE_MODEL"] = self.model
        if self.effort:
            environment["TW_MM_CLAUDE_EFFORT"] = self.effort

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

        # The config directory is always the same in-memory tmpfs the API-key
        # adapter uses. Staged credentials are mounted as a single file inside
        # it, so the token can be refreshed while everything else the CLI
        # writes there stays ephemeral.
        tmpfs = dict(AGENT_TMPFS)
        # The CLI keeps its transcript in that tmpfs for the session mirror,
        # which a long, image-heavy episode can grow well past 256 MB.
        tmpfs[CONTAINER_CONFIG_DIR] = tmpfs[CONTAINER_CONFIG_DIR].replace(
            "size=256m", f"size={SESSION_HOME_TMPFS_SIZE}"
        )
        session_volumes, session_environment = session_mount(spec)
        volumes.update(session_volumes)
        environment.update(session_environment)
        if staged_credentials is not None:
            volumes[str(staged_credentials.resolve())] = {
                "bind": f"{CONTAINER_CONFIG_DIR}/.credentials.json",
                "mode": "rw",
            }

        def _restore_permissions() -> None:
            try:
                result_dir.chmod(0o700)
            except OSError:
                pass
            if staged_credentials is not None:
                try:
                    staged_credentials.chmod(0o600)
                except OSError:
                    pass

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
                tmpfs=tmpfs,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                pids_limit=self.pids_limit,
                mem_limit=self.memory_limit,
            )
        except Exception:
            _restore_permissions()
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
                error = f"Claude CLI agent exceeded {spec.timeout_seconds} seconds"
            elif payload:
                status = str(payload.get("status", "failed"))
                error = payload.get("error")
            else:
                status = "failed"
                error = wait_error or "Agent container produced no result"

            if status not in {"completed", "max_turns", "max_steps", "timeout", "invalid_output", "failed"}:
                status = "failed"
                error = f"Agent returned invalid status: {payload.get('status')}"

            metadata = dict(payload.get("metadata") or {})
            trace_file = result_dir / "agent_trace.jsonl"
            if "trace_path" in metadata or trace_file.is_file():
                # A container killed at the deadline wrote no result payload,
                # but its trace is still on disk and is the record of the run.
                metadata["trace_path"] = str(trace_file)
            steps = int(payload.get("steps", 0))
            if not steps and trace_file.is_file():
                steps = sum(1 for line in trace_file.read_text(encoding="utf-8", errors="replace").splitlines() if '"tool_call"' in line)
            metadata["container_log_path"] = str(stdout_path)
            metadata.setdefault("transport", "claude_cli_print")
            metadata["endpoint_provider"] = self.provider_name or "anthropic"
            if wait_error:
                metadata["log_collection_error"] = wait_error

            return AgentRunResult(
                status=status,
                finish_called=bool(payload.get("finish_called", False)),
                steps=steps,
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
            _restore_permissions()
