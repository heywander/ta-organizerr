"""Find and remove library folders that no longer hold anything of the library's.

When a channel's links move to another folder (a rename, a label, or a
recovered channel taking over), the scan removes the old links and every
directory that becomes empty. A directory that still holds some other file,
typically a poster or metadata file a media server wrote, stays behind as a
shell: a channel folder with no video in it.

A folder counts as a leftover only when its whole tree has **no symlink and
no media file**, and no channel is registered to it. Removing one deletes
only those stray files and the empty directories around them.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from .config import HIDDEN_DIR, TARGET_DIR
from .db import get_db
from .library_lock import LIBRARY_MUTATION_LOCK
from .logging_util import log


# Anything that could be a video or its sound is never treated as a stray file.
_MEDIA_SUFFIXES = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".3gp", ".flv", ".ts",
    ".mpg", ".mpeg", ".wmv", ".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac",
}
_MAX_ENTRIES = 20_000
_SAMPLE = 6


class LeftoverFolderError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _roots() -> dict[str, Path]:
    return {"target": TARGET_DIR, "hidden": HIDDEN_DIR}


def _registered_components() -> set[str]:
    """Folder names a channel or a recovered investigation is registered to."""
    with get_db() as conn:
        names = {
            row["storage_component"]
            for row in conn.execute(
                "SELECT storage_component FROM channel_identities "
                "WHERE storage_component IS NOT NULL"
            )
        }
        names.update(
            row["target_component"]
            for row in conn.execute("SELECT target_component FROM recovered_channel_cases")
        )
    return {name.casefold() for name in names if isinstance(name, str)}


def _inspect(folder: Path) -> dict[str, Any] | None:
    """Describe a folder's tree, or None when it is not a leftover."""
    files = 0
    size = 0
    directories = 0
    sample: list[str] = []
    seen = 0
    for current, dirs, names in os.walk(folder, followlinks=False):
        current_path = Path(current)
        for name in list(dirs):
            entry = current_path / name
            try:
                mode = os.lstat(entry).st_mode
            except OSError:
                return None
            if stat.S_ISLNK(mode):
                return None  # a link to a directory is still a link
            directories += 1
        for name in names:
            seen += 1
            if seen > _MAX_ENTRIES:
                return None
            entry = current_path / name
            try:
                info = os.lstat(entry)
            except OSError:
                return None
            if not stat.S_ISREG(info.st_mode):
                return None  # a symlink, or something that is not a plain file
            if entry.suffix.lower() in _MEDIA_SUFFIXES:
                return None
            files += 1
            size += info.st_size
            if len(sample) < _SAMPLE:
                sample.append(str(entry.relative_to(folder)))
    if files == 0:
        return None  # empty trees are removed by the scan itself
    return {"files": files, "size_bytes": size, "directories": directories, "sample": sample}


def find_leftover_folders() -> list[dict[str, Any]]:
    registered = _registered_components()
    found: list[dict[str, Any]] = []
    for label, root in _roots().items():
        try:
            entries = sorted(os.scandir(root), key=lambda entry: entry.name.casefold())
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name.casefold() in registered:
                continue
            details = _inspect(Path(entry.path))
            if details is not None:
                found.append({"root": label, "name": entry.name, **details})
    return found


def remove_leftover_folder(root_label: object, name: object, actor: str | None = None) -> dict[str, Any]:
    """Delete one leftover folder, after checking again that it still is one."""
    roots = _roots()
    if root_label not in roots:
        raise LeftoverFolderError("root must be target or hidden")
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise LeftoverFolderError("Not a folder name")
    root = roots[str(root_label)]
    folder = root / name
    with LIBRARY_MUTATION_LOCK:
        try:
            mode = os.lstat(folder).st_mode
        except FileNotFoundError:
            raise LeftoverFolderError("That folder no longer exists", 404) from None
        except OSError as exc:
            raise LeftoverFolderError(f"Could not read the folder: {exc}", 409) from exc
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise LeftoverFolderError("Only a real folder can be removed here", 409)
        if name.casefold() in _registered_components():
            raise LeftoverFolderError("A channel is registered to this folder", 409)
        details = _inspect(folder)
        if details is None:
            raise LeftoverFolderError(
                "This folder now holds a link or a media file, or is empty; it was left alone",
                409,
            )
        removed = 0
        try:
            for current, dirs, names in os.walk(folder, topdown=False, followlinks=False):
                current_path = Path(current)
                for filename in names:
                    entry = current_path / filename
                    info = os.lstat(entry)
                    # Checked again at the moment of deletion.
                    if not stat.S_ISREG(info.st_mode) or entry.suffix.lower() in _MEDIA_SUFFIXES:
                        raise LeftoverFolderError(
                            "The folder changed while it was being removed; stopped", 409
                        )
                    os.unlink(entry)
                    removed += 1
                for dirname in dirs:
                    os.rmdir(current_path / dirname)
            os.rmdir(folder)
        except OSError as exc:
            raise LeftoverFolderError(f"Could not finish removing the folder: {exc}", 409) from exc
    log(
        f"🧹 [MAINTENANCE] Removed leftover folder {root_label}/{name} "
        f"({removed} stray files) for {actor or 'an administrator'}."
    )
    return {"removed": True, "root": root_label, "name": name, "files": removed}
