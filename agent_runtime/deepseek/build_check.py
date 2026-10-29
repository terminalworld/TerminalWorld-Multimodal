"""Image build gate: the bundled dsh boots the sealed profile.

Run once while building the DeepSeek agent image, so a missing runtime
executable or a patch the harness no longer accepts fails the build rather
than every episode. Uses the runtime's own containment patch, so what is
checked is exactly what an episode will launch.

Booting the profile has a second purpose. The bundled ``dsh`` is a
pkg-style single executable that unpacks its native addons (``sharp``, used
by the attachment store) into ``$HOME/.cache/pkg`` the first time they
load. The agent container runs on a read-only root with ``noexec`` tmpfs
mounts, where that unpacking cannot happen, so the build runs this boot
with the agent user's HOME and ships the populated cache inside the image.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from deepseek_harness import DeepSeekHarness
from deepseek_harness_runtime import bundled_runtime_path, resolve_bundled_launch_args
from tw_mm_agent.deepseek_profile import (
    DISABLED_ROWS,
    HARNESS_DEFAULT_MAX_IMAGES_PER_MESSAGE,
    render_profile_patch,
)

# Any value above the store's default proves the config key composes; the
# runtime derives the real ceiling from its frame budget per episode.
CHECK_MAX_IMAGES_PER_MESSAGE = HARNESS_DEFAULT_MAX_IMAGES_PER_MESSAGE * 4


def _row_blocks(dump: str) -> dict[str, str]:
    """Split a ``--dump-config`` listing into the text of each ``- id:`` row."""
    blocks: dict[str, str] = {}
    current: str | None = None
    for line in dump.splitlines():
        if line.startswith("- id: "):
            current = line[len("- id: "):].strip()
            blocks[current] = ""
        elif current is not None and not line.startswith("- "):
            blocks[current] += line + "\n"
    return blocks


def check_composition(home: Path, patch: Path) -> None:
    argv = [
        *resolve_bundled_launch_args(),
        "--profile",
        "sdk-minimal",
        "--patch",
        str(patch),
        "--dump-config",
    ]
    dump = subprocess.run(
        argv,
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "DSH_HOME": str(home)},
    ).stdout
    blocks = _row_blocks(dump)
    for row in DISABLED_ROWS:
        if row not in blocks:
            raise SystemExit(f"row {row} missing from the composed profile")
        if "disabled: true" not in blocks[row]:
            raise SystemExit(f"row {row} is still enabled in the composed profile")
    if "attachment-local" not in blocks:
        raise SystemExit("attachment store missing from the composed profile")
    if f"maxImagesPerMessage: {CHECK_MAX_IMAGES_PER_MESSAGE}" not in blocks["attachment-local"]:
        raise SystemExit("attachment store image ceiling missing from the composed profile")
    print("sealed sdk-minimal profile composes:", len(blocks), "rows,", len(DISABLED_ROWS), "disabled")


def boot_profile(home: Path, patch: Path) -> None:
    """Initialize the runtime once; no request is sent, so no key is needed."""
    os.environ.pop("DEEPSEEK_API_KEY", None)
    workspace = home / "workspace"
    workspace.mkdir()
    with DeepSeekHarness(
        profile="sdk-minimal",
        patches=(str(patch),),
        dsh_home=str(home),
        cwd=str(workspace),
        model="deepseek-flash",
        env={"DSH_HOME": str(home)},
    ):
        pass
    print("sealed sdk-minimal profile boots")


def main() -> None:
    print("dsh runtime:", bundled_runtime_path())
    with tempfile.TemporaryDirectory(prefix="dsh-build-check-") as temp:
        home = Path(temp)
        patch = home / "check.patch.yml"
        patch.write_text(
            render_profile_patch(
                system_prompt="build check",
                model="deepseek-flash",
                vision=True,
                max_images_per_message=CHECK_MAX_IMAGES_PER_MESSAGE,
            ),
            encoding="utf-8",
        )
        check_composition(home, patch)
        boot_profile(home, patch)
    cache = Path(os.environ["HOME"]) / ".cache" / "pkg"
    unpacked = [entry for entry in cache.iterdir() if entry.is_dir()] if cache.is_dir() else []
    if not unpacked:
        raise SystemExit(f"dsh unpacked no native addons under {cache}")
    print("native addon cache:", cache, len(unpacked), "entries")


if __name__ == "__main__":
    main()
