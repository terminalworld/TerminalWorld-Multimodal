"""Host-side adapter for the Antigravity CLI (``agy``) on a Google AI plan.

Same isolation model as every other adapter -- a read-only,
capability-dropped container that reaches the episode only through the MM
tool server -- with the plan login of the Codex CLI adapter: the agent is
signed in as the operator's ``agy`` (Google AI Ultra), so the run spends the
plan's quota instead of an API key, a Vertex project or paid AI credits.

The login is ``~/.gemini/antigravity-cli/antigravity-oauth-token``, a Google
OAuth token (access and refresh token). It is mounted read-only and the
runtime copies it into the container's own home: a refresh does not rotate a
Google refresh token, so every container refreshes its own access token from
the copy and the operator's file is never written. The container runs as the
operator so it can read that ``0600`` file; its home and workspace are
in-memory tmpfs mounts owned by the same uid.

``agy`` is one 229 MB native binary with no published per-version download.
It is taken from the operator's install (``~/.local/bin/agy``), checked
against the release the runtime was verified with, and kept in a ``FROM
scratch`` image of its own that the agent image copies it from, so the
binary never enters the shared Docker build context of the other agents.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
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
from tw_mm_agent.antigravity_cli_config import (
    AGY_SHA256,
    AGY_VERSION,
    DEFAULT_MODEL,
    DEFAULT_TRANSPORT,
    EFFORT_LEVELS,
    TRANSPORTS,
)
from tw_mm_agent.antigravity_cli_runtime import (
    DEFAULT_HOME,
    DEFAULT_MIN_REMAINING_PERCENT,
    DEFAULT_QUOTA_CHECK_SECONDS,
    DEFAULT_TOKEN_FILE,
    DEFAULT_WORKSPACE,
)


DEFAULT_LOGIN_FILE = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
DEFAULT_AGY_BINARY = Path.home() / ".local" / "bin" / "agy"
BINARY_IMAGE = f"tw-mm-agy-binary:{AGY_VERSION}"
RUNTIME_ENTRYPOINT = "tw-mm-antigravity-cli-agent"
PREFLIGHT_ENTRYPOINT = "tw-mm-antigravity-cli-preflight"


def read_login(path: Path) -> dict[str, Any]:
    """Read and check an agy login; ``ValueError`` if it is unusable."""
    if not path.is_file():
        raise ValueError(
            f"agy login not found: {path}. Sign in with `agy-ultra` (or `agy`) on "
            "this host, or pass --login-file."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"agy login {path} is not readable JSON: {exc}") from None
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, dict) or not token.get("refresh_token"):
        raise ValueError(f"agy login {path} holds no refresh token; sign in again with `agy`")
    return payload


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_digest(repository_root: Path) -> str:
    digest = hashlib.sha256()
    inputs = [
        repository_root / "agent_runtime" / "antigravity_cli" / "Dockerfile",
        repository_root / "agent_runtime" / "antigravity_cli" / "build_check.py",
        repository_root / "agent_runtime" / "antigravity_cli" / "pyproject.toml",
        repository_root / "agent_runtime" / "antigravity_cli" / "requirements.txt",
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
    digest.update(AGY_SHA256.encode("ascii"))
    return digest.hexdigest()


class AgyBinaryImageBuilder:
    """A ``FROM scratch`` image holding the verified ``agy`` binary at ``/agy``."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        binary: str | Path | None = None,
        image_name: str = BINARY_IMAGE,
    ) -> None:
        self.client = client or docker.from_env()
        self.binary = Path(
            binary or os.environ.get("TW_MM_AGY_BINARY") or DEFAULT_AGY_BINARY
        ).expanduser()
        self.image_name = image_name

    def ensure(self) -> str:
        try:
            image = self.client.images.get(self.image_name)
            labels = image.attrs.get("Config", {}).get("Labels", {}) or {}
            if labels.get("org.terminalworld-mm.agy-sha256") == AGY_SHA256:
                return self.image_name
        except docker.errors.ImageNotFound:
            pass
        source = self.binary.resolve()
        if not source.is_file():
            raise ValueError(
                f"agy binary not found at {self.binary}; install agy {AGY_VERSION} or set "
                "TW_MM_AGY_BINARY"
            )
        digest = _sha256(source)
        if digest != AGY_SHA256:
            raise ValueError(
                f"{source} is not agy {AGY_VERSION} (sha256 {digest}, expected {AGY_SHA256}). "
                "agy updates itself; this adapter is verified for one release. Point "
                "TW_MM_AGY_BINARY at that release, or re-verify the adapter against the new one "
                "and update AGY_VERSION/AGY_SHA256 in tw_mm_agent/antigravity_cli_config.py."
            )
        with tempfile.TemporaryDirectory(prefix="tw-mm-agy-") as context:
            shutil.copyfile(source, Path(context) / "agy")
            (Path(context) / "Dockerfile").write_text("FROM scratch\nCOPY agy /agy\n", encoding="utf-8")
            self.client.images.build(
                path=context,
                tag=self.image_name,
                labels={
                    "org.terminalworld-mm.role": "agent-binary",
                    "org.terminalworld-mm.agy-version": AGY_VERSION,
                    "org.terminalworld-mm.agy-sha256": AGY_SHA256,
                },
                rm=True,
                forcerm=True,
            )
        return self.image_name


class AntigravityCliAgentImageBuilder:
    """Build the agy runtime image without controller code."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-antigravity-cli-agent:latest",
        binary_builder: AgyBinaryImageBuilder | None = None,
    ) -> None:
        self.client = client or docker.from_env()
        self.repository_root = (
            Path(repository_root)
            if repository_root is not None
            else Path(__file__).resolve().parents[3]
        )
        self.image_name = image_name
        self.binary_builder = binary_builder or AgyBinaryImageBuilder(client=self.client)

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
            binary_image = self.binary_builder.ensure()
            self.client.images.build(
                path=str(self.repository_root),
                dockerfile="agent_runtime/antigravity_cli/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest, "AGY_IMAGE": binary_image},
                labels={
                    "org.terminalworld-mm.role": "agent",
                    "org.terminalworld-mm.provider": "antigravity_cli",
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


class AntigravityCliAdapter:
    """Launch the plan-signed agy runtime in a restricted container."""

    provider = "antigravity_cli"
    # The runtime continues a saved conversation (tw_mm.orchestration.resume).
    supports_resume = True
    capabilities = AgentCapabilities(
        native_video=False,
        frame_sequence=True,
        video_delivery_mode="frames",
    )

    def __init__(
        self,
        *,
        login_file: str | Path = DEFAULT_LOGIN_FILE,
        model: str | None = None,
        effort: str | None = None,
        transport: str | None = None,
        min_remaining_percent: float = DEFAULT_MIN_REMAINING_PERCENT,
        quota_check_seconds: float = DEFAULT_QUOTA_CHECK_SECONDS,
        turn_timeout_seconds: int | None = None,
        client: Any | None = None,
        image_builder: AntigravityCliAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        # The 4 GiB home tmpfs (agy keeps a copy of every image the model saw)
        # is charged to the container's memory.
        memory_limit: str = "8g",
        pids_limit: int = 512,
        video_frame_budget: int = 64,
    ) -> None:
        self.uid, self.gid = os.getuid(), os.getgid()
        if self.uid == 0:
            raise ValueError(
                "run tw-mm-run-antigravity-cli as a regular user: the agent container "
                "runs as the invoking user, who owns the agy login, and must not run as root"
            )
        self.login_file = Path(login_file).expanduser().resolve()
        read_login(self.login_file)
        if not os.access(self.login_file, os.R_OK):
            raise ValueError(f"{self.login_file} must be readable by uid {self.uid}")
        # Resolved here rather than in the container so the run directory and
        # the batch ledger name the model that actually ran.
        self.model = model or DEFAULT_MODEL
        if effort and effort not in EFFORT_LEVELS:
            raise ValueError(f"effort must be one of {list(EFFORT_LEVELS)}, got {effort!r}")
        self.effort = effort or None
        # ACP (prompts carry their images; one model call per turn) unless
        # stream-json (text on stdin, images through a hook) is asked for.
        self.transport = transport or DEFAULT_TRANSPORT
        if self.transport not in TRANSPORTS:
            raise ValueError(f"transport must be one of {list(TRANSPORTS)}, got {transport!r}")
        if not 0 <= min_remaining_percent < 100:
            raise ValueError("min_remaining_percent must be in [0, 100)")
        self.min_remaining_percent = min_remaining_percent
        if quota_check_seconds <= 0:
            raise ValueError("quota_check_seconds must be positive")
        self.quota_check_seconds = quota_check_seconds
        if turn_timeout_seconds is not None and turn_timeout_seconds <= 0:
            raise ValueError("turn_timeout_seconds must be positive")
        self.turn_timeout_seconds = turn_timeout_seconds
        self.client = client or docker.from_env()
        self.image_builder = image_builder or AntigravityCliAgentImageBuilder(client=self.client)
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

    def _tmpfs(self) -> dict[str, str]:
        owner = f"uid={self.uid},gid={self.gid}"
        return {
            "/tmp": "rw,nosuid,nodev,size=1g,mode=1777",
            DEFAULT_HOME: f"rw,nosuid,nodev,size={SESSION_HOME_TMPFS_SIZE},{owner},mode=0700",
            DEFAULT_WORKSPACE: f"rw,nosuid,nodev,size=16m,{owner},mode=0700",
        }

    def _login_volume(self) -> dict[str, dict[str, str]]:
        return {str(self.login_file): {"bind": DEFAULT_TOKEN_FILE, "mode": "ro"}}

    def _agy_environment(self) -> dict[str, str]:
        environment = {
            "TW_MM_AGY_MODEL": self.model,
            "TW_MM_AGY_TRANSPORT": self.transport,
            "TW_MM_AGY_OAUTH_TOKEN_FILE": DEFAULT_TOKEN_FILE,
            "TW_MM_AGY_MIN_REMAINING_PERCENT": str(self.min_remaining_percent),
            "TW_MM_AGY_QUOTA_CHECK_SECONDS": str(self.quota_check_seconds),
            "TW_MM_AGY_WORKSPACE": DEFAULT_WORKSPACE,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": DEFAULT_HOME,
        }
        if self.effort:
            environment["TW_MM_AGY_EFFORT"] = self.effort
        if self.turn_timeout_seconds is not None:
            environment["TW_MM_AGY_TURN_TIMEOUT"] = str(self.turn_timeout_seconds)
        return environment

    def _start(self, image_name: str, **kwargs: Any) -> Any:
        return self.client.containers.run(
            image_name,
            detach=True,
            user=f"{self.uid}:{self.gid}",
            extra_hosts={"host.docker.internal": "host-gateway"},
            read_only=True,
            tmpfs=self._tmpfs(),
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=self.pids_limit,
            mem_limit=self.memory_limit,
            **kwargs,
        )

    def preflight(self, output_dir: str | Path) -> dict[str, Any]:
        """Check the sealed container end to end without spending plan quota."""
        image_name = self.image_builder.ensure(rebuild=self.rebuild_image)
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        container = self._start(
            image_name,
            entrypoint=[PREFLIGHT_ENTRYPOINT],
            name=f"tw-mm-antigravity-cli-preflight-{int(time.time() * 1000)}",
            environment=self._agy_environment(),
            volumes=self._login_volume(),
        )
        try:
            outcome = container.wait(timeout=600)
            logs = container.logs(stdout=True, stderr=False).decode("utf-8", "replace")
        finally:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass
        (output / "preflight.log").write_text(logs, encoding="utf-8")
        start = logs.find("{")
        try:
            report = json.loads(logs[start:]) if start >= 0 else {}
        except json.JSONDecodeError:
            report = {"ok": False, "error": "unreadable preflight output", "output": logs[-2000:]}
        report["exit_code"] = outcome.get("StatusCode")
        return report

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

        instruction_path = config_dir / "instruction.md"
        instruction_path.write_text(spec.instruction, encoding="utf-8")
        resume_path = config_dir / "resume.md"
        if spec.resume_note is not None:
            resume_path.write_text(spec.resume_note, encoding="utf-8")
        result_path = result_dir / "agent_result.json"
        stdout_path = agent_dir / "container.log"

        container_name = (
            f"tw-mm-antigravity-cli-agent-{self._safe_name(spec.task_id)}-"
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
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            **self._agy_environment(),
        }
        if spec.resume_note is not None:
            environment["TW_MM_RESUME_FILE"] = "/run/tw-mm-config/resume.md"

        volumes: dict[str, dict[str, str]] = {
            str(config_dir.resolve()): {"bind": "/run/tw-mm-config", "mode": "ro"},
            str(result_dir.resolve()): {"bind": "/run/tw-mm-result", "mode": "rw"},
            # The login is the only host file in the agent's home; the rest of
            # it is an in-memory tmpfs, so no host settings, plugins, MCP
            # servers, skills or earlier conversations reach the agent.
            **self._login_volume(),
        }
        for artifact_dir in spec.artifact_dirs:
            resolved = artifact_dir.resolve()
            resolved.mkdir(parents=True, exist_ok=True)
            volumes[str(resolved)] = {"bind": str(resolved), "mode": "ro"}
        session_volumes, session_environment = session_mount(spec)
        volumes.update(session_volumes)
        environment.update(session_environment)

        started_at = time.time()
        container = self._start(
            image_name,
            entrypoint=[RUNTIME_ENTRYPOINT],
            name=container_name,
            environment=environment,
            volumes=volumes,
        )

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
                error = f"Antigravity CLI agent exceeded {spec.timeout_seconds} seconds"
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
            trace_file = result_dir / "agent_trace.jsonl"
            if "trace_path" in metadata or trace_file.is_file():
                metadata["trace_path"] = str(trace_file)
            metadata["container_log_path"] = str(stdout_path)
            metadata["agy_login_source"] = str(self.login_file)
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
