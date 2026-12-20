"""Names for lost videos, read from a saved listing of folders.

A library is often backed up as an archive of its link folders, or its files
are copied somewhere with the title in the name. Long after TubeArchivist has
forgotten a video, such an archive still says which video ID had which date
and title. TubeSorter cannot and need not open the archive: its *listing*
(what ``tar -tv`` prints) is a small text file that carries all of it.

A listing file is put in ``DATA_DIR/name-lists/`` and imported from the
Recovery page. Three kinds of line are understood:

* a link, as a scan writes them or as older versions did::

      lrwxrwxrwx u/g 0 2026-04-01 15:57 ./Channel/2025-03-12 - Title/video.mp4 -> /…/UC…/VIDEOID.mp4
      … ./2016-01-10_-_Biology_Culture_Ideology/video.mp4 -> /…/UC…/VIDEOID.mp4

* a real file with the ID in its name::

      -rwxrwxrwx u/g 1931 2023-10-29 22:45 ./Channel/2023-10-30 Title/Title [VIDEOID].mp4
      … ./Channel/2021-03-17_Some_Title/Some_Title_VIDEOID_.mp4

* a JSON object per line, for an export of TubeArchivist's own records::

      {"video_id": "…", "channel_id": "UC…", "published": "2021-03-17", "title": "…", "channel_name": "…"}

Only text is taken in. Names become *suggestions* in the same store the
Wayback Machine lookup uses, so an investigation offers them and nothing is
renamed until a person accepts them. A better source is never overwritten by
a worse one (see ``wayback.source_rank``).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from . import recovered_channels as cases
from . import wayback
from .config import DATA_DIR, SOURCE_DIR
from .db import get_db
from .logging_util import log
from .recovery import make_source_lookup
from .utils import is_valid_youtube_id

NAME_LISTS_DIR = DATA_DIR / "name-lists"
_MAX_FILE_BYTES = 300 * 1024 * 1024
_FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()+,'-]{0,150}\.(txt|list|log|jsonl)$")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm")
# What ``tar -tv`` puts before a member name: type and mode, owner/group,
# size (or major,minor), date and time.
_TAR_LINE_RE = re.compile(
    r"^(?P<type>[-lhdbcpsDMCV])[-rwxsStT]{9}[.+]?\s+\S+\s+\d+(?:,\s*\d+)?\s+"
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+\d{2}:\d{2}(?::\d{2})?\s(?P<name>.*)$"
)
_OCTAL_RE = re.compile(rb"\\([0-7]{3})")
_BRACKET_ID_RE = re.compile(r"\s*\[([A-Za-z0-9_-]{11})\](?:\.f\d+)?$")
# "<Title_With_Underscores>_<id>_": the ID is the last eleven characters before
# the closing underscore. Underscores are legal inside an ID, so nothing more
# can be asked of what comes before it.
_UNDERSCORE_ID_RE = re.compile(r"([A-Za-z0-9_-]{11})_$")
_CHANNEL_SUFFIX_RE = re.compile(r"\s*\[UC[A-Za-z0-9_-]{22}\]$")
# Folder names carry the date first. Tried in this order, because the looser
# forms would also match the stricter ones.
_DATED = (
    (re.compile(r"^(\d{4}-\d{2}-\d{2}) - (.+)$"), False),
    (re.compile(r"^(\d{4}-\d{2}-\d{2})_-_(.+)$"), True),
    (re.compile(r"^(\d{4}-\d{2}-\d{2}) (.+)$"), False),
    (re.compile(r"^(\d{4}-\d{2}-\d{2})_(.+)$"), True),
)


class SavedNamesError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Name:
    video_id: str
    channel_id: str | None
    published: str | None
    title: str
    channel_name: str | None
    kind: str  # "snapshot", "snapshot_lossy" or "tubearchivist"
    listed_on: str | None = None
    # A second spelling of the ID to try when the first is not a download.
    other_id: str | None = None


def _unescape(text: str) -> str:
    """Undo the escapes ``tar`` prints for bytes outside plain ASCII."""
    if "\\" not in text:
        return text
    raw = _OCTAL_RE.sub(lambda match: bytes([int(match.group(1), 8)]), text.encode("utf-8"))
    for escaped, real in ((b"\\\\", b"\\"), (b"\\n", b"\n"), (b"\\t", b"\t")):
        raw = raw.replace(escaped, real)
    return raw.decode("utf-8", errors="replace")


def _dated(folder: str) -> tuple[str, str, bool] | None:
    """Split ``<date><separator><title>``; say whether the title lost its punctuation."""
    for pattern, lossy in _DATED:
        match = pattern.match(folder)
        if match:
            title = match.group(2).replace("_", " ") if lossy else match.group(2)
            return match.group(1), title, lossy
    return None


def _checked(published: str | None, title: str | None) -> tuple[str | None, str] | None:
    try:
        date = cases._validated_manual_published(published) if published else None
        name = cases._validated_manual_title(" ".join((title or "").split()))
    except cases.RecoveredChannelError:
        return None
    return (date, name) if name else None


def _channel_name(folder: str | None) -> str | None:
    if not folder or folder.startswith("#") or _CHANNEL_ID_RE.fullmatch(folder):
        return None
    name = _CHANNEL_SUFFIX_RE.sub("", folder).strip()
    return name or None


def _from_json(line: str) -> Name | str:
    try:
        data = json.loads(line)
    except ValueError:
        return "not_understood"
    if not isinstance(data, dict):
        return "not_understood"
    video_id = data.get("video_id") or data.get("youtube_id")
    if not isinstance(video_id, str) or not is_valid_youtube_id(video_id):
        return "no_video_id"
    channel_id = data.get("channel_id")
    if not isinstance(channel_id, str) or _CHANNEL_ID_RE.fullmatch(channel_id) is None:
        channel_id = None
    published = data.get("published")
    if isinstance(published, (int, float)) and published > 0:
        published = datetime.fromtimestamp(published, tz=timezone.utc).strftime("%Y-%m-%d")
    elif isinstance(published, str):
        published = published[:10]
    else:
        published = None
    checked = _checked(published, data.get("title") if isinstance(data.get("title"), str) else None)
    if checked is None:
        # A real title with a date we cannot read is still worth keeping.
        checked = _checked(None, data.get("title") if isinstance(data.get("title"), str) else None)
        if checked is None:
            return "no_name"
    channel_name = data.get("channel_name")
    return Name(
        video_id, channel_id, checked[0], checked[1],
        channel_name.strip() if isinstance(channel_name, str) and channel_name.strip() else None,
        "tubearchivist",
    )


def parse_line(line: str) -> Name | str:
    """Read one listing line. Returns a name, or the reason it holds none."""
    line = line.rstrip("\r\n")
    if not line.strip():
        return "blank"
    if line.lstrip().startswith("{"):
        return _from_json(line.strip())
    listed_on: str | None = None
    entry_type = ""
    name = line
    match = _TAR_LINE_RE.match(line)
    if match:
        entry_type, listed_on, name = match.group("type"), match.group("date"), match.group("name")
        if entry_type == "d":
            return "folder"
    target: str | None = None
    if " -> " in name and entry_type in ("l", ""):
        name, target = name.rsplit(" -> ", 1)
    elif entry_type == "h" and " link to " in name:
        name = name.rsplit(" link to ", 1)[0]
    member = PurePosixPath(_unescape(name).lstrip("/"))
    parts = [part for part in member.parts if part not in (".", "")]
    if not parts or not parts[-1].lower().endswith(_VIDEO_SUFFIXES):
        return "not_a_video"
    file_stem = PurePosixPath(parts[-1]).stem
    folders = parts[:-1]

    video_id: str | None = None
    other_id: str | None = None
    channel_id: str | None = None
    title_from_file: str | None = None
    if target is not None:
        link = PurePosixPath(_unescape(target))
        if is_valid_youtube_id(link.stem) and link.name.lower().endswith(_VIDEO_SUFFIXES):
            video_id = link.stem
        if _CHANNEL_ID_RE.fullmatch(link.parent.name or ""):
            channel_id = link.parent.name
        bracket = _BRACKET_ID_RE.search(file_stem)
        if bracket:
            title_from_file = file_stem[: bracket.start()]
            video_id = video_id or bracket.group(1)
    else:
        bracket = _BRACKET_ID_RE.search(file_stem)
        underscored = _UNDERSCORE_ID_RE.search(file_stem)
        if bracket:
            video_id = bracket.group(1)
            title_from_file = file_stem[: bracket.start()]
        elif underscored:
            video_id = underscored.group(1)
            # The tool that wrote these names dropped a leading "-" from some
            # IDs, which leaves ten real characters behind an underscore.
            other_id = "-" + video_id[1:] if video_id.startswith("_") else None
        elif is_valid_youtube_id(file_stem):
            video_id = file_stem
    if video_id is None or not is_valid_youtube_id(video_id):
        return "no_video_id"

    dated: tuple[str, str, bool] | None = None
    name_folder_index = -1
    for index in range(len(folders) - 1, -1, -1):
        dated = _dated(folders[index])
        if dated:
            name_folder_index = index
            break
    if dated is None and title_from_file:
        dated = _dated(title_from_file.strip())
        title_from_file = None
    if dated is None:
        return "no_name"
    published, title, lossy = dated
    if title_from_file and title_from_file.strip():
        # A file named "<title> [id]" keeps the title as it was downloaded;
        # the folder beside it may have been shortened.
        title, lossy = title_from_file.strip(), False
    checked = _checked(published, title)
    if checked is None:
        return "no_name"
    channel_folder = None
    if name_folder_index > 0:
        channel_folder = folders[0]
    elif name_folder_index == -1 and folders:
        channel_folder = folders[0]
    return Name(
        video_id, channel_id, checked[0], checked[1], _channel_name(channel_folder),
        "snapshot_lossy" if lossy else "snapshot", listed_on, other_id,
    )


def _store(conn: sqlite3.Connection, name: Name, label: str) -> str:
    """Keep one name; returns stored / updated / unchanged / kept_better."""
    assert name.channel_id is not None
    row = conn.execute(
        "SELECT title, published, kind FROM wayback_video_names WHERE channel_id = ? AND video_id = ?",
        (name.channel_id, name.video_id),
    ).fetchone()
    precision = "exact" if name.published else None
    if row is None:
        conn.execute(
            "INSERT INTO wayback_video_names (channel_id, video_id, title, published, "
            "published_precision, kind, source_label) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name.channel_id, name.video_id, name.title, name.published, precision, name.kind, label),
        )
        return "stored"
    if wayback.source_rank(row["kind"]) > wayback.source_rank(name.kind):
        return "kept_better"
    if (
        row["title"] == name.title
        and row["kind"] == name.kind
        and (row["published"] == name.published or name.published is None)
    ):
        return "unchanged"
    conn.execute(
        "UPDATE wayback_video_names SET title = ?, published = COALESCE(?, published), "
        "published_precision = COALESCE(?, published_precision), kind = ?, source_label = ?, "
        "title_capture = NULL, title_source_url = NULL WHERE channel_id = ? AND video_id = ?",
        (name.title, name.published, precision, name.kind, label, name.channel_id, name.video_id),
    )
    return "updated"


def _safe_file(file_name: object) -> Path:
    if not isinstance(file_name, str) or _FILE_NAME_RE.fullmatch(file_name) is None:
        raise SavedNamesError("Not a listing file name")
    path = NAME_LISTS_DIR / file_name
    try:
        state = os.lstat(path)
    except OSError:
        raise SavedNamesError("That listing file is not in the name-lists folder", 404) from None
    if not stat.S_ISREG(state.st_mode):
        raise SavedNamesError("A listing must be a plain file, not a link or folder")
    if state.st_size > _MAX_FILE_BYTES:
        raise SavedNamesError("That listing is too large to be a folder listing")
    return path


def import_lines(
    lines: Iterable[str],
    label: str,
    *,
    find_download: Callable[[str], Path | None] | None = None,
) -> dict[str, Any]:
    """Store every name in ``lines``; the counts say what happened to the rest."""
    lookup = find_download or make_source_lookup(SOURCE_DIR)
    outcome: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    channel_names: dict[str, Counter[str]] = {}
    channel_dates: dict[str, str] = {}
    total = 0
    with get_db() as conn:
        for line in lines:
            total += 1
            parsed = parse_line(line)
            if isinstance(parsed, str):
                skipped[parsed] += 1
                continue
            name = parsed
            if name.channel_id is None:
                # A real file says which video but not which channel; the
                # download folder does.
                found = lookup(name.video_id)
                if found is None and name.other_id:
                    found = lookup(name.other_id)
                    if found is not None:
                        name = Name(
                            name.other_id, None, name.published, name.title,
                            name.channel_name, name.kind, name.listed_on,
                        )
                channel = found.parent.name if found is not None else ""
                if _CHANNEL_ID_RE.fullmatch(channel) is None:
                    skipped["not_in_downloads"] += 1
                    continue
                name = Name(
                    name.video_id, channel, name.published, name.title,
                    name.channel_name, name.kind, name.listed_on,
                )
            outcome[_store(conn, name, label)] += 1
            if name.channel_name:
                channel_names.setdefault(name.channel_id, Counter())[name.channel_name] += 1
                if name.listed_on:
                    channel_dates[name.channel_id] = max(
                        channel_dates.get(name.channel_id, ""), name.listed_on
                    )
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        for channel_id, names in channel_names.items():
            seen = (channel_dates.get(channel_id) or "").replace("-", "") or today
            stamp = f"{seen}000000"
            for channel_name in names:
                existing = conn.execute(
                    "SELECT first_seen, last_seen FROM wayback_channel_names "
                    "WHERE channel_id = ? AND name = ?",
                    (channel_id, channel_name),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO wayback_channel_names (channel_id, name, first_seen, "
                        "last_seen, source_url) VALUES (?, ?, ?, ?, NULL)",
                        (channel_id, channel_name, stamp, stamp),
                    )
                else:
                    conn.execute(
                        "UPDATE wayback_channel_names SET first_seen = ?, last_seen = ? "
                        "WHERE channel_id = ? AND name = ?",
                        (min(existing["first_seen"], stamp), max(existing["last_seen"], stamp),
                         channel_id, channel_name),
                    )
        conn.commit()
    return {
        "lines": total,
        "names_new": outcome["stored"],
        "names_updated": outcome["updated"],
        "names_unchanged": outcome["unchanged"],
        "better_name_kept": outcome["kept_better"],
        "channels_named": len(channel_names),
        "skipped": dict(sorted(skipped.items())),
    }


def import_listing(file_name: object, actor: str | None = None) -> dict[str, Any]:
    path = _safe_file(file_name)
    label = path.stem
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        result = import_lines(handle, label)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO saved_name_sources (file_name, label, imported_at, imported_by, result_json) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?) ON CONFLICT(file_name) DO UPDATE SET "
            "label = excluded.label, imported_at = CURRENT_TIMESTAMP, "
            "imported_by = excluded.imported_by, result_json = excluded.result_json",
            (path.name, label, actor, json.dumps(result, sort_keys=True)),
        )
        conn.commit()
    log(
        f"📇 [SAVED NAMES] {path.name}: {result['names_new']} new and "
        f"{result['names_updated']} updated names from {result['lines']} lines."
    )
    return {"file": path.name, "label": label, **result}


def names_on_file() -> dict[str, int]:
    """How many videos of each channel have a suggested name, from any source."""
    with get_db() as conn:
        return {
            row["channel_id"]: int(row["total"])
            for row in conn.execute(
                "SELECT channel_id, COUNT(*) AS total FROM wayback_video_names GROUP BY channel_id"
            )
        }


def overview() -> dict[str, Any]:
    """The listing files waiting in the folder and what each import yielded."""
    with get_db() as conn:
        imported = {
            row["file_name"]: {
                "imported_at": row["imported_at"],
                "imported_by": row["imported_by"],
                "result": json.loads(row["result_json"]),
            }
            for row in conn.execute("SELECT * FROM saved_name_sources")
        }
        totals = conn.execute(
            "SELECT COUNT(*) AS names, COUNT(DISTINCT channel_id) AS channels "
            "FROM wayback_video_names WHERE kind IN ('snapshot', 'snapshot_lossy', 'tubearchivist')"
        ).fetchone()
    files: list[dict[str, Any]] = []
    try:
        entries = sorted(os.scandir(NAME_LISTS_DIR), key=lambda entry: entry.name.casefold())
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        raise SavedNamesError(f"The name-lists folder cannot be read: {exc}", 503) from exc
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        state = entry.stat(follow_symlinks=False)
        files.append({
            "name": entry.name,
            "usable": _FILE_NAME_RE.fullmatch(entry.name) is not None
            and state.st_size <= _MAX_FILE_BYTES,
            "size_bytes": state.st_size,
            "modified": datetime.fromtimestamp(state.st_mtime, tz=timezone.utc).isoformat(
                timespec="seconds"
            ),
            "imported": imported.get(entry.name),
        })
    return {
        "folder": str(NAME_LISTS_DIR),
        "files": files,
        "names": int(totals["names"]),
        "channels": int(totals["channels"]),
    }
