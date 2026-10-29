"""Where an episode's output goes, and how to find episodes again.

Episodes live under ``<output_root>/<task_id>/<model_slug>/<run_id>/``. The
middle level groups every run of one model on one task, so a sweep over
several models keeps each model's runs apart without anyone having to open
``episode_result.json`` to tell them apart. The slug is the model id the
adapter was asked for, sanitized to a directory name; a run that names no
model gets ``<provider>-default``. It has to be decided before the episode
starts (agent mounts point into the run directory), so it is the requested
model, not whatever name the provider reports afterwards.

Runs written before the model level existed sit directly under the task
directory (``<task_id>/<run_id>/``). :func:`iter_run_dirs` returns both
shapes so an unmigrated output tree is still read in full.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterator

# The directory a run without a usable model name is filed under by the
# migration script; the runner itself never produces it.
UNCLASSIFIED_SLUG = "_unclassified"

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def model_slug(model: str | None, provider: str | None) -> str:
    """Directory name for one model, from the requested model id.

    ``claude-opus-5`` stays ``claude-opus-5``; anything that is not a safe
    path character becomes ``-``. With no model, the adapter's default model
    is in play, which is only identifiable through the provider.
    """
    if model:
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip("-.")
        if slug and not slug.startswith("_"):
            return slug
    if provider:
        base = re.sub(r"[^A-Za-z0-9_.-]+", "-", provider).strip("-.")
        if base:
            return f"{base}-default"
    raise ValueError("A model or a provider is required to name the run directory")


def agent_model_slug(agent: Any) -> str:
    """Slug for an adapter: its requested ``model``, else its ``provider``."""
    return model_slug(getattr(agent, "model", None), getattr(agent, "provider", None))


def run_directory(output_root: Path, task_id: str, slug: str, run_id: str) -> Path:
    return output_root / task_id / slug / run_id


def is_run_dir(path: Path) -> bool:
    """A run directory is named by its 32-hex run id or holds an episode log."""
    if not path.is_dir():
        return False
    return _RUN_ID_RE.match(path.name) is not None or (path / "logs").is_dir()


def iter_run_dirs(output_root: Path, task_ids: set[str] | None = None) -> Iterator[Path]:
    """Yield every run directory, in the new layout and the legacy one.

    ``<root>/<task>/<slug>/<run_id>`` and ``<root>/<task>/<run_id>`` are both
    returned; a task directory's non-run children are treated as model
    directories. Directories starting with ``_`` at the root (the batch
    ledger) are skipped; ``task_ids`` restricts the walk to those tasks.
    """
    if not output_root.is_dir():
        return
    for task_dir in sorted(output_root.iterdir()):
        if not task_dir.is_dir() or task_dir.name.startswith("_"):
            continue
        if task_ids is not None and task_dir.name not in task_ids:
            continue
        for child in sorted(task_dir.iterdir()):
            if is_run_dir(child):
                yield child
            elif child.is_dir():
                for run_dir in sorted(child.iterdir()):
                    if is_run_dir(run_dir):
                        yield run_dir
