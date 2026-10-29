from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import docker

from tw_mm.proxy import ProxySettings
from tw_mm.task import TerminalWorldTask

_BUILD_ATTEMPTS = 2
_BUILD_RETRY_DELAY_SECONDS = 2.0
_BUILD_LOG_LINE_LIMIT = 80


def _build_log_tail(events: list[Any]) -> str:
    output: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        message = event.get("stream") or event.get("error")
        if not isinstance(message, str):
            error_detail = event.get("errorDetail")
            if isinstance(error_detail, dict):
                detail_message = error_detail.get("message")
                if isinstance(detail_message, str):
                    message = detail_message
        if isinstance(message, str):
            output.append(message)

    lines = "".join(output).strip().splitlines()
    if not lines:
        return ""
    omitted = max(0, len(lines) - _BUILD_LOG_LINE_LIMIT)
    tail = lines[-_BUILD_LOG_LINE_LIMIT:]
    if omitted:
        tail.insert(0, f"... {omitted} earlier build log lines omitted ...")
    return "\n".join(tail)


def _build_image(images: Any, **kwargs: Any) -> tuple[Any, Any]:
    """Retry one transient Docker build failure and preserve useful logs."""
    for attempt in range(1, _BUILD_ATTEMPTS + 1):
        try:
            return images.build(**kwargs)
        except docker.errors.BuildError as exc:
            events = list(exc.build_log)
            if attempt < _BUILD_ATTEMPTS:
                time.sleep(_BUILD_RETRY_DELAY_SECONDS)
                continue

            reason = (
                f"Docker image build failed after {_BUILD_ATTEMPTS} attempts: "
                f"{exc}"
            )
            details = _build_log_tail(events)
            if details:
                reason += f"\n\nDocker build output (tail):\n{details}"
            raise docker.errors.BuildError(reason, iter(events)) from exc

    raise AssertionError("Docker build retry loop exited unexpectedly")


def _image_slug(task_id: str) -> str:
    slug = re.sub(r"[^a-z0-9_.-]+", "-", task_id.lower()).strip("-.")
    if not slug:
        raise ValueError("task_id does not contain a valid Docker image name")
    return slug


@dataclass(frozen=True)
class VisualImageBuildResult:
    task_id: str
    base_image: str
    visual_image: str
    verifier_image: str | None
    base_built: bool
    visual_built: bool
    verifier_built: bool
    # The task image's own USER. The visual overlay must switch to root to
    # install packages, so this is how the runtime knows which unprivileged
    # user the visual stack and the launch command should run as.
    base_user: str | None = None


class VisualTaskImageBuilder:
    """Build a TerminalWorld runtime image and its reusable visual derivative."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        visual_context: str | Path | None = None,
        proxy_settings: ProxySettings | None = None,
    ) -> None:
        self.client = client or docker.from_env()
        self.proxy_settings = proxy_settings or ProxySettings.from_env()
        repository_root = Path(__file__).resolve().parents[2]
        self.visual_context = (
            Path(visual_context)
            if visual_context is not None
            else repository_root / "visual_env"
        )

    def default_image_names(self, task_id: str) -> tuple[str, str]:
        slug = _image_slug(task_id)
        return f"tw-task-{slug}:latest", f"tw-mm-{slug}:latest"

    def default_verifier_image_name(self, task_id: str) -> str:
        slug = _image_slug(task_id)
        return f"tw-mm-verifier-{slug}:latest"

    def run_image_names(
        self,
        task_id: str,
        run_id: str,
    ) -> tuple[str, str, str]:
        """Return image tags owned exclusively by one episode run."""
        slug = _image_slug(task_id)
        run_slug = _image_slug(run_id)[:32]
        tag = f"run-{run_slug}"
        return (
            f"tw-task-{slug}:{tag}",
            f"tw-mm-{slug}:{tag}",
            f"tw-mm-verifier-{slug}:{tag}",
        )

    def remove_images(self, image_names: Iterable[str | None]) -> None:
        """Remove image tags while still attempting every requested cleanup."""
        errors: list[tuple[str, Exception]] = []
        seen: set[str] = set()
        for image_name in image_names:
            if image_name is None or image_name in seen:
                continue
            seen.add(image_name)
            try:
                self.client.images.remove(image_name, force=True)
            except docker.errors.ImageNotFound:
                continue
            except Exception as exc:
                errors.append((image_name, exc))

        if errors:
            names = ", ".join(name for name, _ in errors)
            raise RuntimeError(
                f"Could not remove Docker images: {names}"
            ) from errors[0][1]

    def image_user(self, image_name: str) -> str | None:
        """Return the USER configured in an image, or None for root/unset."""
        try:
            image = self.client.images.get(image_name)
        except docker.errors.ImageNotFound:
            return None
        attrs = getattr(image, "attrs", None)
        if not isinstance(attrs, dict):
            return None
        user = (attrs.get("Config") or {}).get("User")
        if not isinstance(user, str):
            return None
        user = user.strip()
        if not user or user in {"0", "root", "0:0", "root:root"}:
            return None
        return user

    def image_exists(self, image_name: str) -> bool:
        try:
            self.client.images.get(image_name)
            return True
        except docker.errors.ImageNotFound:
            return False

    def image_derives_from(self, image_name: str, base_image_name: str) -> bool:
        """Return whether an image contains the current base filesystem layers.

        Docker does not invalidate an already-tagged derived image when its
        ``FROM`` tag moves. Comparing ordered RootFS layer prefixes catches that
        stale dependency without forcing unrelated task images to rebuild.
        Some test doubles and unusual image formats do not expose layer
        metadata; retain the legacy reuse behavior for those.
        """
        try:
            image = self.client.images.get(image_name)
            base_image = self.client.images.get(base_image_name)
        except docker.errors.ImageNotFound:
            return False

        image_attrs = getattr(image, "attrs", None)
        base_attrs = getattr(base_image, "attrs", None)
        if not isinstance(image_attrs, dict) or not isinstance(base_attrs, dict):
            return True

        image_layers = image_attrs.get("RootFS", {}).get("Layers")
        base_layers = base_attrs.get("RootFS", {}).get("Layers")
        if not isinstance(image_layers, list) or not isinstance(base_layers, list):
            return True
        if not image_layers or not base_layers:
            return True

        return image_layers[: len(base_layers)] == base_layers

    def ensure(
        self,
        task: TerminalWorldTask,
        *,
        base_image: str | None = None,
        visual_image: str | None = None,
        verifier_image: str | None = None,
        rebuild: bool = False,
        cleanup_on_failure: bool = False,
    ) -> VisualImageBuildResult:
        if task.environment_dir is None:
            raise FileNotFoundError(
                f"Task {task.task_id} does not contain environment/"
            )
        if not (task.environment_dir / "Dockerfile").is_file():
            raise FileNotFoundError(task.environment_dir / "Dockerfile")
        if not (self.visual_context / "Dockerfile.visual").is_file():
            raise FileNotFoundError(self.visual_context / "Dockerfile.visual")

        default_base, default_visual = self.default_image_names(task.task_id)
        base_image = base_image or default_base
        visual_image = visual_image or default_visual
        prepared_verifier = task.prepared_verifier_script()
        if prepared_verifier is not None:
            verifier_image = (
                verifier_image
                or self.default_verifier_image_name(task.task_id)
            )

        cleanup_image_names = (verifier_image, visual_image, base_image)

        def _build_owned_image(**kwargs: Any) -> tuple[Any, Any]:
            try:
                return _build_image(self.client.images, **kwargs)
            except BaseException as exc:
                if cleanup_on_failure:
                    try:
                        self.remove_images(cleanup_image_names)
                    except Exception as cleanup_exc:
                        add_note = getattr(exc, "add_note", None)
                        if add_note is not None:
                            add_note(f"Image cleanup also failed: {cleanup_exc}")
                raise

        base_built = rebuild or not self.image_exists(base_image)
        if base_built:
            _build_owned_image(
                path=str(task.environment_dir),
                tag=base_image,
                buildargs=self.proxy_settings.build_arguments(),
                rm=True,
                forcerm=True,
            )

        visual_exists = self.image_exists(visual_image)
        visual_built = (
            rebuild
            or base_built
            or not visual_exists
            or not self.image_derives_from(visual_image, base_image)
        )
        if visual_built:
            visual_buildargs = {
                "BASE_IMAGE": base_image,
                **self.proxy_settings.build_arguments(),
            }
            _build_owned_image(
                path=str(self.visual_context),
                dockerfile="Dockerfile.visual",
                tag=visual_image,
                buildargs=visual_buildargs,
                rm=True,
                forcerm=True,
            )

        verifier_built = False
        if prepared_verifier is not None:
            verifier_exists = self.image_exists(verifier_image)
            verifier_built = (
                rebuild
                or visual_built
                or not verifier_exists
                or not self.image_derives_from(verifier_image, visual_image)
            )
            if verifier_built:
                verifier_buildargs = {
                    "BASE_IMAGE": visual_image,
                    **self.proxy_settings.build_arguments(),
                }
                _build_owned_image(
                    path=str(task.verifier_dir),
                    tag=verifier_image,
                    buildargs=verifier_buildargs,
                    rm=True,
                    forcerm=True,
                )
        else:
            verifier_image = None

        return VisualImageBuildResult(
            task_id=task.task_id,
            base_image=base_image,
            visual_image=visual_image,
            verifier_image=verifier_image,
            base_built=base_built,
            visual_built=visual_built,
            verifier_built=verifier_built,
            base_user=self.image_user(base_image),
        )
