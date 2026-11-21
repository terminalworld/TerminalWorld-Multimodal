"""Host-side adapter for Codex authenticated by a ChatGPT (subscription) login.

Same isolation model and image as :class:`~tw_mm.agents.codex.CodexAdapter`
-- a read-only, capability-dropped container that reaches the episode only
through the MM tool server -- with one difference: the agent is signed in
with a ``codex login`` ChatGPT session instead of an API key, so the run
spends the ChatGPT plan's included usage.

The login is shared, never copied. ChatGPT refresh tokens are single use, so
two copies of one ``auth.json`` invalidate each other. Instead the login's
one ``auth.json`` is bind mounted read-write into every agent container that
uses it, the way several Codex CLIs on one machine share ``~/.codex``: there
is one token chain, and Codex re-reads the file before it refreshes
("guarded reload"), so parallel runs -- and the operator's own interactive
``codex`` -- use one login side by side.

The container runs as the host user, so it can rewrite that file in place
while the file stays the host user's and ``0600``. Its Codex home is an
in-memory tmpfs at ``/codex-home``; the image's ``/home/agent`` belongs to
the image user and is not readable by another uid.

Before each run, under a short lock on the login directory, the login is
validated, backed up next to itself, and refreshed on the host when its last
refresh is older than ``refresh_after``, well inside Codex's own ~8-day
refresh point, so the runs of a parallel batch never race to refresh. After
the run the file is validated again.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import docker

from tw_mm.agents.base import (
    SESSION_HOME_TMPFS_SIZE,
    AgentCapabilities,
    AgentRunResult,
    AgentRunSpec,
    session_mount,
)
from tw_mm.agents.codex import AGENT_TMPFS, CodexAgentImageBuilder
from tw_mm_agent.codex_cli_runtime import validate_effort
from tw_mm_agent.codex_plan_guard import (
    DEFAULT_PLAN_USAGE_CEILING,
    CodexPlanAuthError,
    validate_auth_payload,
)


CONTAINER_CODEX_HOME = "/codex-home"
AUTH_FILENAME = "auth.json"
BACKUP_SUFFIX = ".tw-mm-backup"
RUNTIME_ENTRYPOINT = "tw-mm-codex-cli-agent"
# Codex refreshes a login on its own once its last refresh is about eight
# days old. Refreshing on the host earlier than that keeps every run of a
# batch -- hours, not days -- clear of that point.
DEFAULT_REFRESH_AFTER = timedelta(days=4)
REFRESH_TIMEOUT_SECONDS = 180

REFRESH_SCRIPT = """
from openai_codex import Codex
with Codex() as codex:
    codex.account(refresh_token=True)
print("refreshed")
"""


def read_login(path: Path) -> tuple[bytes, dict[str, Any]]:
    """Read and validate a ChatGPT ``auth.json``; ``ValueError`` if unusable."""
    if not path.is_file():
        raise ValueError(
            f"Codex auth file not found: {path}. Sign in with `codex login` "
            "or pass --codex-home."
        )
    raw = path.read_bytes()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(_damaged_message(path, f"is not JSON ({exc.msg})")) from None
    try:
        validate_auth_payload(payload)
    except CodexPlanAuthError as exc:
        raise ValueError(_damaged_message(path, str(exc))) from None
    return raw, payload


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + BACKUP_SUFFIX)


def _damaged_message(path: Path, problem: str) -> str:
    backup = backup_path(path)
    hint = (
        f" A copy of the last good login is at {backup}; restore it with "
        f"`cp {backup} {path}`."
        if backup.is_file() else ""
    )
    return f"Codex auth file {path} {problem}.{hint}"


def last_refresh_age(payload: dict[str, Any], now: datetime | None = None) -> timedelta | None:
    """How long ago the login was last refreshed, or ``None`` if unknown."""
    stamp = payload.get("last_refresh")
    if not isinstance(stamp, str):
        return None
    # Codex writes nanoseconds; datetime takes at most microseconds.
    stamp = re.sub(r"(\.\d{6})\d+", r"\1", stamp.replace("Z", "+00:00"))
    try:
        refreshed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - refreshed


def write_backup(path: Path, raw: bytes) -> Path:
    """Keep a private copy of a login that just validated."""
    backup = backup_path(path)
    temporary = backup.with_name(f".{backup.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
    os.replace(temporary, backup)
    return backup


class _LoginLock:
    """Exclusive lock on the login directory while a run prepares the login.

    Held only for the check, backup and refresh before a run, so parallel
    runs never refresh the login at the same time. The lock is on the
    directory itself, so nothing is created inside the user's Codex home.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._descriptor: int | None = None

    def __enter__(self) -> "_LoginLock":
        descriptor = os.open(self.directory, os.O_RDONLY)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self._descriptor = descriptor
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self._descriptor is not None:
            fcntl.flock(self._descriptor, fcntl.LOCK_UN)
            os.close(self._descriptor)
            self._descriptor = None


LoginRefresher = Callable[[str, Path], None]


class CodexCliAdapter:
    """Launch the ChatGPT-plan Codex runtime in a restricted container."""

    provider = "codex_cli"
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
        codex_home: str | Path,
        model: str | None = None,
        effort: str | None = None,
        expected_plan: str | None = "pro",
        plan_usage_ceiling: float = DEFAULT_PLAN_USAGE_CEILING,
        allow_credits: bool = False,
        min_credits_balance: float | None = None,
        refresh_after: timedelta = DEFAULT_REFRESH_AFTER,
        login_refresher: LoginRefresher | None = None,
        client: Any | None = None,
        image_builder: CodexAgentImageBuilder | None = None,
        rebuild_image: bool = False,
        remove_image_after_run: bool = False,
        memory_limit: str = "6g",
        pids_limit: int = 512,
        video_frame_budget: int = 64,
    ) -> None:
        self.uid, self.gid = os.getuid(), os.getgid()
        if self.uid == 0:
            raise ValueError(
                "run tw-mm-run-codex-cli as a regular user: the agent container "
                "runs as the invoking user and must not run as root"
            )
        self.codex_home = Path(codex_home).expanduser().resolve()
        self.auth_file = self.codex_home / AUTH_FILENAME
        read_login(self.auth_file)
        if not os.access(self.auth_file, os.R_OK | os.W_OK):
            raise ValueError(
                f"{self.auth_file} must be readable and writable by uid "
                f"{self.uid}: the agent container runs as you and refreshes "
                "the login in place"
            )
        if not 0 < plan_usage_ceiling <= 100:
            raise ValueError("plan_usage_ceiling must be in (0, 100]")
        if min_credits_balance is not None and min_credits_balance < 0:
            raise ValueError("min_credits_balance must be >= 0")
        self.model = model
        self.effort = validate_effort(effort)
        self.expected_plan = expected_plan or None
        self.plan_usage_ceiling = plan_usage_ceiling
        self.allow_credits = allow_credits
        self.min_credits_balance = min_credits_balance
        self.refresh_after = refresh_after
        self.client = client or docker.from_env()
        self.login_refresher = login_refresher or self._refresh_in_container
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

    # ------------------------------------------------------------- login ---

    def _codex_home_mounts(self) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
        """The shared login file and the tmpfs Codex home around it."""
        volumes = {
            str(self.auth_file): {
                "bind": f"{CONTAINER_CODEX_HOME}/{AUTH_FILENAME}",
                "mode": "rw",
            },
        }
        tmpfs = {
            "/tmp": AGENT_TMPFS["/tmp"],
            CONTAINER_CODEX_HOME: (
                f"rw,nosuid,nodev,size=256m,uid={self.uid},gid={self.gid},"
                "mode=0700"
            ),
        }
        return volumes, tmpfs

    def _refresh_in_container(self, image_name: str, auth_file: Path) -> None:
        """Refresh the login once, with the image's own pinned Codex."""
        volumes, tmpfs = self._codex_home_mounts()
        container = self.client.containers.run(
            image_name,
            entrypoint=["python", "-c", REFRESH_SCRIPT],
            name=f"tw-mm-codex-login-refresh-{int(time.time() * 1000)}",
            detach=True,
            user=f"{self.uid}:{self.gid}",
            environment={
                "CODEX_HOME": CONTAINER_CODEX_HOME,
                "HOME": CONTAINER_CODEX_HOME,
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            volumes=volumes,
            read_only=True,
            tmpfs=tmpfs,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=self.pids_limit,
            mem_limit=self.memory_limit,
        )
        try:
            outcome = container.wait(timeout=REFRESH_TIMEOUT_SECONDS)
            if outcome.get("StatusCode") != 0:
                logs = container.logs(stdout=True, stderr=True)
                tail = logs.decode("utf-8", "replace").strip().splitlines()[-1:]
                raise RuntimeError(f"login refresh exited {outcome}: {tail}")
        finally:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass

    def _prepare_login(self, image_name: str) -> dict[str, Any]:
        """Validate, back up and, when it is due, refresh the shared login.

        Runs under the login-directory lock, so of several parallel runs only
        one refreshes and the rest find a fresh login.
        """
        with _LoginLock(self.codex_home):
            raw, payload = read_login(self.auth_file)
            backup = write_backup(self.auth_file, raw)
            age = last_refresh_age(payload)
            notes: dict[str, Any] = {
                "codex_auth_source": str(self.auth_file),
                "codex_auth_mode": "shared_mount",
                "codex_auth_backup": str(backup),
                "codex_auth_refreshed": False,
            }
            if age is None or age > self.refresh_after:
                try:
                    self.login_refresher(image_name, self.auth_file)
                    refreshed_raw, refreshed = read_login(self.auth_file)
                    write_backup(self.auth_file, refreshed_raw)
                    notes["codex_auth_refreshed"] = (
                        refreshed.get("last_refresh") != payload.get("last_refresh")
                    )
                except Exception as exc:
                    # The login is still valid until its access token
                    # expires; the run goes ahead and says what happened.
                    notes["codex_auth_refresh_error"] = f"{type(exc).__name__}: {exc}"
                    raw, payload = read_login(self.auth_file)
            age = last_refresh_age(read_login(self.auth_file)[1])
            notes["codex_auth_age_hours"] = (
                round(age.total_seconds() / 3600, 1) if age is not None else None
            )
            return notes

    def _check_login_after(self) -> str:
        try:
            read_login(self.auth_file)
        except ValueError as exc:
            return f"damaged: {exc}"
        return "ok"

    # --------------------------------------------------------------- run ---

    def run(self, spec: AgentRunSpec) -> AgentRunResult:
        image_name = self.image_builder.ensure(rebuild=self.rebuild_image)
        try:
            login_notes = self._prepare_login(image_name)
            return self._run_with_image(spec, image_name, login_notes)
        finally:
            if self.remove_image_after_run:
                self.image_builder.remove()

    def _run_with_image(
        self,
        spec: AgentRunSpec,
        image_name: str,
        login_notes: dict[str, Any],
    ) -> AgentRunResult:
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
            f"tw-mm-codex-cli-agent-{self._safe_name(spec.task_id)}-"
            f"{int(time.time() * 1000)}"
        )
        # No OpenAI credential of any kind: the only login is the shared
        # auth.json, and the runtime strips anything else it inherits.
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
            # Frames scaled down from a wider recording go out as lossless
            # WebP (same pixels, fewer bytes; codex sends WebP unchanged).
            "TW_MM_SCALED_FRAME_FORMAT": "webp",
            "TW_MM_ARTIFACT_ROOTS": json.dumps(
                [str(path.resolve()) for path in spec.artifact_dirs]
            ),
            "TW_MM_CODEX_PLAN_USAGE_CEILING": str(self.plan_usage_ceiling),
            "CODEX_HOME": CONTAINER_CODEX_HOME,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": CONTAINER_CODEX_HOME,
        }
        if self.expected_plan:
            environment["TW_MM_CODEX_EXPECTED_PLAN"] = self.expected_plan
        if self.allow_credits:
            environment["TW_MM_CODEX_ALLOW_CREDITS"] = "1"
            if self.min_credits_balance is not None:
                environment["TW_MM_CODEX_MIN_CREDITS_BALANCE"] = str(
                    self.min_credits_balance
                )
        if spec.resume_note is not None:
            environment["TW_MM_RESUME_FILE"] = "/run/tw-mm-config/resume.md"
        if self.model:
            environment["TW_MM_CODEX_MODEL"] = self.model
        if self.effort:
            environment["TW_MM_CODEX_EFFORT"] = self.effort

        login_volumes, tmpfs = self._codex_home_mounts()
        # The thread keeps its rollout in the Codex home for the session
        # mirror, which a long, image-heavy episode can grow past 256 MB.
        tmpfs[CONTAINER_CODEX_HOME] = tmpfs[CONTAINER_CODEX_HOME].replace(
            "size=256m", f"size={SESSION_HOME_TMPFS_SIZE}"
        )
        session_volumes, session_environment = session_mount(spec)
        environment.update(session_environment)
        volumes: dict[str, dict[str, str]] = {
            str(config_dir.resolve()): {
                "bind": "/run/tw-mm-config",
                "mode": "ro",
            },
            str(result_dir.resolve()): {
                "bind": "/run/tw-mm-result",
                "mode": "rw",
            },
            # The login is the only host file in the Codex home; the rest of
            # it is an in-memory tmpfs, so no host config.toml, MCP servers
            # or skills reach the agent.
            **login_volumes,
            **session_volumes,
        }
        for artifact_dir in spec.artifact_dirs:
            resolved = artifact_dir.resolve()
            resolved.mkdir(parents=True, exist_ok=True)
            volumes[str(resolved)] = {
                "bind": str(resolved),
                "mode": "ro",
            }

        started_at = time.time()
        container = self.client.containers.run(
            image_name,
            entrypoint=[RUNTIME_ENTRYPOINT],
            name=container_name,
            detach=True,
            user=f"{self.uid}:{self.gid}",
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

        timed_out = False
        wait_error: str | None = None
        # Filled in the ``finally`` below as well: the login check is only
        # meaningful once the container is gone.
        metadata: dict[str, Any] = dict(login_notes)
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
                error = f"Codex CLI agent exceeded {spec.timeout_seconds} seconds"
            elif payload:
                status = str(payload.get("status", "failed"))
                error = payload.get("error")
            else:
                status = "failed"
                error = wait_error or "Agent container produced no result"

            if status not in {"completed", "max_turns", "max_steps", "timeout", "failed"}:
                status = "failed"
                error = f"Agent returned invalid status: {payload.get('status')}"

            metadata.update(payload.get("metadata") or {})
            if "trace_path" in metadata:
                metadata["trace_path"] = str(result_dir / "agent_trace.jsonl")
            metadata["container_log_path"] = str(stdout_path)
            metadata.setdefault("codex_auth", "chatgpt")
            metadata.setdefault("codex_effort", self.effort)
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
            metadata["codex_auth_after_run"] = self._check_login_after()
