from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

import docker

from tw_mm.agents.base import AgentCapabilities, AgentRunResult, AgentRunSpec
from tw_mm_agent.codex_cli_runtime import validate_effort

AGENT_UID = 10001
AGENT_GID = 10001
AGENT_TMPFS = {
    "/tmp": "rw,nosuid,nodev,size=1g,mode=1777",
    "/home/agent/.codex": (
        f"rw,nosuid,nodev,size=256m,uid={AGENT_UID},gid={AGENT_GID},mode=0700"
    ),
}
# Where the Codex app-server looks for a ChatGPT login inside the container
# (the SDK's default_codex_home() is $HOME/.codex).
CONTAINER_AUTH_FILE = "/home/agent/.codex/auth.json"
AUTH_MODES = ("api-key", "chatgpt")


def load_chatgpt_auth(path: Path) -> dict[str, Any]:
    """Read a Codex ``auth.json`` and require a ChatGPT (subscription) login."""
    if not path.is_file():
        raise ValueError(f"Codex auth file not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("auth_mode") != "chatgpt":
        raise ValueError(
            f"{path} is not a ChatGPT login (auth_mode="
            f"{payload.get('auth_mode') if isinstance(payload, dict) else None!r}); "
            "run `codex login` on the host first"
        )
    if not isinstance(payload.get("tokens"), dict):
        raise ValueError(f"{path} carries no OAuth tokens")
    return payload



def _source_digest(repository_root: Path) -> str:
    digest = hashlib.sha256()
    inputs = [
        repository_root / "agent_runtime" / "Dockerfile",
        repository_root / "agent_runtime" / "pyproject.toml",
        repository_root / "agent_runtime" / "requirements.txt",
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


class CodexAgentImageBuilder:
    """Build the minimal Codex runtime without controller/environment code."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        repository_root: str | Path | None = None,
        image_name: str = "tw-mm-codex-agent:latest",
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
                dockerfile="agent_runtime/Dockerfile",
                tag=self.image_name,
                buildargs={"SOURCE_DIGEST": source_digest},
                labels={
                    "org.terminalworld-mm.role": "agent",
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


class CodexAdapter:
    """Launch the Codex SDK runtime in a separate, restricted container."""

    provider = "codex"
    capabilities = AgentCapabilities(
        native_video=False,
        frame_sequence=True,
        video_delivery_mode="frames",
    )

    def __init__(
        self,
        *,
        api_key: str | None = None,
        auth_file: str | Path | None = None,
        codex_home_dir: str | Path | None = None,
        reasoning_effort: str | None = None,
        model: str | None = None,
        client: Any | None = None,
        image_builder: CodexAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        memory_limit: str = "4g",
        pids_limit: int = 512,
        video_frame_budget: int = 64,
    ) -> None:
        # Exactly one credential: an OpenAI API key, or a ChatGPT login file
        # (the host's ~/.codex/auth.json) used through a persistent staged copy.
        if bool(api_key) == bool(auth_file):
            raise ValueError(
                "Provide either a non-empty OpenAI API key or a ChatGPT auth file, not both"
            )
        self.api_key = api_key or None
        self.auth_file = Path(auth_file).expanduser() if auth_file else None
        if self.auth_file is not None:
            load_chatgpt_auth(self.auth_file)
            if codex_home_dir is None:
                raise ValueError("codex_home_dir is required with a ChatGPT auth file")
        self.codex_home_dir = (
            Path(codex_home_dir).expanduser() if codex_home_dir is not None else None
        )
        self.auth_mode = "chatgpt" if self.auth_file is not None else "api-key"
        self.reasoning_effort = validate_effort(reasoning_effort)
        self.model = model
        self.client = client or docker.from_env()
        self.image_builder = image_builder or CodexAgentImageBuilder(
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

    def _stage_chatgpt_auth(self) -> Path | None:
        """Stage the ChatGPT login once, in a place that outlives this run.

        The app-server refreshes the OAuth tokens and writes auth.json back,
        so the copy the container sees must persist across runs (a per-run
        copy would lose a rotated refresh token). The host file is copied
        when no staged copy exists yet or when the host logged in again
        (its file is newer). The container user is uid ``AGENT_UID``, so the
        file is made world-writable for the run and locked down again after.
        """
        if self.auth_file is None or self.codex_home_dir is None:
            return None
        self.codex_home_dir.mkdir(parents=True, exist_ok=True)
        self.codex_home_dir.chmod(0o700)
        staged = self.codex_home_dir / "auth.json"
        if not staged.is_file() or self.auth_file.stat().st_mtime > staged.stat().st_mtime:
            shutil.copyfile(self.auth_file, staged)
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

        instruction_path = config_dir / "instruction.md"
        instruction_path.write_text(spec.instruction, encoding="utf-8")
        result_path = result_dir / "agent_result.json"
        stdout_path = agent_dir / "container.log"

        container_name = (
            f"tw-mm-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        staged_auth = self._stage_chatgpt_auth()
        environment = {
            "TW_MM_CODEX_AUTH": self.auth_mode,
            "TW_MM_AGENT_TOKEN": spec.agent_token,
            "TW_MM_SERVER": spec.server_url,
            "TW_MM_TASK_ID": spec.task_id,
            "TW_MM_INSTRUCTION_FILE": "/run/tw-mm-config/instruction.md",
            "TW_MM_RESULT_FILE": "/run/tw-mm-result/agent_result.json",
            "TW_MM_MAX_TURNS": str(spec.max_turns),
            "TW_MM_MAX_STEPS": str(spec.max_steps),
            "TW_MM_VIDEO_DELIVERY": self.capabilities.video_delivery_mode,
            "TW_MM_VIDEO_FRAME_BUDGET": str(self.video_frame_budget),
            # Frames scaled down from a wider recording go out as lossless
            # WebP (same pixels, fewer bytes; codex sends WebP unchanged).
            "TW_MM_SCALED_FRAME_FORMAT": "webp",
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/home/agent",
        }
        if self.api_key:
            environment["OPENAI_API_KEY"] = self.api_key
        if self.model:
            environment["TW_MM_CODEX_MODEL"] = self.model
        if self.reasoning_effort:
            environment["TW_MM_CODEX_EFFORT"] = self.reasoning_effort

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
        if staged_auth is not None:
            # A single file inside the in-memory .codex tmpfs: the login is
            # refreshable, everything else the app-server writes stays ephemeral.
            volumes[str(staged_auth.resolve())] = {
                "bind": CONTAINER_AUTH_FILE,
                "mode": "rw",
            }

        def _lock_auth() -> None:
            if staged_auth is not None:
                try:
                    staged_auth.chmod(0o600)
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
            _lock_auth()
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
                raw_logs = container.logs(stdout=True, stderr=True)
                stdout_path.write_bytes(raw_logs)
            except Exception as exc:
                wait_error = f"Could not collect agent logs: {exc}"

            payload = self._read_result(result_path)
            finished_at = time.time()
            if timed_out:
                status = "timeout"
                error = f"Codex agent exceeded {spec.timeout_seconds} seconds"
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
            metadata["auth_mode"] = self.auth_mode
            metadata.setdefault("codex_effort", self.reasoning_effort)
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
            _lock_auth()
