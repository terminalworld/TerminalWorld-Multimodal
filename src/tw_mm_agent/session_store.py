"""Keep an agent's conversation where a resumed episode can find it.

The provider CLI writes its own transcript inside the agent container's
tmpfs: Claude Code under ``CLAUDE_CONFIG_DIR/projects/<cwd>/<session>.jsonl``,
Codex under ``CODEX_HOME/sessions/.../rollout-...-<thread>.jsonl``. After
every turn the runtime appends whatever that transcript gained to a flat copy
in the host-mounted session directory, next to a manifest naming the
conversation and where the CLI keeps it.

A CLI that keeps a conversation as a directory of files, some rewritten in
place (Grok Build: ``GROK_HOME/sessions/<cwd>/<session>/``), is mirrored as a
tree instead (``DirectoryMirror``).

It has to be written as the episode goes: when an episode is interrupted the
conversation exists only in the CLI's memory, and by then the CLI may be gone
or the Docker daemon unreachable. Every episode keeps it, whatever its end;
the controller gzips it once the episode is over (``compress``) and unpacks
the copy it hands a resumed episode (``decompress``). ``restore`` puts the
transcript where the CLI looks for it, and the runtime resumes the same
conversation.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable


SESSION_DIR_ENV = "TW_MM_SESSION_DIR"
RESUME_SESSION_ENV = "TW_MM_RESUME_SESSION"
TRANSCRIPT = "transcript.jsonl"
MANIFEST = "manifest.json"
# DirectoryMirror's copy of the CLI's session directory, at its path under
# the CLI home.
TREE = "tree"
# The files compress() packed, so decompress() unpacks exactly those.
COMPRESSED = "compressed.json"


def session_directory() -> Path | None:
    value = os.environ.get(SESSION_DIR_ENV)
    return Path(value) if value else None


def resuming_session() -> bool:
    return os.environ.get(RESUME_SESSION_ENV) == "1"


def load_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


class SessionMirror:
    """Mirror one CLI transcript, found by its conversation id, after each turn."""

    def __init__(
        self,
        directory: Path,
        *,
        provider: str,
        conversation_id: str,
        home: Path,
        pattern: str,
        offset: int = 0,
        source: Path | None = None,
    ) -> None:
        self.directory = directory
        self.provider = provider
        self.conversation_id = conversation_id
        self.home = home
        self.pattern = pattern
        self.offset = offset
        self.source = source

    def _find_source(self) -> Path | None:
        matches = sorted(
            path for path in self.home.glob(self.pattern) if self.conversation_id in path.name
        )
        return matches[-1] if matches else None

    def sync(self, extra: dict[str, Any] | None = None) -> None:
        """Append what the transcript gained since the last sync."""
        if self.source is None:
            self.source = self._find_source()
            if self.source is None:
                return
        try:
            size = self.source.stat().st_size
        except OSError:
            return
        target = self.directory / TRANSCRIPT
        if size < self.offset:
            # Rewritten rather than appended to: start the copy over.
            self.offset = 0
            target.unlink(missing_ok=True)
        if size > self.offset:
            with self.source.open("rb") as source, target.open("ab") as copy:
                source.seek(self.offset)
                copy.write(source.read(size - self.offset))
            self.offset = size
        manifest = {
            "provider": self.provider,
            "conversation_id": self.conversation_id,
            "relative_path": str(self.source.relative_to(self.home)),
            "bytes": self.offset,
            "updated_at": time.time(),
            **(extra or {}),
        }
        temporary = self.directory / (MANIFEST + ".tmp")
        temporary.write_text(json.dumps(manifest), encoding="utf-8")
        temporary.replace(self.directory / MANIFEST)


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    temporary = directory / (MANIFEST + ".tmp")
    temporary.write_text(json.dumps(manifest), encoding="utf-8")
    temporary.replace(directory / MANIFEST)


def _same_tail(source: Path, copy: Path, size: int) -> bool:
    """Whether ``source`` still ends its first ``size`` bytes as ``copy`` does."""
    span = min(size, 4096)
    try:
        with source.open("rb") as a, copy.open("rb") as b:
            a.seek(size - span)
            b.seek(size - span)
            return a.read(span) == b.read(span)
    except OSError:
        return False


# SQLite databases are copied with the backup API, which gives a consistent
# copy of a database another process holds open; their journals are not
# copied (the backup includes what they hold).
SQLITE_SUFFIXES = (".sqlite", ".sqlite3", ".db")
SQLITE_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")


def _is_sqlite(path: Path) -> bool:
    return path.suffix in SQLITE_SUFFIXES


def _is_sqlite_side(path: Path) -> bool:
    return any(
        path.name.endswith(suffix) and path.name[: -len(suffix)].endswith(SQLITE_SUFFIXES)
        for suffix in SQLITE_SIDE_SUFFIXES
    )


def _backup_sqlite(source: Path, target: Path) -> None:
    import sqlite3

    origin = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        copy = sqlite3.connect(str(target))
        try:
            origin.backup(copy)
        finally:
            copy.close()
    finally:
        origin.close()


def _safe_relative(value: str) -> Path:
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise RuntimeError(f"Saved session path {relative} leaves the CLI home")
    return relative


Locate = Callable[[Path], list[Path]]


class TreeMirror:
    """Mirror the files a CLI keeps a conversation in, after each turn.

    ``locate(home)`` names them -- files or directories, relative to the CLI
    home -- and is asked again at every sync, so files the CLI creates later
    are picked up. They are copied to ``TREE/<same path>``. An append-only
    ``.jsonl`` gains only its new bytes, a SQLite database is copied with the
    backup API, any other changed file is copied again whole. The copies are
    world-writable: the runtime runs as the agent's UID, and the controller,
    another UID, packs them afterwards. Nothing outside what ``locate`` names
    is copied, so a home's config (and the API key in it) stays behind.
    """

    layout = "tree"

    def __init__(
        self,
        directory: Path,
        *,
        provider: str,
        conversation_id: str,
        home: Path,
        locate: Locate,
    ) -> None:
        self.directory = directory
        self.provider = provider
        self.conversation_id = conversation_id
        self.home = home
        self.locate = locate
        # Path relative to the home -> (size, mtime_ns) of the version last copied.
        self.copied: dict[str, tuple[int, int]] = {}
        self.roots: list[Path] = []
        # Syncs that failed: the copy is for a resume, never a reason to end
        # the episode, so a failure is counted and the next sync tries again.
        self.sync_errors = 0
        self.last_sync_error: str | None = None

    def _files(self) -> list[tuple[str, Path]]:
        found: dict[str, Path] = {}
        for root in self.roots:
            path = self.home / root
            candidates = sorted(path.rglob("*")) if path.is_dir() else [path]
            for candidate in candidates:
                if candidate.is_file() and not candidate.is_symlink() and not _is_sqlite_side(candidate):
                    found[str(candidate.relative_to(self.home))] = candidate
        return sorted(found.items())

    def _refresh_roots(self) -> None:
        for root in self.locate(self.home):
            relative = root.relative_to(self.home) if root.is_absolute() else root
            relative = _safe_relative(str(relative))
            if relative not in self.roots:
                self.roots.append(relative)

    def prime(self) -> None:
        """Take the files as they are now to be copied already (after a restore)."""
        self._refresh_roots()
        for key, path in self._files():
            stat = path.stat()
            self.copied[key] = (stat.st_size, stat.st_mtime_ns)

    def _mkdirs(self, path: Path) -> None:
        missing = []
        while not path.exists():
            missing.append(path)
            path = path.parent
        for directory in reversed(missing):
            directory.mkdir()
            directory.chmod(0o777)

    def _copy(self, path: Path, target: Path, previous: tuple[int, int] | None, size: int) -> None:
        if (
            previous is not None
            and path.suffix == ".jsonl"
            and size > previous[0]
            and target.is_file()
            and target.stat().st_size == previous[0]
            and _same_tail(path, target, previous[0])
        ):
            with path.open("rb") as source, target.open("ab") as copy:
                source.seek(previous[0])
                copy.write(source.read(size - previous[0]))
            return
        temporary = target.with_name(target.name + ".tmp")
        temporary.unlink(missing_ok=True)
        if _is_sqlite(path):
            _backup_sqlite(path, temporary)
        else:
            shutil.copyfile(path, temporary)
        temporary.chmod(0o666)
        temporary.replace(target)

    def _manifest_fields(self) -> dict[str, Any]:
        return {"paths": [str(root) for root in self.roots]}

    def sync(self, extra: dict[str, Any] | None = None) -> None:
        """Copy what the conversation's files gained or changed since the last sync.

        Never raises: a failed sync (a full disk, a database locked past its
        timeout) is counted and recorded in the next manifest written.
        """
        try:
            self._sync(extra)
        except Exception as exc:  # noqa: BLE001 - the episode must go on
            self.sync_errors += 1
            self.last_sync_error = f"{type(exc).__name__}: {exc}"

    def _sync(self, extra: dict[str, Any] | None) -> None:
        self._refresh_roots()
        if not self.roots:
            return
        tree = self.directory / TREE
        seen: set[str] = set()
        total = 0
        for key, path in self._files():
            seen.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue
            total += stat.st_size
            current = (stat.st_size, stat.st_mtime_ns)
            previous = self.copied.get(key)
            # A database changes without its own file changing (its journal
            # does), so it is copied at every sync.
            if previous == current and not _is_sqlite(path):
                continue
            target = tree / key
            self._mkdirs(target.parent)
            self._copy(path, target, previous, stat.st_size)
            self.copied[key] = current
        for key in set(self.copied) - seen:
            (tree / key).unlink(missing_ok=True)
            del self.copied[key]
        _write_manifest(
            self.directory,
            {
                "provider": self.provider,
                "conversation_id": self.conversation_id,
                "layout": self.layout,
                **self._manifest_fields(),
                "files": len(seen),
                "bytes": total,
                "updated_at": time.time(),
                **(
                    {"sync_errors": self.sync_errors, "last_sync_error": self.last_sync_error}
                    if self.sync_errors
                    else {}
                ),
                **(extra or {}),
            },
        )


class DirectoryMirror(TreeMirror):
    """Mirror one CLI session directory, found by its conversation id (Grok Build)."""

    layout = "directory"

    def __init__(
        self,
        directory: Path,
        *,
        provider: str,
        conversation_id: str,
        home: Path,
        pattern: str,
        source: Path | None = None,
    ) -> None:
        def locate(root: Path) -> list[Path]:
            if source is not None:
                return [source]
            matches = sorted(
                path
                for path in root.glob(pattern)
                if path.is_dir() and path.name == conversation_id
            )
            return matches[-1:]

        super().__init__(
            directory, provider=provider, conversation_id=conversation_id, home=home, locate=locate
        )

    def _manifest_fields(self) -> dict[str, Any]:
        return {"relative_path": str(self.roots[0])}


def _saved_relative_path(manifest: dict[str, Any]) -> Path:
    return _safe_relative(str(manifest["relative_path"]))


def restore_directory(
    directory: Path, home: Path, *, provider: str
) -> tuple[dict[str, Any], DirectoryMirror]:
    """Put a saved session directory back where the CLI keeps it; mirror it onward."""
    manifest = load_manifest(directory)
    if (
        manifest is None
        or manifest.get("provider") != provider
        or manifest.get("layout") != "directory"
    ):
        raise RuntimeError(f"No saved {provider} session to resume in {directory}")
    relative = _saved_relative_path(manifest)
    saved = directory / TREE / relative
    if not saved.is_dir():
        raise RuntimeError(f"The saved {provider} session has no files in {saved}")
    target = home / relative
    shutil.copytree(saved, target, dirs_exist_ok=True)
    mirror = DirectoryMirror(
        directory,
        provider=provider,
        conversation_id=str(manifest["conversation_id"]),
        home=home,
        pattern=str(relative.parent / "*"),
        source=target,
    )
    mirror.prime()
    return manifest, mirror


def restore_tree(
    directory: Path, home: Path, *, provider: str, locate: Locate
) -> tuple[dict[str, Any], TreeMirror]:
    """Put a saved TreeMirror copy back under the CLI home; mirror it onward.

    ``locate`` is the one the episode mirrored with; the saved paths are
    mirrored from the start whatever it finds.
    """
    manifest = load_manifest(directory)
    if manifest is None or manifest.get("provider") != provider or manifest.get("layout") != "tree":
        raise RuntimeError(f"No saved {provider} session to resume in {directory}")
    roots = [_safe_relative(str(value)) for value in manifest.get("paths") or []]
    if not roots:
        raise RuntimeError(f"The saved {provider} session names no files")
    for relative in roots:
        saved = directory / TREE / relative
        target = home / relative
        if saved.is_dir():
            shutil.copytree(saved, target, dirs_exist_ok=True)
        elif saved.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(saved, target)
    mirror = TreeMirror(
        directory,
        provider=provider,
        conversation_id=str(manifest["conversation_id"]),
        home=home,
        locate=locate,
    )
    mirror.roots = list(roots)
    mirror.prime()
    return manifest, mirror


def compress(directory: Path) -> int:
    """Gzip every saved file but the manifest; return how many were packed.

    Run by the controller once the episode is over. Each file is listed in
    COMPRESSED before its original goes, so an interrupted pass leaves every
    file readable.
    """
    if not directory.is_dir():
        return 0
    listing = directory / COMPRESSED
    try:
        packed: list[str] = json.loads(listing.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        packed = []
    count = 0
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = str(path.relative_to(directory))
        if path.parent == directory and path.name in {MANIFEST, COMPRESSED}:
            continue
        if relative in packed or relative.removesuffix(".gz") in packed:
            continue
        if path.name.endswith(".tmp"):
            continue
        packed_path = path.with_name(path.name + ".gz")
        temporary = path.with_name(path.name + ".gz.tmp")
        with path.open("rb") as source, gzip.open(temporary, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target, length=1 << 20)
        temporary.replace(packed_path)
        packed.append(relative)
        listing_temporary = directory / (COMPRESSED + ".tmp")
        listing_temporary.write_text(json.dumps(packed), encoding="utf-8")
        listing_temporary.replace(listing)
        path.unlink()
        count += 1
    return count


def decompress(directory: Path) -> int:
    """Undo ``compress``; return how many files were unpacked."""
    listing = directory / COMPRESSED
    try:
        packed: list[str] = json.loads(listing.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    count = 0
    for relative in packed:
        path = directory / relative
        if ".." in Path(relative).parts:
            continue
        packed_path = path.with_name(path.name + ".gz")
        if not packed_path.is_file():
            continue
        with gzip.open(packed_path, "rb") as source, path.open("wb") as target:
            shutil.copyfileobj(source, target, length=1 << 20)
        packed_path.unlink()
        count += 1
    listing.unlink()
    return count


def restore(directory: Path, home: Path, *, provider: str) -> tuple[dict[str, Any], SessionMirror]:
    """Put a saved transcript back where the CLI keeps it; mirror it onward."""
    manifest = load_manifest(directory)
    if manifest is None or manifest.get("provider") != provider:
        raise RuntimeError(f"No saved {provider} session to resume in {directory}")
    transcript = directory / TRANSCRIPT
    relative = _saved_relative_path(manifest)
    target = home / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    data = transcript.read_bytes()
    target.write_bytes(data)
    mirror = SessionMirror(
        directory,
        provider=provider,
        conversation_id=str(manifest["conversation_id"]),
        home=home,
        pattern=str(relative.parent / "*.jsonl"),
        offset=len(data),
        source=target,
    )
    return manifest, mirror
