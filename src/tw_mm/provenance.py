"""Experiment provenance: what is needed to replay a run later.

Recorded into ``traj/episode_meta.json`` under ``experiment`` by the episode
runner. Everything here is best effort: a missing git binary or a docker
lookup failure degrades to ``None`` rather than failing an episode.
"""

from __future__ import annotations

import hashlib
import subprocess
from importlib import metadata
from pathlib import Path
from typing import Any


def code_provenance(repository_root: Path | None = None) -> dict[str, Any]:
    root = repository_root or Path(__file__).resolve().parents[2]
    info: dict[str, Any] = {"repository_root": str(root), "git_commit": None, "git_dirty": None}
    try:
        info["git_commit"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=root, capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        info["git_dirty"] = bool(status.strip())
    except Exception:
        pass
    try:
        info["package_version"] = metadata.version("terminalworld-mm")
    except Exception:
        info["package_version"] = None
    return info


def task_package_digest(task_dir: Path) -> str:
    """sha256 over every file of the task package, keyed by relative path."""
    digest = hashlib.sha256()
    for path in sorted(p for p in Path(task_dir).rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(task_dir)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def docker_image_ids(client: Any, names: list[str | None]) -> dict[str, str | None]:
    ids: dict[str, str | None] = {}
    for name in names:
        if not name:
            continue
        try:
            ids[name] = client.images.get(name).id
        except Exception:
            ids[name] = None
    return ids
