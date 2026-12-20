"""Durable, read-only investigation and guarded organization of lost channels.

The source archive is immutable in this workflow.  Inspection delegates to the
same descriptor-safe Media Salvage diagnosis used by the interactive tool.
Organization publishes only a new symlink beneath ``TARGET_DIR`` and records
the result after the inspected source bytes have been re-verified.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import availability, channel_designation, channel_report, thumbnails
from . import db as db_module
from . import salvage
from .config import HIDDEN_DIR, HOST_SOURCE_BASE, SOURCE_DIR, TARGET_DIR
from .db import get_db
from .logging_util import log
from .library_lock import LIBRARY_MUTATION_LOCK
from .media_reservations import (
    MediaReservationConflict,
    media_mutation_guard,
    release_media,
    reserve_media,
)
from .utils import (
    NAME_FROM_FOLDER_NOTE,
    extract_id_from_filename,
    is_valid_youtube_id,
    is_video,
    path_in_allowed_tree,
    path_within,
    resolve_media_source,
    sanitize,
)


_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_NAME_LENGTH = 160
_MAX_BATCH = 500
_MAX_PAGE_SIZE = 500
_TERMINAL_JOB_STATES = {
    "completed", "partial", "failed", "cancelled", "interrupted"
}
_ACTIVE_JOB_STATES = {"queued", "running", "cancelling"}
_ORGANIZATION_SCOPES = {"approved", "likely_usable"}
_ATTACH_PLAN_TTL_SECONDS = 15 * 60

# A ``missing`` row in ``videos`` is only a note left by "Check for orphaned
# links" that a link's file could not be found at that moment. It owns
# nothing: TubeArchivist does not back it and no scan maintains it. Every
# ownership question below must ignore it, or one bad afternoon for the
# storage locks a channel out of Recovery for good.
_OWNER_ROWS = "(status IS NULL OR status != 'missing')"
# Names an existing library folder gives its videos: the layout a scan writes
# today, and the underscored one earlier versions wrote.
_FOLDER_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) - (.+)$")
_OLD_FOLDER_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_-_(.+)$")
_TRAILING_ID_RE = re.compile(r"\s*\[[A-Za-z0-9_-]{11}\]$")
_NAME_FROM_FOLDER_NOTE = NAME_FROM_FOLDER_NOTE

_runtime_lock = threading.RLock()
_threads: dict[str, threading.Thread] = {}
# Kind of each live worker. Inspections decode whole files and share a single
# decode worker, so they run one channel at a time in queue order; link
# publication is short and starts immediately.
_thread_kinds: dict[str, str] = {}
_QUEUE_ORDER = "COALESCE(queue_rank, 0), created_at, rowid"
_RECENT_JOB_DAYS = 14
_active_salvage_jobs: dict[str, str] = {}
_orphan_jobs_recovered = False


class RecoveredChannelError(RuntimeError):
    """An operator-facing workflow error with an HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class RecoveredChannelMutationError(OSError):
    """Raised when another workflow attempts to mutate immutable case media."""


def _ownership_rows(query: str) -> list[sqlite3.Row]:
    """Read recovery ownership without breaking pre-bootstrap utility callers.

    A few low-level recovery helpers are intentionally usable before the app
    has initialized its database.  An absent database, or an existing empty
    SQLite file with neither ownership table, therefore means that no case has
    claimed media yet.  All other database failures are allowed to propagate:
    treating a locked, unreadable, or corrupt ownership database as empty
    would make a mutating caller fail open.
    """
    try:
        os.lstat(db_module.DB_PATH)
    except FileNotFoundError:
        return []
    except OSError:
        # Permission and I/O failures are not proof that ownership is absent.
        raise

    try:
        with get_db() as conn:
            return list(conn.execute(query).fetchall())
    except sqlite3.OperationalError as exc:
        message = str(exc).strip().lower()
        missing_tables = {
            "no such table: recovered_channel_items",
            "no such table: videos",
        }
        if message in missing_tables:
            return []
        raise


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _decode_json(value: object, fallback: object) -> object:
    if not isinstance(value, str) or not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _event(
    conn: sqlite3.Connection,
    case_id: str,
    event: str,
    *,
    actor: str | None = None,
    item_id: str | None = None,
    details: object = None,
) -> None:
    conn.execute(
        """
        INSERT INTO recovered_channel_events
            (case_id, item_id, actor, event, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (case_id, item_id, actor, event, _json(details) if details is not None else None),
    )


def _validated_channel_id(value: object) -> str:
    if not isinstance(value, str) or _CHANNEL_ID_RE.fullmatch(value) is None:
        raise RecoveredChannelError(
            "source_channel_id must be an exact 24-character UC channel ID"
        )
    return value


def _validated_target_name(value: object) -> tuple[str, str]:
    if not isinstance(value, str):
        raise RecoveredChannelError("target_channel_name must be a string")
    name = value.strip()
    if not name or len(name) > _MAX_NAME_LENGTH:
        raise RecoveredChannelError(
            f"target_channel_name must contain 1 to {_MAX_NAME_LENGTH} characters"
        )
    if name.casefold().endswith("[recovered]"):
        name = name[: -len("[Recovered]")].rstrip()
    if not name:
        raise RecoveredChannelError("A channel name is required before [Recovered]")
    # This workflow promises the displayed name is the actual folder name.
    # Reject lossy input rather than silently changing the operator's choice.
    reserved_windows_names = {
        "con", "prn", "aux", "nul",
        *(f"com{number}" for number in range(1, 10)),
        *(f"lpt{number}" for number in range(1, 10)),
    }
    if (
        sanitize(name) != name
        or "\\" in name
        or name in {".", ".."}
        or name[-1] in {".", " "}
        or name.split(".", 1)[0].casefold() in reserved_windows_names
        or unicodedata.normalize("NFC", name) != name
    ):
        raise RecoveredChannelError(
            "target_channel_name contains characters that are unsafe in a folder name"
        )
    component = f"{name} [Recovered]"
    if sanitize(component) != component:
        raise RecoveredChannelError("The recovered channel folder name is unsafe")
    return name, component


_MAX_TITLE_LENGTH = 200
_MAX_NOTES_LENGTH = 2000
_MAX_URL_LENGTH = 2000
_MAX_LINK_LABEL_BYTES = 180
_PUBLISHED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TITLE_UNSAFE_RE = re.compile(r'[\\/:*?"<>|]')
_ITEM_METADATA_FIELDS = (
    "manual_title",
    "manual_published",
    "metadata_source_url",
    "metadata_notes",
)


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _validated_manual_title(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecoveredChannelError("manual_title must be a string or null")
    title = " ".join(unicodedata.normalize("NFC", value).split())
    if not title:
        return None
    if len(title) > _MAX_TITLE_LENGTH or _has_control_characters(title):
        raise RecoveredChannelError(
            f"manual_title must be 1 to {_MAX_TITLE_LENGTH} printable characters"
        )
    if not _title_component(title):
        raise RecoveredChannelError(
            "manual_title needs at least one character that can be used in a filename"
        )
    return title


def _validated_manual_published(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or _PUBLISHED_RE.fullmatch(value.strip()) is None:
        raise RecoveredChannelError("manual_published must be a YYYY-MM-DD date or null")
    text = value.strip()
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise RecoveredChannelError(
            "manual_published must be a real calendar date"
        ) from None
    return text


def _validated_metadata_url(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecoveredChannelError("metadata_source_url must be a string or null")
    url = value.strip()
    if not url:
        return None
    if (
        len(url) > _MAX_URL_LENGTH
        or _has_control_characters(url)
        or " " in url
        or not url.lower().startswith(("https://", "http://"))
    ):
        raise RecoveredChannelError(
            "metadata_source_url must be an http(s) URL without spaces"
        )
    return url


def _validated_metadata_notes(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecoveredChannelError("metadata_notes must be a string or null")
    notes = unicodedata.normalize("NFC", value).strip()
    if not notes:
        return None
    if len(notes) > _MAX_NOTES_LENGTH or any(
        _has_control_characters(line) for line in notes.splitlines()
    ):
        raise RecoveredChannelError(
            f"metadata_notes must be at most {_MAX_NOTES_LENGTH} printable characters"
        )
    return notes


def _title_component(title: str) -> str:
    """Render a manual title as one filename-safe fragment.

    Unicode is kept: a recovered title has no legacy ASCII layout to stay
    compatible with, and the exact video ID appended by the caller keeps the
    name unique. Only characters that are invalid on a common filesystem are
    replaced, and a leading or trailing dot or space is dropped.
    """
    text = _TITLE_UNSAFE_RE.sub("_", unicodedata.normalize("NFC", title))
    return text.strip(" .")


def _item_link_name(item: Any) -> str:
    """Filename of one recovered link inside its channel folder.

    Without manual metadata the link is the bare ``<video_id><suffix>``. With
    a title and/or date it becomes ``[<date> - ]<title> [<video_id>]<suffix>``;
    the bracketed ID stays last so every ownership check that parses the
    exact ID from a filename keeps working.
    """
    video_id = item["video_id"]
    suffix = item["suffix"]
    keys = item.keys() if hasattr(item, "keys") else ()
    title = item["manual_title"] if "manual_title" in keys else None
    published = item["manual_published"] if "manual_published" in keys else None
    parts: list[str] = []
    if isinstance(published, str) and _PUBLISHED_RE.fullmatch(published):
        parts.append(published)
    if isinstance(title, str) and title:
        component = _title_component(title)
        if component:
            parts.append(component)
    label = " - ".join(parts)
    while label and len(os.fsencode(label)) > _MAX_LINK_LABEL_BYTES:
        label = label[:-1]
    label = label.strip(" .")
    if not label:
        return f"{video_id}{suffix}"
    return f"{label} [{video_id}]{suffix}"


def _validated_existing_component(value: object) -> str:
    """Validate one exact, top-level component already present in Target."""
    if not isinstance(value, str):
        raise RecoveredChannelError("target_component must be a string")
    component = value.strip()
    if (
        not component
        or len(component) > _MAX_NAME_LENGTH + len(" [Recovered]")
        or sanitize(component) != component
        or component in {".", ".."}
        or "/" in component
        or "\\" in component
        or unicodedata.normalize("NFC", component) != component
    ):
        raise RecoveredChannelError("target_component is not a safe top-level folder name")
    return component


def _confirmed_recovered_component(
    conn: sqlite3.Connection,
    channel_id: str,
    component: str,
) -> str:
    """Apply only an administrator-confirmed designation to a case folder."""
    row = conn.execute(
        """
        SELECT designation, designation_confirmed_at
        FROM channel_identities WHERE channel_id = ?
        """,
        (channel_id,),
    ).fetchone()
    if row is None or not row["designation_confirmed_at"]:
        return component
    try:
        return channel_designation.component_for_designation(
            component, row["designation"]
        )
    except channel_designation.ChannelDesignationError as exc:
        raise RecoveredChannelError(
            f"The confirmed channel designation is invalid: {exc}", 409
        ) from exc


def _channel_root(channel_id: str) -> Path:
    channel_id = _validated_channel_id(channel_id)
    root = SOURCE_DIR / channel_id
    try:
        entry = os.lstat(root)
        canonical = root.resolve(strict=True)
    except OSError as exc:
        raise RecoveredChannelError(
            f"Source channel folder is not available: {exc}", 404
        ) from None
    if not stat.S_ISDIR(entry.st_mode) or stat.S_ISLNK(entry.st_mode):
        raise RecoveredChannelError(
            "Source channel entry must be a real directory, not a symlink", 400
        )
    if not path_within(canonical, (SOURCE_DIR,)):
        raise RecoveredChannelError("Source channel folder escaped SOURCE_DIR", 400)
    return root


def list_source_channels() -> list[dict[str, Any]]:
    """List raw channel directories without requiring TubeArchivist metadata.

    This deliberately inspects only the top level. Media discovery and ownership
    checks happen when an investigation is opened, rather than walking every
    archived video just to populate the channel picker.
    """
    try:
        with os.scandir(SOURCE_DIR) as entries:
            channel_ids = sorted(
                entry.name
                for entry in entries
                if _CHANNEL_ID_RE.fullmatch(entry.name)
                and entry.is_dir(follow_symlinks=False)
            )
    except OSError as exc:
        raise RecoveredChannelError(
            f"Could not read source channel folders: {exc}", 503
        ) from None
    with get_db() as conn:
        cases = {
            row["source_channel_id"]: row
            for row in conn.execute(
                "SELECT case_id, source_channel_id, target_channel_name, "
                "target_component FROM recovered_channel_cases"
            )
        }
        tracked = {
            row["channel_id"]: row["total"]
            for row in conn.execute(
                "SELECT channel_id, COUNT(*) AS total FROM videos "
                "WHERE channel_id IS NOT NULL GROUP BY channel_id"
            )
        }
        # Suggested names waiting for this channel's videos, from any source
        # (a saved folder listing, the Wayback Machine, YouTube).
        named = {
            row["channel_id"]: row["total"]
            for row in conn.execute(
                "SELECT channel_id, COUNT(*) AS total FROM wayback_video_names GROUP BY channel_id"
            )
        }
        known_names = {
            row["channel_id"]: row["name"]
            for row in conn.execute(
                "SELECT channel_id, name FROM wayback_channel_names ORDER BY last_seen"
            )
        }
        display_names = {
            row["channel_id"]: row["display_name"]
            for row in conn.execute(
                "SELECT channel_id, display_name FROM channel_identities "
                "WHERE display_name IS NOT NULL"
            )
        }
    return [
        {
            "source_channel_id": channel_id,
            "case_id": cases[channel_id]["case_id"] if channel_id in cases else None,
            "target_channel_name": (
                cases[channel_id]["target_channel_name"] if channel_id in cases else None
            ),
            "target_component": (
                cases[channel_id]["target_component"] if channel_id in cases else None
            ),
            "tracked_videos": tracked.get(channel_id, 0),
            "names_on_file": named.get(channel_id, 0),
            # What to call the folder in the picker before it has been named.
            "known_name": display_names.get(channel_id) or known_names.get(channel_id),
        }
        for channel_id in channel_ids
    ]


def _discover_channel(
    channel_id: str, *, exclude_library_owned: bool = True
) -> list[dict[str, Any]]:
    root = _channel_root(channel_id)
    # Recovery cases own only files that have no existing library owner. This
    # mirrors the Unindexed entry point and prevents an entire mixed raw channel
    # folder from accidentally claiming normal TubeArchivist-managed media.
    with get_db() as conn:
        owned_video_ids = {
            row["video_id"]
            for row in conn.execute(f"SELECT video_id FROM videos WHERE {_OWNER_ROWS}")
            if isinstance(row["video_id"], str)
        }
    found: list[dict[str, Any]] = []
    try:
        for current, dirs, names in os.walk(root, followlinks=False):
            current_path = Path(current)
            safe_dirs: list[str] = []
            for name in dirs:
                candidate = current_path / name
                try:
                    candidate_stat = os.lstat(candidate)
                except OSError:
                    continue
                if stat.S_ISDIR(candidate_stat.st_mode) and not stat.S_ISLNK(
                    candidate_stat.st_mode
                ):
                    safe_dirs.append(name)
            dirs[:] = safe_dirs
            for name in names:
                path = current_path / name
                if not is_video(path):
                    continue
                try:
                    file_stat = os.lstat(path)
                except OSError:
                    continue
                if not stat.S_ISREG(file_stat.st_mode) or stat.S_ISLNK(file_stat.st_mode):
                    continue
                if file_stat.st_size <= 0 or not path_within(path, (root,)):
                    continue
                video_id = extract_id_from_filename(path.name)
                if not video_id or not is_valid_youtube_id(video_id):
                    continue
                if exclude_library_owned and video_id in owned_video_ids:
                    continue
                found.append({
                    "video_id": video_id,
                    "source_path": str(path),
                    # The configured media allow-list is case-insensitive, but
                    # publication preserves the archive entry's exact suffix.
                    "suffix": path.suffix,
                    "size_bytes": file_stat.st_size,
                    "device": file_stat.st_dev,
                    "inode": file_stat.st_ino,
                    "mtime_ns": file_stat.st_mtime_ns,
                    "ctime_ns": file_stat.st_ctime_ns,
                })
    except OSError as exc:
        raise RecoveredChannelError(f"Could not scan source channel: {exc}", 503) from exc
    return sorted(found, key=lambda item: (item["video_id"], item["source_path"]))


def _drop_broken_link_note(conn: sqlite3.Connection, video_id: str) -> None:
    """Retire a "link was broken" note once a real owner takes the video."""
    conn.execute(
        "DELETE FROM videos WHERE video_id = ? AND status = 'missing'", (video_id,)
    )


def name_from_library_entry(relative_path: str) -> dict[str, str] | None:
    """Read a date and title back out of an existing library link.

    A scan names a video's folder ``2020-10-14 - Title`` and earlier versions
    wrote ``2020-10-14_-_Title_With_Underscores``. Recovered links carry the
    name in the file instead: ``2020-10-14 - Title [videoID].mp4``. Anything
    else, a bare video ID included, holds no name and returns ``None``.

    The title is what survived being a folder name, so punctuation the
    filesystem could not hold is already gone. It is a starting point the
    person can correct, not a quotation of the original.
    """
    path = Path(relative_path)
    candidates = [path.parent.name] if path.parent.name else []
    candidates.append(_TRAILING_ID_RE.sub("", path.stem))
    for candidate in candidates:
        match = _FOLDER_NAME_RE.match(candidate)
        title: str | None = match.group(2) if match else None
        if match is None:
            match = _OLD_FOLDER_NAME_RE.match(candidate)
            title = match.group(2).replace("_", " ") if match else None
        if match is None or title is None:
            continue
        try:
            published = _validated_manual_published(match.group(1))
            checked = _validated_manual_title(" ".join(title.split()))
        except RecoveredChannelError:
            continue
        if published and checked:
            return {"published": published, "title": checked}
    return None


def _nothing_to_investigate(channel_id: str, *, owned: bool = True) -> str:
    """Why the channel folder offered no file, in words a person can act on.

    ``owned=False`` describes pairing with an existing folder, which accepts
    files the library already records, so records are not a reason there.
    """
    records: dict[str, dict[str, Any]] = {}
    if owned:
        with get_db() as conn:
            records = {
                row["video_id"]: {"status": row["status"]}
                for row in conn.execute(
                    f"SELECT video_id, status FROM videos WHERE {_OWNER_ROWS}"
                )
                if isinstance(row["video_id"], str)
            }
    source = channel_report.describe_source(SOURCE_DIR / channel_id, records)
    return (
        channel_report.explain_nothing_free(source)
        + " \"What TubeSorter sees\" at the top of this page lists the details."
    )


def _case_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "case_id": row["case_id"],
        "source_channel_id": row["source_channel_id"],
        "target_channel_name": row["target_channel_name"],
        "target_component": row["target_component"],
        "target_folder_path": str(TARGET_DIR / row["target_component"]),
        "status": row["status"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _item_row(row: sqlite3.Row) -> dict[str, Any]:
    diagnosis = _decode_json(row["diagnosis_json"], None)
    findings: list[dict[str, Any]] = []
    if isinstance(diagnosis, dict) and isinstance(diagnosis.get("workflow_findings"), list):
        findings = diagnosis["workflow_findings"]
    if "source_channel_id" in row.keys() and "target_component" in row.keys():
        source_channel_id = row["source_channel_id"]
        target_component = row["target_component"]
    else:
        source_channel_id, target_component = _item_case_context(row["case_id"])
    link_state = _item_link_state(
        row,
        source_channel_id=source_channel_id,
        target_component=target_component,
    )
    return {
        "item_id": row["item_id"],
        "case_id": row["case_id"],
        "source_channel_id": source_channel_id,
        "video_id": row["video_id"],
        "source_path": row["source_path"],
        "filename": Path(row["source_path"]).name,
        "suffix": row["suffix"],
        "size_bytes": row["size_bytes"],
        "sha256": row["sha256"],
        "inspection_status": row["inspection_status"],
        "health_tier": row["health_tier"],
        "diagnosis": diagnosis,
        "findings": findings,
        "expected_duration_seconds": row["expected_duration_seconds"],
        "decision": row["decision"],
        "organized_path": row["organized_path"],
        "organized_at": row["organized_at"],
        "error": row["error"],
        "link_name": _item_link_name(row),
        "manual_title": row["manual_title"],
        "manual_published": row["manual_published"],
        "metadata_source_url": row["metadata_source_url"],
        "metadata_notes": row["metadata_notes"],
        # The title is what survived as a folder name, so a better one found
        # later (a Wayback copy of the page) may replace it.
        "name_from_folder": row["metadata_notes"] == _NAME_FROM_FOLDER_NOTE,
        # "prepared": a copy waits in TubeArchivist's import folder.
        "handback_status": row["handback_status"] if "handback_status" in row.keys() else None,
        "handback_error": row["handback_error"] if "handback_error" in row.keys() else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "reference_repair_count": (
            row["reference_repair_count"] if "reference_repair_count" in row.keys() else 0
        ),
        # The video's original picture, when one was saved from a backup.
        "thumbnail_url": (
            f"/api/recovery/channel-cases/thumbnails/{row['video_id']}"
            if thumbnails.saved_thumbnail(row["video_id"]) is not None
            else None
        ),
        "preview_url": "/api/recovery/preview?filepath=" + _quote_path(row["source_path"]),
        "preview_audio_url": "/api/recovery/preview-audio?filepath=" + _quote_path(row["source_path"]),
        **link_state,
    }


def _item_case_context(case_id: str) -> tuple[str | None, str | None]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT source_channel_id, target_component "
            "FROM recovered_channel_cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
    if row is None:
        return None, None
    return row["source_channel_id"], row["target_component"]


def _item_link_state(
    row: sqlite3.Row,
    *,
    source_channel_id: str | None,
    target_component: str | None,
) -> dict[str, Any]:
    source = Path(row["source_path"])
    try:
        link_target: str | None = str(
            HOST_SOURCE_BASE / source.relative_to(SOURCE_DIR)
        )
    except ValueError:
        link_target = None
    filename = _item_link_name(row)
    planned_path = (
        TARGET_DIR / target_component / filename
        if isinstance(target_component, str)
        else None
    )
    organized = (
        Path(row["organized_path"])
        if isinstance(row["organized_path"], str)
        else None
    )
    if isinstance(source_channel_id, str):
        source_error = _fingerprint_error(row, source_channel_id)
    else:
        source_error = "Recovered case channel context is unavailable"
    expected_path = organized or planned_path
    owner_valid = bool(
        organized is not None
        and "recovered_owner_status" in row.keys()
        and row["recovered_owner_status"] == "recovered"
        and row["recovered_owner_symlink"] == str(organized)
    )
    actual_target: str | None = None
    if organized is None:
        status_value = "unorganized"
    elif not isinstance(target_component, str):
        status_value = "unsafe"
    else:
        managed_root: Path | None = None
        relative_entry: Path | None = None
        for root in (TARGET_DIR, HIDDEN_DIR):
            try:
                relative = organized.relative_to(root / target_component)
            except ValueError:
                continue
            if relative.parts and all(part not in {"", ".", ".."} for part in relative.parts):
                managed_root = root
                relative_entry = relative
                break
        if managed_root is None or relative_entry is None:
            status_value = "unsafe"
        else:
            entry_state, parent_status = _read_managed_nested_link_state(
                managed_root, target_component, relative_entry
            )
            if parent_status is not None:
                status_value = parent_status
            elif entry_state is None:
                status_value = "missing"
            elif entry_state["mode"] == stat.S_IFLNK:
                actual_target = entry_state["target"]
                resolved_target = resolve_media_source(organized)
                if (
                    actual_target != link_target
                    and (resolved_target is None or Path(resolved_target) != source)
                ):
                    status_value = "wrong_symlink"
                elif source_error is not None:
                    status_value = "source_invalid"
                else:
                    status_value = "healthy"
            elif entry_state["mode"] == stat.S_IFREG:
                status_value = "unexpected_real_file"
            else:
                status_value = "unsafe"
    if organized is not None and status_value == "healthy" and not owner_valid:
        status_value = "owner_invalid"
    owner_error = (
        None
        if owner_valid or organized is None
        else "The recovered videos row no longer owns this exact organized path"
    )
    direct_managed_path = bool(
        organized is not None
        and isinstance(target_component, str)
        and any(
            organized == root / target_component / filename
            for root in (TARGET_DIR, HIDDEN_DIR)
        )
    )
    repairable = bool(
        status_value == "missing"
        and direct_managed_path
        and owner_valid
        and source_error is None
        and isinstance(row["sha256"], str)
        and _SHA256_RE.fullmatch(row["sha256"]) is not None
        and link_target is not None
    )
    return {
        "link_status": status_value,
        "repairable_link": repairable,
        "expected_organized_path": str(expected_path) if expected_path else None,
        "link_target": link_target,
        "actual_link_target": actual_target,
        "source_integrity_error": source_error,
        "database_owner_valid": owner_valid,
        "database_owner_error": owner_error,
    }


def _repair_needed_count(
    conn: sqlite3.Connection, case: sqlite3.Row
) -> int:
    rows = conn.execute(
        """
        SELECT i.*, v.status AS recovered_owner_status,
               v.symlink AS recovered_owner_symlink
        FROM recovered_channel_items AS i
        LEFT JOIN videos AS v ON v.video_id = i.video_id
        WHERE i.case_id = ? AND i.organized_path IS NOT NULL
        """,
        (case["case_id"],),
    ).fetchall()
    return sum(
        1
        for row in rows
        if _item_link_state(
            row,
            source_channel_id=case["source_channel_id"],
            target_component=case["target_component"],
        )["repairable_link"]
    )


def _quote_path(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _job_row(row: sqlite3.Row) -> dict[str, Any]:
    payload = _decode_json(row["payload_json"], {})
    scope = None
    if isinstance(payload, dict):
        if row["kind"] == "organize":
            scope = payload.get("scope", "approved")
        elif row["kind"] == "inspect":
            # ``linked`` checks videos that already have a link in the library.
            scope = payload.get("scope", "unpublished")
        else:
            scope = payload.get("scope")
    return {
        "job_id": row["job_id"],
        "case_id": row["case_id"],
        "kind": row["kind"],
        "status": row["status"],
        "current": row["current"],
        "total": row["total"],
        "success_count": row["success_count"],
        "fail_count": row["fail_count"],
        "cancel_requested": bool(row["cancel_requested"]),
        "error": row["error"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "scope": scope,
        "queue_position": None,
        "queue_length": None,
    }


def _queued_inspection_ids(conn: sqlite3.Connection) -> list[str]:
    return [
        row["job_id"]
        for row in conn.execute(
            "SELECT job_id FROM recovered_channel_jobs "
            f"WHERE kind = 'inspect' AND status = 'queued' ORDER BY {_QUEUE_ORDER}"
        )
    ]


def _job_with_queue(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a job and, while it waits, where it stands in the queue."""
    job = _job_row(row)
    if row["kind"] == "inspect" and row["status"] == "queued":
        queued = _queued_inspection_ids(conn)
        if row["job_id"] in queued:
            job["queue_position"] = queued.index(row["job_id"]) + 1
            job["queue_length"] = len(queued)
    return job


def _inspection_worker_alive() -> bool:
    with _runtime_lock:
        return any(
            _thread_kinds.get(job_id) == "inspect"
            for job_id in _threads
        )


def inspection_active() -> bool:
    """Whether a channel inspection is running or waiting in the queue."""
    if _inspection_worker_alive():
        return True
    with get_db() as conn:
        return bool(_queued_inspection_ids(conn))


def _dispatch_inspections(raise_for: str | None = None) -> None:
    """Start the next queued inspection when no inspection is running.

    Called after a job is queued, after a worker ends, and after startup
    recovery. ``raise_for`` names the job whose own start failure the caller
    must report; a failure to start any other queued job is logged and the
    next one is tried, so one bad job cannot stall the queue.
    """
    while True:
        with _runtime_lock:
            if _inspection_worker_alive():
                return
            with get_db() as conn:
                queued = _queued_inspection_ids(conn)
            if not queued:
                return
            job_id = queued[0]
            try:
                _launch(job_id, run_inspection_job, kind="inspect")
                return
            except RecoveredChannelError as exc:
                if job_id == raise_for:
                    raise
                log(
                    f"❌ [RECOVERED CHANNEL] Queued inspection {job_id} could not "
                    f"start: {exc}"
                )


def _recover_orphaned_jobs() -> None:
    global _orphan_jobs_recovered
    with _runtime_lock:
        if _orphan_jobs_recovered:
            return
        live_ids = {job_id for job_id, thread in _threads.items() if thread.is_alive()}
        with get_db() as conn:
            rows = conn.execute(
                "SELECT job_id, case_id, kind, status, started_at "
                "FROM recovered_channel_jobs "
                "WHERE status IN ('queued', 'running', 'cancelling')"
            ).fetchall()
            for row in rows:
                if row["job_id"] in live_ids:
                    continue
                if (
                    row["kind"] == "inspect"
                    and row["status"] == "queued"
                    and row["started_at"] is None
                ):
                    # Never started: it is still simply waiting its turn, so
                    # it keeps its place and resumes below.
                    continue
                conn.execute(
                    """
                    UPDATE recovered_channel_jobs
                    SET status = 'interrupted', completed_at = ?,
                        error = 'Server restarted before the job completed'
                    WHERE job_id = ?
                    """,
                    (_now(), row["job_id"]),
                )
                if row["kind"] == "inspect":
                    conn.execute(
                        """
                        UPDATE recovered_channel_items
                        SET inspection_status = 'pending', decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END,
                            error = 'Inspection was interrupted; resume the case',
                            updated_at = CURRENT_TIMESTAMP
                        WHERE case_id = ? AND inspection_status = 'inspecting'
                        """,
                        (row["case_id"],),
                    )
                _event(
                    conn,
                    row["case_id"],
                    "job_interrupted",
                    details={"job_id": row["job_id"], "kind": row["kind"]},
                )
            conn.commit()
        _orphan_jobs_recovered = True
    try:
        _dispatch_inspections()
    except Exception as exc:  # noqa: BLE001 — recovery must not block readers
        log(f"❌ [RECOVERED CHANNEL] Could not resume the inspection queue: {exc}")


def resume_job_queue() -> None:
    """Startup hook: interrupt orphaned work and restart the waiting queue."""
    _recover_orphaned_jobs()


def _require_case(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM recovered_channel_cases WHERE case_id = ?", (case_id,)
    ).fetchone()
    if row is None:
        raise RecoveredChannelError("Recovered channel case not found", 404)
    return row


def _target_component_collision(
    conn: sqlite3.Connection,
    component: str,
    *,
    exclude_case_id: str | None = None,
) -> str | None:
    folded = unicodedata.normalize("NFC", component).casefold()
    rows = conn.execute(
        "SELECT case_id, target_component FROM recovered_channel_cases"
    ).fetchall()
    for row in rows:
        if row["case_id"] == exclude_case_id:
            continue
        if unicodedata.normalize("NFC", row["target_component"]).casefold() == folded:
            return f"Recovered case {row['case_id']} already owns that target name"
    for row in conn.execute(
        "SELECT DISTINCT channel FROM videos WHERE channel IS NOT NULL"
    ):
        if unicodedata.normalize("NFC", row["channel"]).casefold() == folded:
            return "An existing library channel already owns that target name"
    if TARGET_DIR.is_dir():
        try:
            for entry in TARGET_DIR.iterdir():
                if unicodedata.normalize("NFC", entry.name).casefold() != folded:
                    continue
                if entry.name == component:
                    # The exact empty directory may have been prepared by the
                    # operator for this new case; create_case validates emptiness.
                    continue
                return "A case-insensitive target folder collision already exists"
        except OSError as exc:
            return f"Could not validate target folder names: {exc}"
    return None


def _require_item(
    conn: sqlite3.Connection, case_id: str, item_id: str
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM recovered_channel_items WHERE case_id = ? AND item_id = ?",
        (case_id, item_id),
    ).fetchone()
    if row is None:
        raise RecoveredChannelError("Recovered channel item not found", 404)
    return row


def _active_job(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM recovered_channel_jobs
        WHERE case_id = ? AND status IN ('queued', 'running', 'cancelling')
        ORDER BY created_at DESC LIMIT 1
        """,
        (case_id,),
    ).fetchone()


def _active_reference_repair(conn: sqlite3.Connection, case_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM recovered_media_repairs WHERE case_id=? "
        "AND status IN ('queued','running','cancelling','adopting','restoring') LIMIT 1",
        (case_id,),
    ).fetchone() is not None


def _insert_discovered(
    conn: sqlite3.Connection, case_id: str, discovered: list[dict[str, Any]]
) -> None:
    for item in discovered:
        existing = conn.execute(
            """
            SELECT * FROM recovered_channel_items
            WHERE case_id = ? AND source_path = ?
            """,
            (case_id, item["source_path"]),
        ).fetchone()
        fingerprint = tuple(
            item[name]
            for name in ("size_bytes", "device", "inode", "mtime_ns", "ctime_ns")
        )
        if existing is None:
            conn.execute(
                """
                INSERT INTO recovered_channel_items
                    (item_id, case_id, video_id, source_path, suffix,
                     size_bytes, device, inode, mtime_ns, ctime_ns)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    secrets.token_hex(12),
                    case_id,
                    item["video_id"],
                    item["source_path"],
                    item["suffix"],
                    *fingerprint,
                ),
            )
            continue
        previous = tuple(
            existing[name]
            for name in ("size_bytes", "device", "inode", "mtime_ns", "ctime_ns")
        )
        if fingerprint != previous and not existing["organized_path"]:
            conn.execute(
                """
                UPDATE recovered_channel_items
                SET video_id = ?, suffix = ?, size_bytes = ?, device = ?, inode = ?,
                    mtime_ns = ?, ctime_ns = ?, sha256 = NULL,
                    inspection_status = 'pending', health_tier = NULL,
                    diagnosis_json = NULL, decision = 'pending',
                    error = 'Source changed; inspection is required again',
                    updated_at = CURRENT_TIMESTAMP
                WHERE item_id = ?
                """,
                (
                    item["video_id"],
                    item["suffix"],
                    *fingerprint,
                    existing["item_id"],
                ),
            )


def _sync_case_inventory(case_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        case = _require_case(conn, case_id)
        channel_id = case["source_channel_id"]
    discovered = _discover_channel(channel_id)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_case(conn, case_id)
        if _active_reference_repair(conn, case_id):
            raise RecoveredChannelError(
                "Wait for the active reference repair before syncing inventory", 409
            )
        _insert_discovered(conn, case_id, discovered)
        current_paths = {item["source_path"] for item in discovered}
        existing = conn.execute(
            "SELECT item_id, source_path, organized_path FROM recovered_channel_items "
            "WHERE case_id = ?",
            (case_id,),
        ).fetchall()
        for row in existing:
            if row["source_path"] in current_paths or row["organized_path"]:
                continue
            conn.execute(
                """
                UPDATE recovered_channel_items
                SET inspection_status = 'inconclusive', health_tier = 'inconclusive',
                    decision = 'pending', error = 'Source file is no longer present',
                    updated_at = CURRENT_TIMESTAMP
                WHERE item_id = ?
                """,
                (row["item_id"],),
            )
        cursor = conn.execute(
            "UPDATE recovered_channel_cases SET updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
            (case_id,),
        )
        conn.commit()
    return discovered


def _attach_collision_error(
    conn: sqlite3.Connection, channel_id: str, component: str
) -> str | None:
    folded = unicodedata.normalize("NFC", component).casefold()
    for case in conn.execute(
        "SELECT case_id, source_channel_id, target_component FROM recovered_channel_cases"
    ):
        if (
            case["source_channel_id"] == channel_id
            or unicodedata.normalize("NFC", case["target_component"]).casefold() == folded
        ):
            return f"Recovered case {case['case_id']} already owns this channel or target folder"
    for identity in conn.execute(
        "SELECT channel_id, storage_component FROM channel_identities "
        "WHERE storage_component IS NOT NULL AND channel_id <> ?",
        (channel_id,),
    ):
        if unicodedata.normalize("NFC", identity["storage_component"]).casefold() == folded:
            return f"Channel {identity['channel_id']} already owns this target folder"
    for foreign in conn.execute(
        "SELECT DISTINCT channel_id, channel FROM videos "
        "WHERE channel IS NOT NULL AND channel_id IS NOT NULL AND channel_id <> ?",
        (channel_id,),
    ):
        if unicodedata.normalize("NFC", foreign["channel"]).casefold() == folded:
            return f"Channel {foreign['channel_id']} already owns media in this target folder"
    return None


def _translate_attach_target(path: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    if path_within(absolute, (SOURCE_DIR,), follow_symlinks=False):
        return absolute
    for prefix in (HOST_SOURCE_BASE, Path("/mnt/user/tubearchives/bp")):
        try:
            return SOURCE_DIR / absolute.relative_to(prefix)
        except ValueError:
            continue
    return absolute


def _attach_scan(
    channel_id: str,
    component: str,
    *,
    discovered: list[dict[str, Any]] | None = None,
    owners: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Inventory an existing target tree without following directory links."""
    channel_id = _validated_channel_id(channel_id)
    component = _validated_existing_component(component)
    folder = TARGET_DIR / component
    try:
        folder_stat = os.lstat(folder)
    except FileNotFoundError:
        raise RecoveredChannelError("The selected Target folder does not exist", 404) from None
    except OSError as exc:
        raise RecoveredChannelError(f"Could not inspect the selected Target folder: {exc}", 409) from exc
    if stat.S_ISLNK(folder_stat.st_mode) or not stat.S_ISDIR(folder_stat.st_mode):
        raise RecoveredChannelError("The selected Target entry must be a real directory", 409)
    if not path_in_allowed_tree(folder, (TARGET_DIR,)):
        raise RecoveredChannelError("The selected Target folder escaped TARGET_DIR", 409)

    source_items = list(
        discovered
        if discovered is not None
        else _discover_channel(channel_id, exclude_library_owned=False)
    )
    source_by_path = {str(Path(item["source_path"])): item for item in source_items}
    source_by_id: dict[str, list[dict[str, Any]]] = {}
    for item in source_items:
        source_by_id.setdefault(item["video_id"], []).append(item)
    if owners is None:
        with get_db() as conn:
            owners = {
                row["video_id"]: dict(row)
                for row in conn.execute(
                    "SELECT video_id, channel_id, channel, symlink, status FROM videos "
                    f"WHERE {_OWNER_ROWS}"
                )
                if isinstance(row["video_id"], str)
            }

    exact_links: dict[str, list[dict[str, Any]]] = {}
    foreign_links: list[dict[str, Any]] = []
    broken_links: list[dict[str, Any]] = []
    unsafe_entries: list[dict[str, Any]] = []
    real_media: list[dict[str, Any]] = []
    unrelated_files: list[dict[str, Any]] = []
    snapshot_entries: list[dict[str, Any]] = []
    try:
        for current, dirs, names in os.walk(folder, followlinks=False):
            current_path = Path(current)
            safe_dirs: list[str] = []
            for name in dirs:
                entry_path = current_path / name
                relative = str(entry_path.relative_to(folder))
                entry_stat = os.lstat(entry_path)
                snapshot_entries.append({
                    "path": relative,
                    "mode": stat.S_IFMT(entry_stat.st_mode),
                    "device": entry_stat.st_dev,
                    "inode": entry_stat.st_ino,
                    "mtime_ns": entry_stat.st_mtime_ns,
                    "target": os.readlink(entry_path) if stat.S_ISLNK(entry_stat.st_mode) else None,
                })
                if stat.S_ISDIR(entry_stat.st_mode) and not stat.S_ISLNK(entry_stat.st_mode):
                    safe_dirs.append(name)
                else:
                    unsafe_entries.append({"path": str(entry_path), "reason": "directory entry is not a real directory"})
            dirs[:] = safe_dirs
            for name in names:
                entry_path = current_path / name
                relative = str(entry_path.relative_to(folder))
                entry_stat = os.lstat(entry_path)
                raw_target = os.readlink(entry_path) if stat.S_ISLNK(entry_stat.st_mode) else None
                snapshot_entries.append({
                    "path": relative,
                    "mode": stat.S_IFMT(entry_stat.st_mode),
                    "device": entry_stat.st_dev,
                    "inode": entry_stat.st_ino,
                    "mtime_ns": entry_stat.st_mtime_ns,
                    "target": raw_target,
                })
                if stat.S_ISREG(entry_stat.st_mode):
                    record = {"path": str(entry_path), "size_bytes": entry_stat.st_size}
                    (real_media if is_video(entry_path) else unrelated_files).append(record)
                    continue
                if not stat.S_ISLNK(entry_stat.st_mode) or raw_target is None:
                    unsafe_entries.append({"path": str(entry_path), "reason": "entry is neither a regular file nor a symlink"})
                    continue
                raw_path = Path(raw_target)
                if not raw_path.is_absolute():
                    raw_path = entry_path.parent / raw_path
                translated = _translate_attach_target(raw_path)
                target_id = extract_id_from_filename(translated.name) if translated else None
                record = {
                    "path": str(entry_path),
                    "relative_path": relative,
                    "raw_target": raw_target,
                    "translated_target": str(translated) if translated else None,
                    "video_id": target_id,
                }
                source_item = source_by_path.get(str(translated)) if translated else None
                if source_item is None:
                    if target_id in source_by_id:
                        record["reason"] = "target path does not identify the selected source file exactly"
                        broken_links.append(record)
                    else:
                        record["reason"] = "target does not belong to the selected raw channel inventory"
                        foreign_links.append(record)
                    continue
                try:
                    current_source = os.lstat(source_item["source_path"])
                except OSError:
                    record["reason"] = "source target is missing"
                    broken_links.append(record)
                    continue
                observed = (
                    current_source.st_size,
                    current_source.st_dev,
                    current_source.st_ino,
                    current_source.st_mtime_ns,
                    current_source.st_ctime_ns,
                )
                expected = tuple(
                    source_item[key]
                    for key in ("size_bytes", "device", "inode", "mtime_ns", "ctime_ns")
                )
                if not stat.S_ISREG(current_source.st_mode) or observed != expected:
                    record["reason"] = "source target changed during inventory"
                    broken_links.append(record)
                    continue
                record["size_bytes"] = current_source.st_size
                exact_links.setdefault(source_item["video_id"], []).append(record)
    except OSError as exc:
        raise RecoveredChannelError(f"Could not scan the existing Target folder: {exc}", 409) from exc

    attachable: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    tracked: list[dict[str, Any]] = []
    source_only: list[dict[str, Any]] = []
    for item in source_items:
        video_id = item["video_id"]
        links = exact_links.get(video_id, [])
        owner = owners.get(video_id)
        if owner is not None:
            tracked.append({
                "video_id": video_id,
                "source_path": item["source_path"],
                "link_paths": [link["path"] for link in links],
                "owner_channel_id": owner.get("channel_id"),
                "owner_path": owner.get("symlink"),
            })
        elif len(links) == 1:
            attachable.append({
                "video_id": video_id,
                "source_path": item["source_path"],
                "link_path": links[0]["path"],
                "relative_path": links[0]["relative_path"],
                "raw_target": links[0]["raw_target"],
                "name": name_from_library_entry(links[0]["relative_path"]),
            })
        elif len(links) > 1:
            ambiguous.append({
                "video_id": video_id,
                "source_path": item["source_path"],
                "link_paths": [link["path"] for link in links],
            })
        else:
            source_only.append({
                "video_id": video_id,
                "source_path": item["source_path"],
                "filename": Path(item["source_path"]).name,
            })

    snapshot = {
        "channel_id": channel_id,
        "target_component": component,
        "folder": {
            "device": folder_stat.st_dev,
            "inode": folder_stat.st_ino,
            "mtime_ns": folder_stat.st_mtime_ns,
        },
        "sources": [
            {
                key: item[key]
                for key in (
                    "video_id", "source_path", "suffix", "size_bytes", "device",
                    "inode", "mtime_ns", "ctime_ns",
                )
            }
            for item in source_items
        ],
        "entries": sorted(snapshot_entries, key=lambda item: item["path"]),
    }
    return {
        "source_channel_id": channel_id,
        "target_component": component,
        "target_folder_path": str(folder),
        "counts": {
            "source_total": len(source_items),
            "exact_unique_links": len(attachable),
            "names_found": sum(1 for item in attachable if item["name"]),
            "source_only": len(source_only),
            "already_tracked": len(tracked),
            "tracked_exact_links": sum(
                1
                for item in tracked
                if item["owner_channel_id"] == channel_id and item["link_paths"]
            ),
            "ambiguous": len(ambiguous),
            "broken_links": len(broken_links),
            "foreign_links": len(foreign_links),
            "real_media": len(real_media),
            "unrelated_files": len(unrelated_files),
            "unsafe_entries": len(unsafe_entries),
        },
        "attachable": attachable,
        "source_only": source_only,
        "already_tracked": tracked,
        "ambiguous": ambiguous,
        "broken_links": broken_links,
        "foreign_links": foreign_links,
        "real_media": real_media,
        "unrelated_files": unrelated_files,
        "unsafe_entries": unsafe_entries,
        "snapshot": snapshot,
    }


def build_attach_plan(
    source_channel_id: str,
    target_component: object = None,
    *,
    actor: str | None = None,
    take_names: bool = True,
) -> dict[str, Any]:
    """Build a single-use, read-only plan for adopting legacy Target links.

    ``take_names`` also carries each link's date and title, read from the
    name of its folder, into the investigation. The choice is fixed in the
    plan, so applying does exactly what the dry run showed.
    """
    channel_id = _validated_channel_id(source_channel_id)
    discovered = _discover_channel(channel_id, exclude_library_owned=False)
    if not discovered:
        raise RecoveredChannelError(_nothing_to_investigate(channel_id, owned=False), 404)
    selected: str | None = None
    candidates: list[dict[str, Any]] = []
    with get_db() as conn:
        owner_snapshot = {
            owner["video_id"]: dict(owner)
            for owner in conn.execute(
                "SELECT video_id, channel_id, channel, symlink, status FROM videos "
                f"WHERE {_OWNER_ROWS}"
            )
            if isinstance(owner["video_id"], str)
        }
    if target_component is None or (isinstance(target_component, str) and not target_component.strip()):
        try:
            entries = sorted(TARGET_DIR.iterdir(), key=lambda path: path.name.casefold())
        except OSError as exc:
            raise RecoveredChannelError(f"Could not list Target folders: {exc}", 409) from exc
        for entry in entries:
            try:
                mode = os.lstat(entry).st_mode
            except OSError:
                continue
            if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                continue
            try:
                scan = _attach_scan(
                    channel_id, entry.name,
                    discovered=discovered, owners=owner_snapshot,
                )
            except RecoveredChannelError:
                continue
            exact_count = scan["counts"]["exact_unique_links"]
            tracked_count = scan["counts"]["tracked_exact_links"]
            if exact_count or tracked_count:
                candidates.append({
                    "target_component": entry.name,
                    "exact_unique_links": exact_count,
                    "already_tracked_links": tracked_count,
                    "source_only": scan["counts"]["source_only"],
                    "issues": scan["counts"]["ambiguous"] + scan["counts"]["broken_links"],
                })
        if len(candidates) == 1:
            selected = candidates[0]["target_component"]
        else:
            return {
                "status": "selection_required",
                "source_channel_id": channel_id,
                "candidates": candidates,
                "message": (
                    "No exact-link Target folder was detected"
                    if not candidates
                    else "More than one Target folder contains exact channel links"
                ),
            }
    else:
        selected = _validated_existing_component(target_component)

    assert selected is not None
    scan = _attach_scan(
        channel_id, selected, discovered=discovered, owners=owner_snapshot
    )
    with get_db() as conn:
        collision = _attach_collision_error(conn, channel_id, selected)
    if collision:
        raise RecoveredChannelError(collision, 409)
    if not scan["attachable"] and not scan["counts"]["tracked_exact_links"]:
        raise RecoveredChannelError(
            "The selected folder has no exact-ID symlink evidence for this source channel", 409
        )
    token = secrets.token_urlsafe(32)
    payload = {
        "take_names": bool(take_names),
        "scan_snapshot": scan["snapshot"],
        "attachable": scan["attachable"],
        "tracked_evidence": [
            item
            for item in scan["already_tracked"]
            if item["owner_channel_id"] == channel_id and item["link_paths"]
        ],
    }
    actor_name = actor or "authenticated user"
    with get_db() as conn:
        conn.execute(
            "DELETE FROM recovered_channel_attach_plans WHERE expires_at < ? OR consumed_at IS NOT NULL",
            (time.time(),),
        )
        conn.execute(
            "INSERT INTO recovered_channel_attach_plans "
            "(token_hash, channel_id, target_component, actor, payload_json, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                hashlib.sha256(token.encode()).hexdigest(), channel_id, selected,
                actor_name, _json(payload), time.time() + _ATTACH_PLAN_TTL_SECONDS,
            ),
        )
        conn.commit()
    public_scan = {key: value for key, value in scan.items() if key != "snapshot"}
    return {
        "status": "ready",
        "plan_token": token,
        "confirmation": f"ATTACH {selected}",
        "expires_in_seconds": _ATTACH_PLAN_TTL_SECONDS,
        "auto_selected": target_component is None or not str(target_component).strip(),
        "take_names": bool(take_names),
        "candidates": candidates,
        **public_scan,
    }


def _assert_attach_link_current(component: str, match: dict[str, Any]) -> None:
    relative = Path(match["relative_path"])
    state, parent_status = _read_managed_nested_link_state(
        TARGET_DIR, component, relative
    )
    if (
        parent_status is not None
        or state is None
        or state["mode"] != stat.S_IFLNK
        or state["target"] != match["raw_target"]
    ):
        raise RecoveredChannelError(
            f"Existing link {match['relative_path']} changed after the dry run", 409
        )
    raw = Path(match["raw_target"])
    if not raw.is_absolute():
        raw = TARGET_DIR / component / relative.parent / raw
    if _translate_attach_target(raw) != Path(match["source_path"]):
        raise RecoveredChannelError(
            f"Existing link {match['relative_path']} no longer targets its exact source",
            409,
        )


def apply_attach_plan(
    plan_token: object,
    confirmation: object,
    *,
    actor: str | None = None,
) -> dict[str, Any]:
    if not isinstance(plan_token, str) or not plan_token:
        raise RecoveredChannelError("A current attach plan token is required")
    actor_name = actor or "authenticated user"
    token_hash = hashlib.sha256(plan_token.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM recovered_channel_attach_plans WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
    if row is None or row["consumed_at"] is not None or row["expires_at"] < time.time():
        raise RecoveredChannelError("The attach plan is missing, expired, or already used", 409)
    if row["actor"] != actor_name:
        raise RecoveredChannelError("The attach plan belongs to a different administrator", 403)
    component = row["target_component"]
    if confirmation != f"ATTACH {component}":
        raise RecoveredChannelError(f"Type ATTACH {component} exactly to confirm")
    payload = _decode_json(row["payload_json"], {})
    if not isinstance(payload, dict):
        raise RecoveredChannelError("The attach plan payload is invalid", 409)
    channel_id = row["channel_id"]
    take_names = payload.get("take_names") is True

    with LIBRARY_MUTATION_LOCK:
        current_scan = _attach_scan(channel_id, component)
        if current_scan["snapshot"] != payload.get("scan_snapshot"):
            raise RecoveredChannelError("Source or Target inventory changed; build a new dry run", 409)
        if current_scan["attachable"] != payload.get("attachable"):
            raise RecoveredChannelError("Database ownership changed; build a new dry run", 409)
        current_tracked_evidence = [
            item
            for item in current_scan["already_tracked"]
            if item["owner_channel_id"] == channel_id and item["link_paths"]
        ]
        if current_tracked_evidence != payload.get("tracked_evidence"):
            raise RecoveredChannelError("Database ownership changed; build a new dry run", 409)
        discovered = _discover_channel(channel_id)
        if not discovered:
            raise RecoveredChannelError("Every source video gained an owner before attach; rescan", 409)
        try:
            with media_mutation_guard(
                paths=(item["source_path"] for item in discovered),
                action="attach this source inventory to an existing Target folder",
            ):
                pass
        except MediaReservationConflict as exc:
            raise RecoveredChannelError(str(exc), 409) from exc
        for item in discovered:
            try:
                current_source = os.lstat(item["source_path"])
            except OSError as exc:
                raise RecoveredChannelError(
                    f"Source inventory changed after the dry run: {exc}", 409
                ) from exc
            if (
                not stat.S_ISREG(current_source.st_mode)
                or (
                    current_source.st_size,
                    current_source.st_dev,
                    current_source.st_ino,
                    current_source.st_mtime_ns,
                    current_source.st_ctime_ns,
                )
                != tuple(
                    item[key]
                    for key in (
                        "size_bytes", "device", "inode", "mtime_ns", "ctime_ns"
                    )
                )
            ):
                raise RecoveredChannelError(
                    "Source inventory changed after the dry run; build a new plan", 409
                )
        attach_by_id = {
            item["video_id"]: item for item in current_scan["attachable"]
        }
        case_id = secrets.token_hex(12)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan_row = conn.execute(
                "SELECT * FROM recovered_channel_attach_plans WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if (
                plan_row is None
                or plan_row["consumed_at"] is not None
                or plan_row["expires_at"] < time.time()
                or plan_row["actor"] != actor_name
            ):
                raise RecoveredChannelError("The attach plan is no longer usable", 409)
            collision = _attach_collision_error(conn, channel_id, component)
            if collision:
                raise RecoveredChannelError(collision, 409)
            conn.execute(
                "INSERT INTO recovered_channel_cases "
                "(case_id, source_channel_id, target_channel_name, target_component, status, created_by) "
                "VALUES (?, ?, ?, ?, 'review', ?)",
                (case_id, channel_id, component, component, actor_name),
            )
            availability.upsert_channel_identity(
                conn, channel_id, display_name=component,
                provenance="recovered", storage_component=component,
            )
            _insert_discovered(conn, case_id, discovered)
            adopted = 0
            named = 0
            for video_id, match in attach_by_id.items():
                _assert_attach_link_current(component, match)
                item = conn.execute(
                    "SELECT item_id FROM recovered_channel_items WHERE case_id = ? AND video_id = ?",
                    (case_id, video_id),
                ).fetchone()
                if item is None:
                    continue
                owner = conn.execute(
                    f"SELECT 1 FROM videos WHERE video_id = ? AND {_OWNER_ROWS}", (video_id,)
                ).fetchone()
                if owner is not None:
                    raise RecoveredChannelError(f"Video {video_id} gained an owner; build a new dry run", 409)
                _drop_broken_link_note(conn, video_id)
                link_path = match["link_path"]
                name = match.get("name") if take_names else None
                title = name["title"] if name else None
                published = name["published"] if name else None
                conn.execute(
                    "INSERT INTO videos "
                    "(video_id, title, channel, channel_id, published, symlink, status, is_live, adopted_real) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'recovered', 0, 0)",
                    (video_id, title or video_id, component, channel_id, published, link_path),
                )
                conn.execute(
                    "UPDATE recovered_channel_items SET organized_path = ?, organized_at = ?, "
                    "manual_title = ?, manual_published = ?, metadata_notes = ?, "
                    "error = NULL, updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                    (
                        link_path, _now(), title, published,
                        _NAME_FROM_FOLDER_NOTE if name else None,
                        item["item_id"],
                    ),
                )
                _event(
                    conn, case_id, "legacy_link_attached", actor=actor_name,
                    item_id=item["item_id"],
                    details={
                        "organized_path": link_path,
                        "video_id": video_id,
                        "name_from_folder": name,
                    },
                )
                adopted += 1
                named += 1 if name else 0
            conn.execute(
                "UPDATE recovered_channel_attach_plans SET consumed_at = ? WHERE token_hash = ?",
                (_now(), token_hash),
            )
            _event(
                conn, case_id, "case_attached", actor=actor_name,
                details={
                    "source_channel_id": channel_id,
                    "target_component": component,
                    "adopted_links": adopted,
                    "names_taken": named,
                    "source_only": current_scan["counts"]["source_only"],
                    "filesystem_changes": 0,
                },
            )
            conn.commit()
    return {
        "case": get_case(case_id)["case"],
        "adopted_links": adopted,
        "names_taken": named,
        "source_only": current_scan["counts"]["source_only"],
        "filesystem_changes": 0,
    }


def library_presence(source_channel_id: str) -> dict[str, Any]:
    """What the organized library already holds for this channel ID.

    A channel can have files TubeArchivist no longer knows while it still
    knows others. Those others already have a folder in the library, and a
    channel has exactly one registered folder, so starting a recovered
    investigation decides what happens to it.
    """
    channel_id = _validated_channel_id(source_channel_id)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT symlink FROM videos WHERE channel_id = ? AND symlink IS NOT NULL "
            "AND (status IS NULL OR status != 'recovered')",
            (channel_id,),
        ).fetchall()
        identity = conn.execute(
            "SELECT display_name, provenance, storage_component FROM channel_identities "
            "WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        path = Path(str(row["symlink"]))
        for label, root in (("target", TARGET_DIR), ("hidden", HIDDEN_DIR)):
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if relative.parts:
                key = (label, relative.parts[0])
                counts[key] = counts.get(key, 0) + 1
            break
    folders = [
        {"root": label, "name": name, "videos": total}
        for (label, name), total in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        "source_channel_id": channel_id,
        "videos": len(rows),
        "folders": folders,
        "registered_folder": identity["storage_component"] if identity is not None else None,
        "display_name": identity["display_name"] if identity is not None else None,
        "already_recovered": bool(identity is not None and identity["provenance"] == "recovered"),
    }


def create_case(
    source_channel_id: str,
    target_channel_name: str,
    actor: str | None = None,
    *,
    move_library_folder: bool = False,
) -> dict[str, Any]:
    channel_id = _validated_channel_id(source_channel_id)
    name, component = _validated_target_name(target_channel_name)
    presence = library_presence(channel_id)
    if presence["videos"] > 0 and not move_library_folder:
        # Creating the case re-registers the channel under its [Recovered]
        # folder, and the next scan then moves every video TubeArchivist
        # still knows there. That must be asked for, never a side effect.
        current = presence["folders"][0]["name"] if presence["folders"] else "its current folder"
        raise RecoveredChannelError(
            f"This channel already has {presence['videos']} videos in the library under "
            f"\"{current}\". Choose whether to move them under the new [Recovered] folder "
            "or to pair the investigation with the existing folder.",
            409,
        )
    discovered = _discover_channel(channel_id)
    # Only the short revalidation/claim is serialized with in-app media
    # writers. The recursive network-directory walk above does not freeze
    # unrelated library actions.
    with LIBRARY_MUTATION_LOCK:
        return _create_case_locked(
            channel_id,
            name,
            actor,
            discovered=discovered,
            target_component=component,
        )


def _create_case_locked(
    source_channel_id: str,
    target_channel_name: str,
    actor: str | None = None,
    *,
    discovered: list[dict[str, Any]] | None = None,
    target_component: str | None = None,
) -> dict[str, Any]:
    _recover_orphaned_jobs()
    channel_id = _validated_channel_id(source_channel_id)
    name, component = _validated_target_name(target_channel_name)
    component = target_component or component
    with get_db() as conn:
        component = _confirmed_recovered_component(conn, channel_id, component)
    discovered = list(discovered) if discovered is not None else _discover_channel(channel_id)
    if not discovered:
        raise RecoveredChannelError(_nothing_to_investigate(channel_id), 404)
    try:
        with get_db() as conn:
            newly_owned = {
                row["video_id"]
                for row in conn.execute(f"SELECT video_id FROM videos WHERE {_OWNER_ROWS}")
            }
        for item in discovered:
            if item["video_id"] in newly_owned:
                raise RecoveredChannelError(
                    f"Video {item['video_id']} gained a library owner during discovery; rescan",
                    409,
                )
            current = os.lstat(item["source_path"])
            if (
                not stat.S_ISREG(current.st_mode)
                or (
                    current.st_size,
                    current.st_dev,
                    current.st_ino,
                    current.st_mtime_ns,
                    current.st_ctime_ns,
                )
                != (
                    item["size_bytes"],
                    item["device"],
                    item["inode"],
                    item["mtime_ns"],
                    item["ctime_ns"],
                )
            ):
                raise RecoveredChannelError(
                    "Source inventory changed during case creation; rescan", 409
                )
        # Check the complete candidate set in one registry snapshot.  The
        # caller retains LIBRARY_MUTATION_LOCK through the durable claim, so a
        # transcode/salvage lease cannot appear after this check but before the
        # case rows are committed.
        with media_mutation_guard(
            paths=(item["source_path"] for item in discovered),
            action="claim this source for immutable recovered-channel review",
        ):
            pass
    except MediaReservationConflict as exc:
        raise RecoveredChannelError(str(exc), 409) from exc
    target_folder = TARGET_DIR / component
    if os.path.lexists(target_folder):
        try:
            folder_stat = os.lstat(target_folder)
            if stat.S_ISLNK(folder_stat.st_mode) or not stat.S_ISDIR(folder_stat.st_mode):
                raise RecoveredChannelError(
                    "The recovered target path is not a real directory", 409
                )
            if any(target_folder.iterdir()):
                raise RecoveredChannelError(
                    "The recovered target folder already exists and is not empty", 409
                )
        except OSError as exc:
            raise RecoveredChannelError(f"Could not validate target folder: {exc}", 409) from exc

    case_id = secrets.token_hex(12)
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            collision = conn.execute(
                "SELECT case_id FROM recovered_channel_cases WHERE source_channel_id = ?",
                (channel_id,),
            ).fetchone()
            component_collision = _target_component_collision(conn, component)
            if collision or component_collision:
                raise RecoveredChannelError(
                    component_collision
                    or f"Recovered case {collision['case_id']} already owns this source channel",
                    409,
                )
            conn.execute(
                """
                INSERT INTO recovered_channel_cases
                    (case_id, source_channel_id, target_channel_name,
                     target_component, status, created_by)
                VALUES (?, ?, ?, ?, 'draft', ?)
                """,
                (case_id, channel_id, name, component, actor),
            )
            availability.upsert_channel_identity(
                conn,
                channel_id,
                display_name=name,
                provenance="recovered",
                storage_component=component,
            )
            _insert_discovered(conn, case_id, discovered)
            _event(
                conn,
                case_id,
                "case_created",
                actor=actor,
                details={
                    "source_channel_id": channel_id,
                    "target_component": component,
                    "items": len(discovered),
                },
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise RecoveredChannelError("A case already owns this source channel", 409) from exc
    return get_case(case_id)["case"]


def list_cases() -> list[dict[str, Any]]:
    _recover_orphaned_jobs()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM recovered_channel_cases ORDER BY updated_at DESC"
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            case = _case_row(row)
            counts = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN inspection_status = 'completed' THEN 1 ELSE 0 END) AS inspected,
                       SUM(CASE WHEN inspection_status = 'inconclusive' THEN 1 ELSE 0 END) AS inconclusive,
                       SUM(CASE WHEN inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS finished,
                       SUM(CASE WHEN organized_path IS NULL AND decision = 'approved' THEN 1 ELSE 0 END) AS approved,
                       SUM(CASE WHEN organized_path IS NULL THEN 1 ELSE 0 END) AS remaining,
                       SUM(CASE WHEN organized_path IS NULL AND inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS remaining_finished,
                       SUM(CASE WHEN organized_path IS NOT NULL THEN 1 ELSE 0 END) AS organized
                FROM recovered_channel_items WHERE case_id = ?
                """,
                (row["case_id"],),
            ).fetchone()
            case["counts"] = {key: int(counts[key] or 0) for key in counts.keys()}
            case["counts"]["repair_needed"] = _repair_needed_count(conn, row)
            case["repair_needed"] = case["counts"]["repair_needed"]
            result.append(case)
        return result


def get_case(case_id: str) -> dict[str, Any]:
    _recover_orphaned_jobs()
    with get_db() as conn:
        row = _require_case(conn, case_id)
        counts_row = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN inspection_status = 'pending' THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN inspection_status = 'inspecting' THEN 1 ELSE 0 END) AS inspecting,
                   SUM(CASE WHEN inspection_status = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN inspection_status = 'inconclusive' THEN 1 ELSE 0 END) AS inconclusive,
                   SUM(CASE WHEN inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS finished,
                   SUM(CASE WHEN organized_path IS NULL AND health_tier IN ('clear', 'minimal') THEN 1 ELSE 0 END) AS best,
                   SUM(CASE WHEN organized_path IS NULL AND health_tier IN ('serious', 'inconclusive') THEN 1 ELSE 0 END) AS review,
                   SUM(CASE WHEN organized_path IS NULL AND decision = 'approved' THEN 1 ELSE 0 END) AS approved,
                   SUM(CASE WHEN organized_path IS NULL AND decision = 'hold' THEN 1 ELSE 0 END) AS hold,
                   SUM(CASE WHEN organized_path IS NULL THEN 1 ELSE 0 END) AS remaining,
                   SUM(CASE WHEN organized_path IS NULL AND inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS remaining_finished,
                   SUM(CASE WHEN organized_path IS NOT NULL THEN 1 ELSE 0 END) AS organized,
                   SUM(CASE WHEN organized_path IS NOT NULL AND handback_status IS NULL THEN 1 ELSE 0 END) AS linked_checkable,
                   SUM(CASE WHEN organized_path IS NOT NULL AND inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS linked_checked,
                   SUM(CASE WHEN organized_path IS NOT NULL AND health_tier IN ('clear', 'minimal') THEN 1 ELSE 0 END) AS linked_playable,
                   SUM(CASE WHEN organized_path IS NOT NULL AND health_tier IN ('serious', 'inconclusive') THEN 1 ELSE 0 END) AS linked_damaged
            FROM recovered_channel_items WHERE case_id = ?
            """,
            (case_id,),
        ).fetchone()
        active = _active_job(conn, case_id)
        counts = {key: int(counts_row[key] or 0) for key in counts_row.keys()}
        counts["handback_prepared"] = int(conn.execute(
            "SELECT COUNT(*) FROM recovered_channel_items "
            "WHERE case_id = ? AND handback_status = 'prepared'",
            (case_id,),
        ).fetchone()[0])
        # A video TubeArchivist took back leaves the case; only its event stays.
        counts["returned"] = int(conn.execute(
            "SELECT COUNT(*) FROM recovered_channel_events "
            "WHERE case_id = ? AND event = 'video_returned'",
            (case_id,),
        ).fetchone()[0])
        counts["repair_needed"] = _repair_needed_count(conn, row)
        case = _case_row(row)
        case["repair_needed"] = counts["repair_needed"]
        return {
            "case": case,
            "counts": counts,
            "active_job": _job_with_queue(conn, active) if active else None,
        }


_PENDING_RENAME_KEY = "pending_recovered_case_rename"


def _designation_journal_dir() -> Path:
    return db_module.DB_PATH.parent / "channel-designation-journals"


def _pending_case_rename(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT value FROM app_config WHERE key = ?", (_PENDING_RENAME_KEY,)
    ).fetchone()
    if row is None:
        return None
    intent = _decode_json(row["value"], None)
    return intent if isinstance(intent, dict) else None


def _commit_case_rename(intent: dict[str, Any]) -> None:
    """Switch every database path of one case to its renamed folder."""
    from . import availability_designation

    root = Path(intent["root"])
    old_root = root / intent["old_component"]
    new_root = root / intent["new_component"]
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = _require_case(conn, intent["case_id"])
            if (
                case["source_channel_id"] != intent["channel_id"]
                or case["target_component"] != intent["old_component"]
            ):
                raise RecoveredChannelError(
                    "The recovered case changed while its folder was being renamed", 409
                )
            availability_designation._rewrite_owned_paths(
                conn, intent["channel_id"], old_root, new_root
            )
            conn.execute(
                """
                UPDATE recovered_channel_cases
                SET target_channel_name = ?, target_component = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE case_id = ? AND target_component = ?
                """,
                (
                    intent["new_name"],
                    intent["new_component"],
                    intent["case_id"],
                    intent["old_component"],
                ),
            )
            availability.upsert_channel_identity(
                conn,
                intent["channel_id"],
                display_name=intent["new_name"],
                provenance="recovered",
                storage_component=intent["new_component"],
            )
            conn.execute(
                "UPDATE channel_identities SET revision = revision + 1 "
                "WHERE channel_id = ?",
                (intent["channel_id"],),
            )
            # A recovered folder is hidden by its folder name. Carry that entry
            # along so the next scan does not move the renamed folder public.
            if conn.execute(
                "SELECT 1 FROM hidden_channels WHERE channel_name = ?",
                (intent["old_component"],),
            ).fetchone():
                conn.execute(
                    "INSERT OR IGNORE INTO hidden_channels (channel_name) VALUES (?)",
                    (intent["new_component"],),
                )
                conn.execute(
                    "DELETE FROM hidden_channels WHERE channel_name = ?",
                    (intent["old_component"],),
                )
            _event(
                conn,
                intent["case_id"],
                "case_renamed",
                actor=intent.get("actor"),
                details={
                    "target_channel_name": intent["new_name"],
                    "target_component": intent["new_component"],
                    "previous_component": intent["old_component"],
                    "root": intent["root"],
                    "published": True,
                    "rename_method": intent.get("rename_method"),
                },
            )
            conn.execute("DELETE FROM app_config WHERE key = ?", (_PENDING_RENAME_KEY,))
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise RecoveredChannelError(
            "Another recovered case already owns that target name", 409
        ) from exc
    except availability.AvailabilityError as exc:
        raise RecoveredChannelError(str(exc), 409) from exc


def _recover_pending_case_rename_locked() -> str | None:
    """Finish or drop a folder rename interrupted between rename and commit.

    The caller holds the designation guard. The intent row is written before
    the directory is renamed and deleted in the same transaction that rewrites
    the paths, so its presence means exactly one of the two states below.
    """
    with get_db() as conn:
        intent = _pending_case_rename(conn)
    if intent is None:
        return None
    try:
        root = Path(intent["root"])
        old_exists = os.path.lexists(root / intent["old_component"])
        new_exists = os.path.lexists(root / intent["new_component"])
    except (KeyError, TypeError) as exc:
        raise RecoveredChannelError(
            f"The pending recovered-channel rename record is unreadable: {exc}", 409
        ) from exc
    if new_exists and not old_exists:
        _commit_case_rename(intent)
        log(
            "♻️ [RECOVERED CHANNEL] Completed interrupted rename "
            f"{intent['old_component']} -> {intent['new_component']}"
        )
        return "completed"
    if old_exists and not new_exists:
        with get_db() as conn:
            conn.execute("DELETE FROM app_config WHERE key = ?", (_PENDING_RENAME_KEY,))
            conn.commit()
        return "discarded"
    raise RecoveredChannelError(
        "An interrupted recovered-channel rename left both or neither folder "
        f"({intent['old_component']!r}, {intent['new_component']!r}); reconcile "
        "the folders before renaming again",
        409,
    )


def recover_pending_case_rename() -> str | None:
    """Startup hook: resolve a crash-left recovered-channel folder rename."""
    try:
        with channel_designation.designation_mutation_guard(
            journal_dir=_designation_journal_dir()
        ):
            return _recover_pending_case_rename_locked()
    except channel_designation.ChannelDesignationError as exc:
        raise RecoveredChannelError(str(exc), exc.status) from exc


def _rename_published_case(
    case_id: str, name: str, base_component: str, actor: str | None
) -> dict[str, Any]:
    """Rename the folder of a case that already has published links.

    The whole directory is renamed in one no-replace operation inside its
    current root, so every link (including legacy nested ones) keeps its
    relative place and no link text is rewritten. A durable intent row brackets
    the rename and the path rewrite so a crash between them is finished on
    the next start instead of leaving the database pointing at the old name.
    """
    from . import availability_designation

    try:
        with channel_designation.designation_mutation_guard(
            journal_dir=_designation_journal_dir()
        ):
            _recover_pending_case_rename_locked()
            with get_db() as conn:
                case = _require_case(conn, case_id)
                channel_id = case["source_channel_id"]
                old_component = case["target_component"]
                new_component = _confirmed_recovered_component(
                    conn, channel_id, base_component
                )
                if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
                    raise RecoveredChannelError(
                        "Wait for the active job before renaming", 409
                    )
                if availability_designation._active_jobs(conn, channel_id):
                    raise RecoveredChannelError(
                        "Wait for the active availability check before renaming", 409
                    )
                if new_component == old_component:
                    if case["target_channel_name"] != name:
                        conn.execute(
                            "UPDATE recovered_channel_cases SET target_channel_name = ?, "
                            "updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
                            (name, case_id),
                        )
                        conn.commit()
                    return get_case(case_id)["case"]
                component_collision = _target_component_collision(
                    conn, new_component, exclude_case_id=case_id
                )
                if component_collision:
                    raise RecoveredChannelError(component_collision, 409)
                locations = [
                    root
                    for root in (TARGET_DIR, HIDDEN_DIR)
                    if os.path.lexists(root / old_component)
                ]
                if not locations:
                    raise RecoveredChannelError(
                        "The published channel folder is missing; repair its links "
                        "before renaming",
                        409,
                    )
                if len(locations) > 1:
                    raise RecoveredChannelError(
                        "The channel folder exists in both Target and Hidden", 409
                    )
                root = locations[0]
                if any(
                    os.path.lexists(candidate / new_component)
                    for candidate in (TARGET_DIR, HIDDEN_DIR)
                ):
                    raise RecoveredChannelError(
                        "A folder with the requested name already exists", 409
                    )
                owners = availability_designation._folder_owners(
                    conn, root, old_component
                )
                if owners != {channel_id}:
                    raise RecoveredChannelError(
                        "The channel folder is not owned exclusively by this "
                        "recovered channel",
                        409,
                    )
            try:
                root_fd = os.open(root, _DIRECTORY_FLAGS)
            except OSError as exc:
                raise RecoveredChannelError(
                    f"Target root is unavailable: {exc}", 409
                ) from exc
            try:
                collision = channel_designation._casefold_collision(root, new_component)
                if collision is not None:
                    raise RecoveredChannelError(
                        "A case-insensitive variant of the requested folder name "
                        "already exists",
                        409,
                    )
                source_stat = os.stat(old_component, dir_fd=root_fd, follow_symlinks=False)
                if not stat.S_ISDIR(source_stat.st_mode):
                    raise RecoveredChannelError(
                        "The published channel folder is not a real directory", 409
                    )
                intent = {
                    "case_id": case_id,
                    "channel_id": channel_id,
                    "root": str(root),
                    "old_component": old_component,
                    "new_component": new_component,
                    "new_name": name,
                    "actor": actor,
                }
                with get_db() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO app_config (key, value) VALUES (?, ?)",
                        (_PENDING_RENAME_KEY, _json(intent)),
                    )
                    conn.commit()
                moved = False
                try:
                    with media_mutation_guard(
                        trees=(root / old_component,),
                        action="rename this recovered channel folder",
                    ):
                        intent["rename_method"] = (
                            channel_designation._rename_directory_noreplace_compat(
                                root_fd,
                                old_component,
                                new_component,
                                (source_stat.st_dev, source_stat.st_ino),
                            )
                        )
                        moved = True
                        try:
                            os.fsync(root_fd)
                        except OSError:
                            pass
                        _commit_case_rename(intent)
                except BaseException:
                    if moved:
                        try:
                            channel_designation._rename_directory_noreplace_compat(
                                root_fd,
                                new_component,
                                old_component,
                                (source_stat.st_dev, source_stat.st_ino),
                            )
                            moved = False
                        except Exception as rollback_error:  # noqa: BLE001
                            log(
                                "❌ [RECOVERED CHANNEL] Could not roll back folder "
                                f"rename {new_component} -> {old_component}: "
                                f"{rollback_error}. It will be completed on restart."
                            )
                    if not moved:
                        with get_db() as conn:
                            conn.execute(
                                "DELETE FROM app_config WHERE key = ?",
                                (_PENDING_RENAME_KEY,),
                            )
                            conn.commit()
                    raise
            finally:
                os.close(root_fd)
    except channel_designation.ChannelDesignationError as exc:
        raise RecoveredChannelError(str(exc), exc.status) from exc
    except MediaReservationConflict as exc:
        raise RecoveredChannelError(str(exc), 409) from exc
    except FileExistsError as exc:
        raise RecoveredChannelError(
            "A folder with the requested name already exists", 409
        ) from exc
    except OSError as exc:
        raise RecoveredChannelError(
            f"Could not safely rename the recovered channel folder: {exc}", 409
        ) from exc
    log(
        f"✏️ [RECOVERED CHANNEL] Renamed channel folder {root / old_component} "
        f"-> {root / new_component}"
    )
    return get_case(case_id)["case"]


def update_case(
    case_id: str, data: dict[str, Any], actor: str | None = None
) -> dict[str, Any]:
    name, component = _validated_target_name(data.get("target_channel_name"))
    with get_db() as conn:
        _require_case(conn, case_id)
        published = conn.execute(
            "SELECT 1 FROM recovered_channel_items WHERE case_id = ? AND organized_path IS NOT NULL",
            (case_id,),
        ).fetchone()
    if published:
        return _rename_published_case(case_id, name, component, actor)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current_case = _require_case(conn, case_id)
        component = _confirmed_recovered_component(
            conn, current_case["source_channel_id"], component
        )
        if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
            raise RecoveredChannelError("Wait for the active job before renaming", 409)
        if conn.execute(
            "SELECT 1 FROM recovered_channel_items WHERE case_id = ? AND organized_path IS NOT NULL",
            (case_id,),
        ).fetchone():
            raise RecoveredChannelError(
                "The case published links while it was being renamed; try again", 409
            )
        component_collision = _target_component_collision(
            conn, component, exclude_case_id=case_id
        )
        if component_collision:
            raise RecoveredChannelError(component_collision, 409)
        folder = TARGET_DIR / component
        if os.path.lexists(folder):
            try:
                folder_stat = os.lstat(folder)
                if stat.S_ISLNK(folder_stat.st_mode) or not stat.S_ISDIR(
                    folder_stat.st_mode
                ):
                    raise RecoveredChannelError(
                        "The recovered target path is not a real directory", 409
                    )
                if any(folder.iterdir()):
                    raise RecoveredChannelError(
                        "The requested target folder is not empty", 409
                    )
            except RecoveredChannelError:
                raise
            except OSError as exc:
                raise RecoveredChannelError(
                    f"Could not validate target folder: {exc}", 409
                ) from exc
        try:
            conn.execute(
                """
                UPDATE recovered_channel_cases
                SET target_channel_name = ?, target_component = ?, updated_at = CURRENT_TIMESTAMP
                WHERE case_id = ?
                """,
                (name, component, case_id),
            )
            availability.upsert_channel_identity(
                conn,
                current_case["source_channel_id"],
                display_name=name,
                provenance="recovered",
                storage_component=component,
            )
        except sqlite3.IntegrityError as exc:
            raise RecoveredChannelError(
                "Another recovered case already owns that target name", 409
            ) from exc
        _event(
            conn,
            case_id,
            "case_renamed",
            actor=actor,
            details={"target_channel_name": name, "target_component": component},
        )
        conn.commit()
    return get_case(case_id)["case"]


def list_items(
    case_id: str,
    page: int = 1,
    per_page: int = 100,
    health: str | None = None,
    decision: str | None = None,
) -> dict[str, Any]:
    page = max(1, int(page))
    per_page = max(1, min(_MAX_PAGE_SIZE, int(per_page)))
    clauses = ["recovered_channel_items.case_id = ?"]
    values: list[object] = [case_id]
    if health:
        allowed = {"clear", "minimal", "serious", "inconclusive"}
        if health not in allowed:
            raise RecoveredChannelError("Unknown health filter")
        clauses.append("health_tier = ?")
        values.append(health)
    if decision:
        if decision not in {"pending", "approved", "hold"}:
            raise RecoveredChannelError("Unknown decision filter")
        clauses.append("decision = ?")
        values.append(decision)
    where = " AND ".join(clauses)
    with get_db() as conn:
        _require_case(conn, case_id)
        total = conn.execute(
            f"SELECT COUNT(*) AS count FROM recovered_channel_items WHERE {where}",
            values,
        ).fetchone()["count"]
        rows = conn.execute(
            f"""
            SELECT recovered_channel_items.*,
                   recovered_channel_cases.source_channel_id AS source_channel_id,
                   recovered_channel_cases.target_component AS target_component,
                   videos.status AS recovered_owner_status,
                   videos.symlink AS recovered_owner_symlink,
                   (SELECT COUNT(*) FROM recovered_media_repairs
                    WHERE recovered_media_repairs.damaged_item_id = recovered_channel_items.item_id)
                       AS reference_repair_count
            FROM recovered_channel_items
            JOIN recovered_channel_cases USING (case_id)
            LEFT JOIN videos
              ON videos.video_id = recovered_channel_items.video_id
            WHERE {where}
            ORDER BY recovered_channel_items.video_id,
                     recovered_channel_items.source_path LIMIT ? OFFSET ?
            """,
            (*values, per_page, (page - 1) * per_page),
        ).fetchall()
    return {
        "items": [_item_row(row) for row in rows],
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": (total + per_page - 1) // per_page,
    }


def _expected_duration(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise RecoveredChannelError("expected_duration_seconds must be positive")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise RecoveredChannelError("expected_duration_seconds must be positive") from None
    if not math.isfinite(parsed) or parsed <= 0 or parsed > 31 * 24 * 3600:
        raise RecoveredChannelError(
            "expected_duration_seconds must be positive and no more than 31 days"
        )
    return parsed


def _fingerprint_error(row: sqlite3.Row, channel_id: str) -> str | None:
    path = Path(row["source_path"])
    expected_root = SOURCE_DIR / channel_id
    try:
        path.relative_to(expected_root)
        current = os.lstat(path)
    except (ValueError, OSError):
        return "Source file is missing or outside the selected channel"
    if not stat.S_ISREG(current.st_mode) or stat.S_ISLNK(current.st_mode):
        return "Source entry is no longer a real regular file"
    if extract_id_from_filename(path.name) != row["video_id"]:
        return "Source filename no longer contains the exact video ID"
    actual = (
        current.st_size,
        current.st_dev,
        current.st_ino,
        current.st_mtime_ns,
        current.st_ctime_ns,
    )
    expected = tuple(
        row[name] for name in ("size_bytes", "device", "inode", "mtime_ns", "ctime_ns")
    )
    if actual != expected:
        return "Source fingerprint changed; inspect this file again"
    return None


def update_item(
    case_id: str,
    item_id: str,
    data: dict[str, Any],
    actor: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RecoveredChannelError("Request body must be an object")
    allowed_keys = {"decision", "expected_duration_seconds"}
    if not set(data).issubset(allowed_keys) or not data:
        raise RecoveredChannelError("Only decision and expected_duration_seconds may be changed")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = _require_case(conn, case_id)
        row = _require_item(conn, case_id, item_id)
        if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
            raise RecoveredChannelError("Wait for the active job before editing items", 409)
        if row["organized_path"]:
            raise RecoveredChannelError("Organized items are immutable history", 409)
        if "expected_duration_seconds" in data:
            expected = _expected_duration(data["expected_duration_seconds"])
            conn.execute(
                """
                UPDATE recovered_channel_items
                SET expected_duration_seconds = ?, inspection_status = 'pending',
                    health_tier = NULL, diagnosis_json = NULL, sha256 = NULL,
                    decision = 'pending', error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE item_id = ?
                """,
                (expected, item_id),
            )
            _event(
                conn,
                case_id,
                "expected_duration_changed",
                actor=actor,
                item_id=item_id,
                details={"expected_duration_seconds": expected},
            )
        if "decision" in data:
            decision = data["decision"]
            if decision not in {"pending", "approved", "hold"}:
                raise RecoveredChannelError("decision must be pending, approved, or hold")
            current = _require_item(conn, case_id, item_id)
            if decision == "approved":
                if (
                    current["inspection_status"] != "completed"
                    or current["health_tier"] not in {"clear", "minimal", "serious"}
                    or not isinstance(current["sha256"], str)
                    or _SHA256_RE.fullmatch(current["sha256"]) is None
                ):
                    raise RecoveredChannelError(
                        "Only a completed, checksum-bound inspection can be approved", 409
                    )
                error = _fingerprint_error(current, case["source_channel_id"])
                if error:
                    raise RecoveredChannelError(error, 409)
                duplicate = conn.execute(
                    """
                    SELECT item_id FROM recovered_channel_items
                    WHERE case_id = ? AND video_id = ? AND decision = 'approved'
                      AND organized_path IS NULL AND item_id != ?
                    LIMIT 1
                    """,
                    (case_id, current["video_id"], item_id),
                ).fetchone()
                if duplicate:
                    raise RecoveredChannelError(
                        "Another candidate with this exact video ID is already approved",
                        409,
                    )
            try:
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET decision = ?, error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE item_id = ?
                    """,
                    (decision, item_id),
                )
            except sqlite3.IntegrityError as exc:
                raise RecoveredChannelError(
                    "Another candidate with this exact video ID is already approved",
                    409,
                ) from exc
            _event(
                conn,
                case_id,
                "decision_changed",
                actor=actor,
                item_id=item_id,
                details={"decision": decision},
            )
        conn.execute(
            "UPDATE recovered_channel_cases SET updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
            (case_id,),
        )
        conn.commit()
        return _item_row(_require_item(conn, case_id, item_id))


def _item_with_owner(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    """One item joined with the case and videos columns link health needs."""
    row = conn.execute(
        """
        SELECT recovered_channel_items.*,
               recovered_channel_cases.source_channel_id AS source_channel_id,
               recovered_channel_cases.target_component AS target_component,
               videos.status AS recovered_owner_status,
               videos.symlink AS recovered_owner_symlink
        FROM recovered_channel_items
        JOIN recovered_channel_cases USING (case_id)
        LEFT JOIN videos ON videos.video_id = recovered_channel_items.video_id
        WHERE recovered_channel_items.item_id = ?
        """,
        (item_id,),
    ).fetchone()
    if row is None:
        raise RecoveredChannelError("Recovered item not found", 404)
    return row


def _managed_root_for_direct_link(
    organized: Path, component: str, filename: str
) -> Path | None:
    return next(
        (
            root
            for root in (TARGET_DIR, HIDDEN_DIR)
            if organized == root / component / filename
        ),
        None,
    )


def _managed_root_for_nested_link(
    organized: Path, component: str
) -> tuple[Path, Path] | None:
    """Locate a link that sits in a folder of its own inside the channel folder.

    Links brought in from an existing library folder look like
    ``<channel>/<date and title>/video.mp4``. Returns the managed root and the
    path below the channel folder, or ``None`` for anything else.
    """
    for root in (TARGET_DIR, HIDDEN_DIR):
        try:
            relative = organized.relative_to(root / component)
        except ValueError:
            continue
        if len(relative.parts) >= 2 and all(
            part not in {"", ".", ".."} for part in relative.parts
        ):
            return root, relative
    return None


def update_item_metadata(
    case_id: str,
    item_id: str,
    data: dict[str, Any],
    actor: str | None = None,
) -> dict[str, Any]:
    """Record a manually researched title/date and rename the link to match.

    Before publication this only stores the metadata, and the link is created
    under its titled name. For a published link the new name is created
    first, the database is switched to it in one transaction, and only then
    is the old name removed, so the database never points at a missing link.
    The immutable source file is never touched.

    A link brought in from an existing folder sits in a folder of its own,
    named by the old title. A new name replaces it the same way: the titled
    link is created in the channel folder, and the old link is removed along
    with its folder if that leaves the folder empty.
    """
    if not isinstance(data, dict) or not data:
        raise RecoveredChannelError("Request body must be a non-empty object")
    if not set(data).issubset(_ITEM_METADATA_FIELDS):
        raise RecoveredChannelError(
            "Only manual_title, manual_published, metadata_source_url, and "
            "metadata_notes may be changed"
        )
    validators = {
        "manual_title": _validated_manual_title,
        "manual_published": _validated_manual_published,
        "metadata_source_url": _validated_metadata_url,
        "metadata_notes": _validated_metadata_notes,
    }
    changes = {key: validators[key](value) for key, value in data.items()}

    def metadata_assignments(values: dict[str, Any]) -> tuple[str, list[Any]]:
        return (
            ", ".join(f"{field} = ?" for field in _ITEM_METADATA_FIELDS),
            [values[field] for field in _ITEM_METADATA_FIELDS],
        )

    with LIBRARY_MUTATION_LOCK:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = _require_case(conn, case_id)
            row = _require_item(conn, case_id, item_id)
            if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
                raise RecoveredChannelError(
                    "Wait for the active job before editing video details", 409
                )
            if row["handback_status"] == "prepared":
                raise RecoveredChannelError(
                    "This video is on its way to TubeArchivist, so its name cannot be changed "
                    "here. After the next scan it is an ordinary library video, named by "
                    "TubeArchivist's title.",
                    409,
                )
            if (
                "manual_title" in changes
                and changes["manual_title"] != row["manual_title"]
                and "metadata_notes" not in changes
                and row["metadata_notes"] == _NAME_FROM_FOLDER_NOTE
            ):
                # The title no longer comes from the folder name.
                changes["metadata_notes"] = None
            merged = {**{key: row[key] for key in row.keys()}, **changes}
            old_name = _item_link_name(row)
            new_name = _item_link_name(merged)
            organized = (
                Path(row["organized_path"])
                if isinstance(row["organized_path"], str)
                else None
            )
            managed_root = (
                _managed_root_for_direct_link(organized, case["target_component"], old_name)
                if organized is not None
                else None
            )
            nested_entry: Path | None = None
            if organized is not None and managed_root is None:
                nested = _managed_root_for_nested_link(organized, case["target_component"])
                if nested is not None:
                    managed_root, nested_entry = nested
            needs_link_rename = bool(
                organized is not None and managed_root is not None and old_name != new_name
            )
            if not needs_link_rename:
                assignments, values = metadata_assignments(merged)
                conn.execute(
                    f"UPDATE recovered_channel_items SET {assignments}, "
                    "updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                    (*values, item_id),
                )
                if organized is not None:
                    conn.execute(
                        "UPDATE videos SET title = ?, published = ?, "
                        "last_updated = CURRENT_TIMESTAMP "
                        "WHERE video_id = ? AND symlink = ? AND status = 'recovered'",
                        (
                            merged["manual_title"] or row["video_id"],
                            merged["manual_published"],
                            row["video_id"],
                            row["organized_path"],
                        ),
                    )
                _event(
                    conn,
                    case_id,
                    "item_metadata_changed",
                    actor=actor,
                    item_id=item_id,
                    details={
                        **changes,
                        "link_renamed": False,
                        "link_kept_reason": (
                            "The link is outside the recovered channel folder"
                            if organized is not None
                            and managed_root is None
                            and old_name != new_name
                            else None
                        ),
                    },
                )
                conn.execute(
                    "UPDATE recovered_channel_cases SET updated_at = CURRENT_TIMESTAMP "
                    "WHERE case_id = ?",
                    (case_id,),
                )
                conn.commit()
                return _item_row(_item_with_owner(conn, item_id))
            component = case["target_component"]
            source = Path(row["source_path"])
            fingerprint_error = _fingerprint_error(row, case["source_channel_id"])
            conn.rollback()

        assert organized is not None and managed_root is not None
        if fingerprint_error:
            raise RecoveredChannelError(fingerprint_error, 409)
        try:
            expected_target = str(HOST_SOURCE_BASE / source.relative_to(SOURCE_DIR))
        except ValueError:
            raise RecoveredChannelError(
                "Recovered source is outside the configured source root", 409
            ) from None
        destination = managed_root / component / new_name
        root_fd: int | None = None
        component_fd: int | None = None
        nested_fds: list[int] = []
        try:
            with media_mutation_guard(
                paths=(organized, destination),
                action="rename this recovered channel link",
            ):
                root_fd, component_fd = _open_managed_component(
                    managed_root, component, create=False
                )
                # Where the existing link is: the channel folder itself, or a
                # folder of its own below it. Every step down is opened
                # without following links.
                old_dir_fd = component_fd
                old_entry = old_name
                if nested_entry is not None:
                    for directory in nested_entry.parts[:-1]:
                        old_dir_fd = os.open(directory, _DIRECTORY_FLAGS, dir_fd=old_dir_fd)
                        nested_fds.append(old_dir_fd)
                    old_entry = nested_entry.name
                old_state = _link_state_at(old_dir_fd, old_entry)
                resolved_target = resolve_media_source(organized)
                if (
                    old_state is None
                    or old_state["mode"] != stat.S_IFLNK
                    or (
                        old_state["target"] != expected_target
                        and (resolved_target is None or Path(resolved_target) != source)
                    )
                ):
                    raise RecoveredChannelError(
                        "The published link is missing or no longer points at its "
                        "inspected source; repair it before renaming",
                        409,
                    )
                link_target = old_state["target"]
                created_identity: tuple[int, int] | None = None
                new_state = _link_state_at(component_fd, new_name)
                if new_state is None:
                    os.symlink(link_target, new_name, dir_fd=component_fd)
                    new_state = _link_state_at(component_fd, new_name)
                    if new_state is None:
                        raise RecoveredChannelError(
                            "The renamed link disappeared during publication", 409
                        )
                    created_identity = (new_state["device"], new_state["inode"])
                elif not (
                    new_state["mode"] == stat.S_IFLNK
                    and new_state["target"] == link_target
                ):
                    raise RecoveredChannelError(
                        "Another entry already uses the new link name; it will "
                        "not be overwritten",
                        409,
                    )
                try:
                    with get_db() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        current_case = _require_case(conn, case_id)
                        current = _require_item(conn, case_id, item_id)
                        if (
                            current_case["target_component"] != component
                            or current["organized_path"] != str(organized)
                            or _item_link_name(current) != old_name
                            or _active_job(conn, case_id)
                            or _active_reference_repair(conn, case_id)
                        ):
                            raise RecoveredChannelError(
                                "The item changed while its link was being renamed", 409
                            )
                        owner_update = conn.execute(
                            "UPDATE videos SET symlink = ?, title = ?, published = ?, "
                            "last_updated = CURRENT_TIMESTAMP "
                            "WHERE video_id = ? AND symlink = ? AND status = 'recovered'",
                            (
                                str(destination),
                                merged["manual_title"] or row["video_id"],
                                merged["manual_published"],
                                row["video_id"],
                                str(organized),
                            ),
                        )
                        if owner_update.rowcount != 1:
                            raise RecoveredChannelError(
                                "Recovered database ownership no longer matches this item",
                                409,
                            )
                        assignments, values = metadata_assignments(merged)
                        item_update = conn.execute(
                            f"UPDATE recovered_channel_items SET {assignments}, "
                            "organized_path = ?, updated_at = CURRENT_TIMESTAMP "
                            "WHERE item_id = ? AND organized_path = ?",
                            (*values, str(destination), item_id, str(organized)),
                        )
                        if item_update.rowcount != 1:
                            raise RecoveredChannelError(
                                "Recovered item history changed during the rename", 409
                            )
                        _event(
                            conn,
                            case_id,
                            "item_metadata_changed",
                            actor=actor,
                            item_id=item_id,
                            details={
                                **changes,
                                "link_renamed": True,
                                "previous_path": str(organized),
                                "path": str(destination),
                            },
                        )
                        conn.execute(
                            "UPDATE recovered_channel_cases SET "
                            "updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
                            (case_id,),
                        )
                        _assert_pinned_managed_root(
                            managed_root, root_fd, component_fd, component
                        )
                        conn.commit()
                except Exception:
                    if created_identity is not None:
                        _remove_created_symlink_at(
                            component_fd, new_name, link_target, created_identity
                        )
                    raise
                # The database now owns the new name. Retire exactly the link
                # inode verified above; anything else at the old name stays.
                _remove_created_symlink_at(
                    old_dir_fd,
                    old_entry,
                    link_target,
                    (old_state["device"], old_state["inode"]),
                )
                if nested_entry is not None:
                    # Take the old video folder away if the link was all it
                    # held. Anything else in it (a poster, notes) keeps it.
                    parents = [component_fd, *nested_fds[:-1]]
                    for parent_fd, directory in reversed(
                        list(zip(parents, nested_entry.parts[:-1]))
                    ):
                        try:
                            os.rmdir(directory, dir_fd=parent_fd)
                        except OSError:
                            break
        except MediaReservationConflict as exc:
            raise RecoveredChannelError(str(exc), 409) from exc
        except OSError as exc:
            raise RecoveredChannelError(
                f"Could not safely rename the recovered link: {exc}", 409
            ) from exc
        finally:
            for descriptor in reversed(nested_fds):
                os.close(descriptor)
            if component_fd is not None:
                os.close(component_fd)
            if root_fd is not None:
                os.close(root_fd)
    log(f"✏️ [RECOVERED CHANNEL] Renamed link {organized} -> {destination}")
    with get_db() as conn:
        return _item_row(_item_with_owner(conn, item_id))


def bulk_decision(
    case_id: str,
    item_ids: list[str],
    decision: str,
    actor: str | None = None,
) -> int:
    if (
        not isinstance(item_ids, list)
        or not item_ids
        or len(item_ids) > _MAX_BATCH
        or any(not isinstance(item_id, str) or not item_id for item_id in item_ids)
    ):
        raise RecoveredChannelError(
            f"item_ids must contain 1 to {_MAX_BATCH} item IDs"
        )
    if len(set(item_ids)) != len(item_ids):
        raise RecoveredChannelError("item_ids must not contain duplicates")
    if decision not in {"pending", "approved", "hold"}:
        raise RecoveredChannelError("decision must be pending, approved, or hold")
    updated = 0
    # Validate the whole batch before applying any decision.
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = _require_case(conn, case_id)
        if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
            raise RecoveredChannelError("Wait for the active job before editing items", 409)
        rows = [
            _require_item(conn, case_id, item_id)
            for item_id in item_ids
        ]
        if decision == "approved":
            duplicate_ids = [
                video_id
                for video_id, count in Counter(row["video_id"] for row in rows).items()
                if count > 1
            ]
            if duplicate_ids:
                raise RecoveredChannelError(
                    "Approve only one physical candidate for each exact video ID",
                    409,
                )
        for row in rows:
            if row["organized_path"]:
                raise RecoveredChannelError("Organized items are immutable history", 409)
            if decision == "approved":
                if (
                    row["inspection_status"] != "completed"
                    or row["health_tier"] not in {"clear", "minimal", "serious"}
                    or not isinstance(row["sha256"], str)
                    or _SHA256_RE.fullmatch(row["sha256"]) is None
                ):
                    raise RecoveredChannelError(
                        "Every approved item needs a completed checksum-bound inspection",
                        409,
                    )
                error = _fingerprint_error(row, case["source_channel_id"])
                if error:
                    raise RecoveredChannelError(error, 409)
                duplicate = conn.execute(
                    """
                    SELECT item_id FROM recovered_channel_items
                    WHERE case_id = ? AND video_id = ? AND decision = 'approved'
                      AND organized_path IS NULL AND item_id NOT IN ({})
                    LIMIT 1
                    """.format(",".join("?" for _ in item_ids)),
                    (case_id, row["video_id"], *item_ids),
                ).fetchone()
                if duplicate:
                    raise RecoveredChannelError(
                        "Another candidate with this exact video ID is already approved",
                        409,
                    )
        for row in rows:
            try:
                conn.execute(
                    "UPDATE recovered_channel_items SET decision = ?, error = NULL, "
                    "updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                    (decision, row["item_id"]),
                )
            except sqlite3.IntegrityError as exc:
                raise RecoveredChannelError(
                    "Another candidate with this exact video ID is already approved",
                    409,
                ) from exc
            updated += 1
        _event(
            conn,
            case_id,
            "bulk_decision_changed",
            actor=actor,
            details={"decision": decision, "item_ids": item_ids},
        )
        conn.execute(
            "UPDATE recovered_channel_cases SET updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
            (case_id,),
        )
        conn.commit()
    return updated


def _classify_diagnosis(result: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    source = result.get("source") if isinstance(result.get("source"), dict) else {}
    decode = source.get("decode") if isinstance(source.get("decode"), dict) else {}
    streams = decode.get("streams") if isinstance(decode.get("streams"), list) else []
    findings: list[dict[str, Any]] = []
    serious = False
    represented_messages: set[str] = set()
    decoded_endpoints: list[tuple[str, object, float]] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        stream_type = stream.get("type") or "media"
        stream_index = stream.get("index")
        messages = [str(message) for message in stream.get("messages") or []]
        if not stream.get("clean", False):
            serious = True
            finding = {
                "code": "decode_error",
                "severity": "serious",
                "stream_type": stream_type,
                "stream_index": stream_index,
                "message": f"{stream_type.title()} stream {stream_index} did not decode cleanly.",
                "details": messages,
            }
            findings.append(finding)
            represented_messages.update(messages)
        actual = stream.get("decoded_duration_seconds")
        declared = stream.get("declared_duration_seconds")
        try:
            positive_endpoint = math.isfinite(float(actual)) and float(actual) > 0
        except (TypeError, ValueError):
            positive_endpoint = False
        if not positive_endpoint:
            serious = True
            findings.append({
                "code": "no_positive_decoded_endpoint",
                "severity": "serious",
                "stream_type": stream_type,
                "stream_index": stream_index,
                "message": (
                    f"{stream_type.title()} stream {stream_index} has no positive "
                    "decoded endpoint; completeness cannot be established."
                ),
                "actual_seconds": actual,
            })
        else:
            decoded_endpoints.append((stream_type, stream_index, float(actual)))
        if salvage._materially_short(actual, declared):
            serious = True
            findings.append({
                "code": "declared_duration_shortfall",
                "severity": "serious",
                "stream_type": stream_type,
                "stream_index": stream_index,
                "message": f"{stream_type.title()} stream {stream_index} ends materially before its declared duration.",
                "actual_seconds": actual,
                "expected_seconds": declared,
            })
    video_endpoints = [item for item in decoded_endpoints if item[0] == "video"]
    audio_endpoints = [item for item in decoded_endpoints if item[0] == "audio"]
    if video_endpoints and audio_endpoints:
        primary_video = video_endpoints[0]
        for audio in audio_endpoints:
            shorter, longer = sorted((primary_video[2], audio[2]))
            if not salvage._materially_short(shorter, longer):
                continue
            serious = True
            findings.append({
                "code": "stream_endpoint_divergence",
                "severity": "serious",
                "stream_type": "audio",
                "stream_index": audio[1],
                "message": (
                    "Primary video and audio decoded endpoints differ materially; "
                    "one stream may cut off early."
                ),
                "video_seconds": primary_video[2],
                "audio_seconds": audio[2],
            })
    expected = result.get("expected_duration_seconds")
    readable = source.get("readable_duration_seconds")
    if salvage._materially_short(readable, expected):
        serious = True
        findings.append({
            "code": "expected_duration_shortfall",
            "severity": "serious",
            "message": "Decoded media ends materially before the operator-supplied duration.",
            "actual_seconds": readable,
            "expected_seconds": expected,
        })
    for warning in source.get("warnings") or []:
        warning_text = str(warning)
        if warning_text in represented_messages:
            continue
        findings.append({
            "code": "diagnostic_warning",
            "severity": "minimal" if not serious else "serious",
            "message": warning_text,
        })
    if serious:
        return "serious", findings
    if findings or result.get("assessment") == "warning":
        return "minimal", findings
    return "clear", findings


def _job_cancel_requested(job_id: str) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT cancel_requested FROM recovered_channel_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    return bool(row and row["cancel_requested"])


def _launch(job_id: str, target, kind: str = "organize") -> None:
    def runner() -> None:
        try:
            target(job_id)
        except Exception as exc:  # durable worker boundary
            _persist_worker_failure(job_id, exc)
        finally:
            with _runtime_lock:
                _threads.pop(job_id, None)
                _thread_kinds.pop(job_id, None)
                _active_salvage_jobs.pop(job_id, None)
            if kind == "inspect":
                try:
                    _dispatch_inspections()
                except Exception as exc:  # noqa: BLE001 — worker boundary
                    log(
                        "❌ [RECOVERED CHANNEL] Could not start the next queued "
                        f"inspection: {exc}"
                    )

    thread = threading.Thread(
        target=runner,
        daemon=True,
        name=f"recovered-channel-{job_id[:8]}",
    )
    with _runtime_lock:
        _threads[job_id] = thread
        _thread_kinds[job_id] = kind
    try:
        thread.start()
    except Exception as exc:
        with _runtime_lock:
            _threads.pop(job_id, None)
            _thread_kinds.pop(job_id, None)
        _persist_worker_failure(job_id, exc)
        raise RecoveredChannelError(
            f"Could not start the recovered-channel worker: {exc}", 503
        ) from exc


# Throughout the inspection code a video's decision is reset with
# ``CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END``: an
# inspection must never change the decision on a video that is already
# published, because its link exists whatever the decode finds.


def _settle_case_after_job(conn: sqlite3.Connection, case_id: str, job_id: str) -> None:
    """Put the case where it stands once a job has ended.

    Inspecting unpublished videos leads to review. Checking videos that
    already have links, or preparing videos for TubeArchivist, decides
    nothing, so the case returns to the status it had before.
    """
    row = conn.execute(
        "SELECT payload_json FROM recovered_channel_jobs WHERE job_id = ?", (job_id,)
    ).fetchone()
    payload = _decode_json(row["payload_json"], {}) if row is not None else {}
    status = "review"
    if isinstance(payload, dict) and payload.get("scope") in {
        "linked", "handback", "youtube_names"
    }:
        resume = payload.get("resume_status")
        status = resume if isinstance(resume, str) and resume else "review"
    conn.execute(
        "UPDATE recovered_channel_cases SET status = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
        (status, case_id),
    )


def _persist_worker_failure(job_id: str, error: Exception) -> None:
    message = (str(error) or error.__class__.__name__)[:2000]
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT case_id, kind, status FROM recovered_channel_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or row["status"] in _TERMINAL_JOB_STATES:
                return
            conn.execute(
                """
                UPDATE recovered_channel_jobs
                SET status = 'failed', completed_at = ?, error = ?
                WHERE job_id = ?
                """,
                (_now(), message, job_id),
            )
            if row["kind"] == "inspect":
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET inspection_status = 'pending', decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END,
                        error = 'Inspection worker stopped unexpectedly; resume the case',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE case_id = ? AND inspection_status = 'inspecting'
                    """,
                    (row["case_id"],),
                )
            _settle_case_after_job(conn, row["case_id"], job_id)
            _event(
                conn,
                row["case_id"],
                "worker_failed",
                details={"job_id": job_id, "kind": row["kind"], "error": message},
            )
            conn.commit()
        log(f"❌ [RECOVERED CHANNEL] Worker {job_id} failed: {message}")
    except Exception as persist_error:  # avoid hiding the original thread failure
        log(
            "❌ [RECOVERED CHANNEL] Could not persist worker failure "
            f"for {job_id}: {persist_error}; original error: {message}"
        )


def start_inspection(
    case_id: str,
    rescan: bool = False,
    actor: str | None = None,
    background: bool = True,
    scope: str = "unpublished",
) -> dict[str, Any]:
    """Queue a full decode of a case's videos.

    ``unpublished`` is the workflow's Step 2: videos without a link, whose
    result decides what gets published. ``linked`` checks videos that already
    have a link, such as those brought in from an existing folder. That check
    is information only: no decision, link or case status changes.
    """
    if scope not in {"unpublished", "linked"}:
        raise RecoveredChannelError("scope must be unpublished or linked")
    linked = scope == "linked"
    # A video on its way to TubeArchivist is not checked: its import rewrites
    # the file, so a check in between could only report that it changed.
    published = "IS NOT NULL AND handback_status IS NULL" if linked else "IS NULL"
    _recover_orphaned_jobs()
    _sync_case_inventory(case_id)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = _require_case(conn, case_id)
        if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
            raise RecoveredChannelError("This case already has an active job", 409)
        if rescan:
            rows = conn.execute(
                "SELECT item_id FROM recovered_channel_items "
                f"WHERE case_id = ? AND organized_path {published} ORDER BY video_id, source_path",
                (case_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT item_id FROM recovered_channel_items
                WHERE case_id = ? AND organized_path {published}
                  AND inspection_status != 'completed'
                ORDER BY video_id, source_path
                """,
                (case_id,),
            ).fetchall()
        item_ids = [row["item_id"] for row in rows]
        if not item_ids:
            raise RecoveredChannelError(
                "Every linked video has already been checked" if linked
                else "No items currently require inspection",
                409,
            )
        job_id = secrets.token_hex(12)
        payload: dict[str, Any] = {"item_ids": item_ids}
        if linked:
            payload.update({"scope": "linked", "resume_status": case["status"]})
        try:
            conn.execute(
                """
                INSERT INTO recovered_channel_jobs
                    (job_id, case_id, kind, status, total, payload_json, queue_rank)
                VALUES (?, ?, 'inspect', 'queued', ?, ?,
                        (SELECT COALESCE(MAX(queue_rank), 0) + 1
                         FROM recovered_channel_jobs))
                """,
                (job_id, case_id, len(item_ids), _json(payload)),
            )
        except sqlite3.IntegrityError as exc:
            raise RecoveredChannelError(
                "This case already has an active job", 409
            ) from exc
        placeholders = ",".join("?" for _ in item_ids)
        conn.execute(
            f"""
            UPDATE recovered_channel_items
            SET inspection_status = 'pending', decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END, error = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE case_id = ? AND item_id IN ({placeholders})
            """,
            (case_id, *item_ids),
        )
        if not linked:
            conn.execute(
                "UPDATE recovered_channel_cases SET status = 'inspecting', "
                "updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
                (case_id,),
            )
        _event(
            conn,
            case_id,
            "inspection_started",
            actor=actor,
            details={
                "job_id": job_id, "items": len(item_ids),
                "rescan": bool(rescan), "scope": scope,
            },
        )
        conn.commit()
        job = _job_row(
            conn.execute(
                "SELECT * FROM recovered_channel_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        )
    if background:
        _dispatch_inspections(raise_for=job_id)
        job = get_job(case_id, job_id)
    else:
        try:
            run_inspection_job(job_id)
        except Exception as exc:
            _persist_worker_failure(job_id, exc)
        job = get_job(case_id, job_id)
    return job


def _wait_for_salvage_job(parent_job_id: str, child_job_id: str) -> dict[str, Any]:
    while True:
        child = salvage.get_job(child_job_id)
        if child is None:
            raise RecoveredChannelError("Media diagnosis state disappeared", 500)
        if child["status"] in {"completed", "failed", "cancelled"}:
            return child
        if _job_cancel_requested(parent_job_id):
            salvage.cancel_job(child_job_id)
        time.sleep(0.2)


def _terminalize_prestart_cancel(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> None:
    """Make a legacy/pre-start cancelling row terminal and retryable."""
    conn.execute(
        "UPDATE recovered_channel_jobs SET status = 'cancelled', "
        "cancel_requested = 1, completed_at = ? "
        "WHERE job_id = ? AND status = 'cancelling'",
        (_now(), row["job_id"]),
    )
    if row["kind"] == "inspect":
        conn.execute(
            """
            UPDATE recovered_channel_items
            SET inspection_status = 'pending', decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END,
                error = 'Inspection cancelled before it started',
                updated_at = CURRENT_TIMESTAMP
            WHERE case_id = ? AND inspection_status = 'inspecting'
            """,
            (row["case_id"],),
        )
    _settle_case_after_job(conn, row["case_id"], row["job_id"])
    _event(
        conn,
        row["case_id"],
        "job_cancelled",
        details={"job_id": row["job_id"], "kind": row["kind"], "before_start": True},
    )
    conn.commit()


def run_inspection_job(job_id: str) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE job_id = ? AND kind = 'inspect'",
            (job_id,),
        ).fetchone()
        if row is None:
            raise RecoveredChannelError("Inspection job not found", 404)
        if row["status"] == "cancelling":
            _terminalize_prestart_cancel(conn, row)
            return
        if row["status"] not in {"queued", "interrupted"}:
            return
        payload = _decode_json(row["payload_json"], {})
        item_ids = payload.get("item_ids") if isinstance(payload, dict) else None
        if not isinstance(item_ids, list):
            item_ids = []
        case_id = row["case_id"]
        linked_scope = isinstance(payload, dict) and payload.get("scope") == "linked"
        cursor = conn.execute(
            "UPDATE recovered_channel_jobs SET status = 'running', started_at = ?, "
            "completed_at = NULL, error = NULL WHERE job_id = ? "
            "AND status IN ('queued', 'interrupted')",
            (_now(), job_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        conn.commit()

    success_count = 0
    fail_count = 0
    cancelled = False
    for position, item_id in enumerate(item_ids, start=1):
        if _job_cancel_requested(job_id):
            cancelled = True
            break
        with get_db() as conn:
            case = _require_case(conn, case_id)
            item = _require_item(conn, case_id, item_id)
            # A job checks either videos without a link or videos with one.
            # An item that changed sides since the job was queued is skipped.
            if bool(item["organized_path"]) != linked_scope:
                conn.execute(
                    "UPDATE recovered_channel_jobs SET current = ? WHERE job_id = ?",
                    (position, job_id),
                )
                conn.commit()
                continue
            fingerprint_error = _fingerprint_error(item, case["source_channel_id"])
            if fingerprint_error:
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET inspection_status = 'inconclusive', health_tier = 'inconclusive',
                        decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END, error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE item_id = ?
                    """,
                    (fingerprint_error, item_id),
                )
                conn.execute(
                    "UPDATE recovered_channel_jobs SET current = ?, fail_count = fail_count + 1 "
                    "WHERE job_id = ?",
                    (position, job_id),
                )
                conn.commit()
                fail_count += 1
                continue
            conn.execute(
                """
                UPDATE recovered_channel_items
                SET inspection_status = 'inspecting', decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END, error = NULL,
                    updated_at = CURRENT_TIMESTAMP WHERE item_id = ?
                """,
                (item_id,),
            )
            conn.commit()
            source_path = item["source_path"]
            expected = item["expected_duration_seconds"]

        child: dict[str, Any] | None = None
        while not _job_cancel_requested(job_id):
            child, message, status = salvage.start_job(
                source_path,
                "diagnose",
                expected_duration_seconds=expected,
            )
            if child is not None:
                break
            if status == 429:
                time.sleep(0.5)
                continue
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET inspection_status = 'inconclusive', health_tier = 'inconclusive',
                        decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END, error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE item_id = ?
                    """,
                    (message or "Could not start media diagnosis", item_id),
                )
                conn.commit()
            fail_count += 1
            break
        if child is None:
            if _job_cancel_requested(job_id):
                cancelled = True
                break
            with get_db() as conn:
                conn.execute(
                    "UPDATE recovered_channel_jobs SET current = ?, fail_count = ? WHERE job_id = ?",
                    (position, fail_count, job_id),
                )
                conn.commit()
            continue

        child_id = child["id"]
        with _runtime_lock:
            _active_salvage_jobs[job_id] = child_id
        child = _wait_for_salvage_job(job_id, child_id)
        with _runtime_lock:
            _active_salvage_jobs.pop(job_id, None)
        if child["status"] == "completed" and isinstance(child.get("result"), dict):
            diagnosis = child["result"]
            health, findings = _classify_diagnosis(diagnosis)
            persisted = dict(diagnosis)
            persisted["workflow_findings"] = findings
            source = diagnosis.get("source") if isinstance(diagnosis.get("source"), dict) else {}
            checksum = source.get("sha256")
            if not isinstance(checksum, str) or _SHA256_RE.fullmatch(checksum) is None:
                health = "inconclusive"
                error = "Diagnosis did not return a trustworthy SHA-256"
                checksum = None
                fail_count += 1
            else:
                error = None
                success_count += 1
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET inspection_status = ?, health_tier = ?, diagnosis_json = ?,
                        sha256 = ?, decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END, error = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE item_id = ?
                    """,
                    (
                        "completed" if checksum else "inconclusive",
                        health,
                        _json(persisted),
                        checksum,
                        error,
                        item_id,
                    ),
                )
                _event(
                    conn,
                    case_id,
                    "item_inspected",
                    item_id=item_id,
                    details={"health_tier": health, "sha256": checksum},
                )
                conn.commit()
        else:
            if child["status"] == "cancelled":
                cancelled = True
                error = "Inspection cancelled"
                status_value = "pending"
                health = None
            else:
                error = child.get("error") or "Media diagnosis failed"
                status_value = "inconclusive"
                health = "inconclusive"
                fail_count += 1
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE recovered_channel_items
                    SET inspection_status = ?, health_tier = ?, decision = CASE WHEN organized_path IS NULL THEN 'pending' ELSE decision END,
                        error = ?, updated_at = CURRENT_TIMESTAMP WHERE item_id = ?
                    """,
                    (status_value, health, error, item_id),
                )
                conn.commit()
        with get_db() as conn:
            conn.execute(
                """
                UPDATE recovered_channel_jobs
                SET current = ?, success_count = ?, fail_count = ? WHERE job_id = ?
                """,
                (position, success_count, fail_count, job_id),
            )
            conn.commit()
        if cancelled:
            break

    final_status = "cancelled" if cancelled else "completed"
    with get_db() as conn:
        cursor = conn.execute(
            """
            UPDATE recovered_channel_jobs
            SET status = ?, success_count = ?, fail_count = ?, completed_at = ?,
                error = ? WHERE job_id = ? AND status IN ('running', 'cancelling')
            """,
            (
                final_status,
                success_count,
                fail_count,
                _now(),
                f"{fail_count} item(s) need review" if fail_count and not cancelled else None,
                job_id,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        _settle_case_after_job(conn, case_id, job_id)
        _event(
            conn,
            case_id,
            "inspection_finished",
            details={
                "job_id": job_id,
                "status": final_status,
                "success_count": success_count,
                "fail_count": fail_count,
            },
        )
        conn.commit()


def get_job(case_id: str, job_id: str) -> dict[str, Any]:
    _recover_orphaned_jobs()
    with get_db() as conn:
        _require_case(conn, case_id)
        row = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND job_id = ?",
            (case_id, job_id),
        ).fetchone()
        if row is None:
            raise RecoveredChannelError("Recovered channel job not found", 404)
        return _job_with_queue(conn, row)


def _job_attention(case: sqlite3.Row, job: dict[str, Any] | None, counts: dict[str, int]) -> str:
    """One word for what an investigation needs from the administrator."""
    if job is not None and job["status"] in _ACTIVE_JOB_STATES:
        return "queued" if job["status"] == "queued" else "running"
    if job is not None and job["status"] in {"failed", "interrupted"}:
        return "needs_restart"
    if counts["remaining"] == 0 and counts["organized"] > 0:
        return "published"
    if counts["remaining_finished"] > 0:
        return "ready_for_review"
    if counts["remaining"] > 0:
        return "needs_inspection"
    return "idle"


def list_job_overview() -> dict[str, Any]:
    """Every investigation with its current or most recent job.

    This is what lets an administrator leave the page and find the work
    again: running and queued jobs first in queue order, then investigations
    whose latest job finished or stopped, most recent first.
    """
    _recover_orphaned_jobs()
    with get_db() as conn:
        queued = _queued_inspection_ids(conn)
        cases = conn.execute("SELECT * FROM recovered_channel_cases").fetchall()
        entries: list[dict[str, Any]] = []
        for case in cases:
            latest = conn.execute(
                "SELECT * FROM recovered_channel_jobs WHERE case_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (case["case_id"],),
            ).fetchone()
            counts_row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS finished,
                       SUM(CASE WHEN organized_path IS NULL THEN 1 ELSE 0 END) AS remaining,
                       SUM(CASE WHEN organized_path IS NULL AND inspection_status IN ('completed', 'inconclusive') THEN 1 ELSE 0 END) AS remaining_finished,
                       SUM(CASE WHEN organized_path IS NULL AND health_tier IN ('serious', 'inconclusive') THEN 1 ELSE 0 END) AS review,
                       SUM(CASE WHEN organized_path IS NOT NULL THEN 1 ELSE 0 END) AS organized
                FROM recovered_channel_items WHERE case_id = ?
                """,
                (case["case_id"],),
            ).fetchone()
            counts = {key: int(counts_row[key] or 0) for key in counts_row.keys()}
            job = _job_row(latest) if latest is not None else None
            if job is not None and job["job_id"] in queued:
                job["queue_position"] = queued.index(job["job_id"]) + 1
                job["queue_length"] = len(queued)
            entries.append({
                "case_id": case["case_id"],
                "source_channel_id": case["source_channel_id"],
                "target_channel_name": case["target_channel_name"],
                "target_component": case["target_component"],
                "case_status": case["status"],
                "updated_at": case["updated_at"],
                "counts": counts,
                "job": job,
                "attention": _job_attention(case, job, counts),
            })

    def order(entry: dict[str, Any]) -> tuple[int, int, str]:
        job = entry["job"]
        if job is not None and job["status"] in {"running", "cancelling"}:
            return (0, 0, "")
        if job is not None and job["status"] == "queued":
            return (1, int(job["queue_position"] or 0), "")
        return (2, 0, "")

    active = sorted(
        (entry for entry in entries if order(entry)[0] < 2), key=order
    )
    rest = sorted(
        (entry for entry in entries if order(entry)[0] == 2),
        key=lambda entry: str(
            (entry["job"] or {}).get("completed_at") or entry["updated_at"] or ""
        ),
        reverse=True,
    )
    cutoff = datetime.now(timezone.utc).timestamp() - _RECENT_JOB_DAYS * 86400
    finished: list[dict[str, Any]] = []
    for entry in rest:
        job = entry["job"]
        if job is None or job["status"] not in _TERMINAL_JOB_STATES:
            continue
        completed = job.get("completed_at")
        try:
            stamp = datetime.fromisoformat(str(completed)).timestamp()
        except (TypeError, ValueError):
            continue
        if stamp >= cutoff:
            finished.append({
                "job_id": job["job_id"],
                "case_id": entry["case_id"],
                "kind": job["kind"],
                "status": job["status"],
                "completed_at": completed,
                "target_channel_name": entry["target_channel_name"],
            })
    return {
        "cases": [*active, *rest],
        "running_count": sum(1 for entry in active if order(entry)[0] == 0),
        "queued_count": sum(1 for entry in active if order(entry)[0] == 1),
        # Recently finished or stopped jobs. The browser remembers which of
        # these the administrator has already seen.
        "finished": finished,
    }


def move_queued_job(
    case_id: str,
    job_id: str,
    direction: str,
    actor: str | None = None,
) -> dict[str, Any]:
    """Reorder one waiting inspection: ``up``, ``down``, or ``top``."""
    if direction not in {"up", "down", "top"}:
        raise RecoveredChannelError("direction must be up, down, or top")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _require_case(conn, case_id)
        row = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND job_id = ?",
            (case_id, job_id),
        ).fetchone()
        if row is None:
            raise RecoveredChannelError("Recovered channel job not found", 404)
        queued = _queued_inspection_ids(conn)
        if job_id not in queued:
            raise RecoveredChannelError(
                "Only an inspection that is still waiting can be reordered", 409
            )
        index = queued.index(job_id)
        target = {"up": index - 1, "down": index + 1, "top": 0}[direction]
        target = max(0, min(len(queued) - 1, target))
        if target != index:
            queued.insert(target, queued.pop(index))
            # Renumber the whole waiting line so ranks stay dense and ordered.
            for rank, queued_id in enumerate(queued, start=1):
                conn.execute(
                    "UPDATE recovered_channel_jobs SET queue_rank = ? WHERE job_id = ?",
                    (rank, queued_id),
                )
            # New jobs append after every existing rank, including finished
            # ones, so lift the waiting line above the historical maximum.
            floor = conn.execute(
                "SELECT COALESCE(MAX(queue_rank), 0) AS top "
                "FROM recovered_channel_jobs WHERE status != 'queued' OR kind != 'inspect'"
            ).fetchone()["top"]
            if floor:
                conn.execute(
                    "UPDATE recovered_channel_jobs SET queue_rank = queue_rank + ? "
                    "WHERE kind = 'inspect' AND status = 'queued'",
                    (int(floor),),
                )
            _event(
                conn,
                case_id,
                "job_reordered",
                actor=actor,
                details={"job_id": job_id, "direction": direction, "position": target + 1},
            )
        conn.commit()
        fresh = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return _job_with_queue(conn, fresh)


def cancel_job(
    case_id: str, job_id: str, actor: str | None = None
) -> dict[str, Any]:
    with get_db() as conn:
        _require_case(conn, case_id)
        row = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND job_id = ?",
            (case_id, job_id),
        ).fetchone()
        if row is None:
            raise RecoveredChannelError("Recovered channel job not found", 404)
        if row["status"] in _TERMINAL_JOB_STATES:
            return _job_row(row)
        cursor = conn.execute(
            """
            UPDATE recovered_channel_jobs
            SET cancel_requested = 1,
                status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE 'cancelling' END,
                completed_at = CASE WHEN status = 'queued' THEN ? ELSE completed_at END
            WHERE case_id = ? AND job_id = ?
              AND status IN ('queued', 'running', 'cancelling')
            RETURNING *
            """,
            (_now(), case_id, job_id),
        )
        updated = cursor.fetchone()
        if updated is None:
            conn.rollback()
            fresh = conn.execute(
                "SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND job_id = ?",
                (case_id, job_id),
            ).fetchone()
            if fresh is None:
                raise RecoveredChannelError("Recovered channel job not found", 404)
            return _job_row(fresh)
        terminal_cancel = updated["status"] == "cancelled"
        if terminal_cancel:
            _settle_case_after_job(conn, case_id, job_id)
        _event(
            conn,
            case_id,
            "job_cancelled" if terminal_cancel else "job_cancel_requested",
            actor=actor,
            details={"job_id": job_id, "kind": row["kind"]},
        )
        conn.commit()
        if terminal_cancel:
            return _job_row(updated)
    with _runtime_lock:
        child_id = _active_salvage_jobs.get(job_id)
    if child_id:
        salvage.cancel_job(child_id)
    return get_job(case_id, job_id)


def _target_folder_error(component: str, *, allow_missing: bool = True) -> str | None:
    try:
        root_stat = os.lstat(TARGET_DIR)
    except FileNotFoundError:
        return "Target root is unavailable; verify the configured mount"
    except OSError as exc:
        return f"Target root is unavailable: {exc}"
    if not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode):
        return "Target root must be a real directory"
    folder = TARGET_DIR / component
    if not os.path.lexists(folder):
        return None if allow_missing else "Target folder does not exist"
    try:
        folder_stat = os.lstat(folder)
    except OSError as exc:
        return f"Target folder is unavailable: {exc}"
    if stat.S_ISLNK(folder_stat.st_mode) or not stat.S_ISDIR(folder_stat.st_mode):
        return "Target folder must be a real directory"
    if not path_in_allowed_tree(folder, (TARGET_DIR,)):
        return "Target folder escaped TARGET_DIR"
    return None


def _destination_state(path: Path) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    try:
        entry = os.lstat(path)
        return {
            "mode": stat.S_IFMT(entry.st_mode),
            "device": entry.st_dev,
            "inode": entry.st_ino,
            "target": os.readlink(path) if stat.S_ISLNK(entry.st_mode) else None,
        }
    except OSError:
        return {"unreadable": True}


_DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)


def _open_managed_component(
    managed_root: Path,
    component: str,
    *,
    create: bool,
) -> tuple[int, int]:
    """Open and pin one configured managed root plus a validated component."""
    try:
        root_fd = os.open(managed_root, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise RecoveredChannelError(f"Target root is unavailable: {exc}", 409) from exc
    component_fd: int | None = None
    try:
        if create:
            try:
                os.mkdir(component, mode=0o755, dir_fd=root_fd)
            except FileExistsError:
                pass
        component_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=root_fd)
        _assert_pinned_managed_root(
            managed_root, root_fd, component_fd, component
        )
        return root_fd, component_fd
    except OSError as exc:
        if component_fd is not None:
            os.close(component_fd)
        os.close(root_fd)
        raise RecoveredChannelError(
            f"Recovered target folder is unavailable or unsafe: {exc}", 409
        ) from exc
    except Exception:
        if component_fd is not None:
            os.close(component_fd)
        os.close(root_fd)
        raise


def _assert_pinned_managed_root(
    managed_root: Path, root_fd: int, component_fd: int, component: str
) -> None:
    """Require configured names to still identify both open directories."""
    try:
        open_root = os.fstat(root_fd)
        named_root = os.stat(managed_root, follow_symlinks=False)
        open_component = os.fstat(component_fd)
        named_component = os.stat(
            component, dir_fd=root_fd, follow_symlinks=False
        )
    except OSError as exc:
        raise RecoveredChannelError(
            "Recovered target directories changed during publication", 409
        ) from exc
    if (
        not stat.S_ISDIR(open_root.st_mode)
        or not stat.S_ISDIR(named_root.st_mode)
        or not stat.S_ISDIR(open_component.st_mode)
        or not stat.S_ISDIR(named_component.st_mode)
        or (open_root.st_dev, open_root.st_ino)
        != (named_root.st_dev, named_root.st_ino)
        or (open_component.st_dev, open_component.st_ino)
        != (named_component.st_dev, named_component.st_ino)
    ):
        raise RecoveredChannelError(
            "Recovered target directories changed during publication", 409
        )


def _link_state_at(directory_fd: int, filename: str) -> dict[str, Any] | None:
    try:
        entry = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return {
        "mode": stat.S_IFMT(entry.st_mode),
        "device": entry.st_dev,
        "inode": entry.st_ino,
        "target": (
            os.readlink(filename, dir_fd=directory_fd)
            if stat.S_ISLNK(entry.st_mode)
            else None
        ),
    }


def _read_managed_link_state(
    managed_root: Path, component: str, filename: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Read link health through no-follow directory descriptors.

    ``parent_status`` is ``missing`` only when the channel component is absent
    beneath an existing configured root and can be recreated by the guarded
    repair endpoint. A missing configured root can indicate a mount outage and
    is unsafe; it must never be recreated on underlying container storage.
    """
    root_fd: int | None = None
    component_fd: int | None = None
    try:
        root_fd = os.open(managed_root, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        return None, "unsafe"
    except OSError:
        return None, "unsafe"
    try:
        try:
            component_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            # ELOOP/ENOTDIR/permission errors include symlinked or otherwise
            # unsafe components and must never offer a repair action.
            return None, "unsafe"
        try:
            _assert_pinned_managed_root(
                managed_root, root_fd, component_fd, component
            )
        except RecoveredChannelError:
            return None, "unsafe"
        try:
            return _link_state_at(component_fd, filename), None
        except OSError:
            return None, "unsafe"
    finally:
        if component_fd is not None:
            os.close(component_fd)
        os.close(root_fd)


def _read_managed_nested_link_state(
    managed_root: Path, component: str, relative_entry: Path
) -> tuple[dict[str, Any] | None, str | None]:
    """Read one direct or nested link without following any parent symlink."""
    parts = relative_entry.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None, "unsafe"
    root_fd: int | None = None
    current_fd: int | None = None
    opened: list[int] = []
    try:
        root_fd = os.open(managed_root, _DIRECTORY_FLAGS)
    except OSError:
        return None, "unsafe"
    try:
        current_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=root_fd)
        opened.append(current_fd)
        _assert_pinned_managed_root(managed_root, root_fd, current_fd, component)
        for directory in parts[:-1]:
            current_fd = os.open(directory, _DIRECTORY_FLAGS, dir_fd=current_fd)
            opened.append(current_fd)
        return _link_state_at(current_fd, parts[-1]), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, RecoveredChannelError):
        return None, "unsafe"
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)
        if root_fd is not None:
            os.close(root_fd)


def _remove_created_symlink_at(
    directory_fd: int,
    filename: str,
    expected_target: str,
    expected_identity: tuple[int, int],
) -> None:
    """Rollback only the exact symlink inode created by this operation."""
    try:
        state = _link_state_at(directory_fd, filename)
        if (
            state is None
            or state["mode"] != stat.S_IFLNK
            or (state["device"], state["inode"]) != expected_identity
            or state["target"] != expected_target
        ):
            log(
                "⛔ Refusing recovered-link rollback because its pinned entry changed: "
                f"{filename}"
            )
            return
        os.unlink(filename, dir_fd=directory_fd)
    except OSError as exc:
        log(f"❌ Could not roll back recovered link {filename}: {exc}")


def _validated_organization_scope(value: object = "approved") -> str:
    if not isinstance(value, str) or value not in _ORGANIZATION_SCOPES:
        raise RecoveredChannelError(
            "scope must be approved or likely_usable"
        )
    return value


def _unorganized_case_rows(
    conn: sqlite3.Connection, case_id: str
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM recovered_channel_items
        WHERE case_id = ? AND organized_path IS NULL
        ORDER BY video_id, source_path
        """,
        (case_id,),
    ).fetchall()


def _selected_organization_rows(
    rows: list[sqlite3.Row], scope: str
) -> list[sqlite3.Row]:
    if scope == "approved":
        return [row for row in rows if row["decision"] == "approved"]
    return [
        row
        for row in rows
        if row["decision"] != "hold"
        and row["health_tier"] in {"clear", "minimal"}
    ]


def _organization_selection_state(
    rows: list[sqlite3.Row], scope: str
) -> list[dict[str, Any]]:
    # Likely-only ambiguity depends on every unorganized non-held sibling,
    # including Serious and inconclusive copies. Bind the whole unorganized
    # case snapshot so a hold, inspection, or newly discovered duplicate
    # invalidates the dry run. The legacy approved scope remains narrower.
    relevant = rows if scope == "likely_usable" else _selected_organization_rows(
        rows, scope
    )
    return [
        {
            "item_id": row["item_id"],
            "video_id": row["video_id"],
            "source_path": row["source_path"],
            "suffix": row["suffix"],
            "inspection_status": row["inspection_status"],
            "health_tier": row["health_tier"],
            "decision": row["decision"],
            "expected_duration_seconds": row["expected_duration_seconds"],
            "sha256": row["sha256"],
            "link_name": _item_link_name(row),
            "fingerprint": [
                row[name]
                for name in (
                    "size_bytes",
                    "device",
                    "inode",
                    "mtime_ns",
                    "ctime_ns",
                )
            ],
        }
        for row in relevant
    ]


def _organization_selection_token(
    rows: list[sqlite3.Row], scope: str
) -> str:
    return hashlib.sha256(
        _json(_organization_selection_state(rows, scope)).encode("utf-8")
    ).hexdigest()


def build_organization_plan(
    case_id: str, scope: str = "approved"
) -> dict[str, Any]:
    scope = _validated_organization_scope(scope)
    _recover_orphaned_jobs()
    with get_db() as conn:
        case = _require_case(conn, case_id)
        folder_error = _target_folder_error(case["target_component"])
        all_rows = _unorganized_case_rows(conn, case_id)
        rows = _selected_organization_rows(all_rows, scope)
        if scope == "likely_usable":
            id_counts = Counter(
                row["video_id"]
                for row in all_rows
                if row["decision"] != "hold"
            )
        else:
            id_counts = Counter(row["video_id"] for row in rows)
        selection_token = _organization_selection_token(all_rows, scope)
        plan_items: list[dict[str, Any]] = []
        token_items: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        for row in rows:
            destination = TARGET_DIR / case["target_component"] / _item_link_name(row)
            error: str | None = folder_error
            if error is None and id_counts[row["video_id"]] > 1:
                if scope == "likely_usable":
                    error = (
                        "Multiple non-held source files have this exact video ID; "
                        "hold all but the one selected for publication"
                    )
                else:
                    error = (
                        "Multiple approved source files have this exact video ID; "
                        "approve only one"
                    )
            allowed_health = (
                {"clear", "minimal"}
                if scope == "likely_usable"
                else {"clear", "minimal", "serious"}
            )
            if error is None and (
                row["inspection_status"] != "completed"
                or row["health_tier"] not in allowed_health
                or not isinstance(row["sha256"], str)
                or _SHA256_RE.fullmatch(row["sha256"]) is None
            ):
                error = "Item does not have a completed checksum-bound inspection"
            if error is None:
                error = _fingerprint_error(row, case["source_channel_id"])
            destination_state = _destination_state(destination)
            try:
                expected_link_target = HOST_SOURCE_BASE / Path(
                    row["source_path"]
                ).relative_to(SOURCE_DIR)
            except ValueError:
                expected_link_target = None
            crash_left_expected_link = bool(
                expected_link_target is not None
                and destination_state
                and destination_state.get("mode") == stat.S_IFLNK
                and destination_state.get("target") == str(expected_link_target)
            )
            if (
                error is None
                and destination_state is not None
                and not crash_left_expected_link
            ):
                error = "Destination already exists; it will never be overwritten"
            owner = conn.execute(
                f"SELECT video_id, symlink, status FROM videos WHERE video_id = ? AND {_OWNER_ROWS}",
                (row["video_id"],),
            ).fetchone()
            if error is None and owner is not None:
                error = "An existing database record already owns this video ID"
            item = {
                "item_id": row["item_id"],
                "video_id": row["video_id"],
                "source_path": row["source_path"],
                "suffix": row["suffix"],
                "destination_path": str(destination),
                "link_target": (
                    str(expected_link_target)
                    if expected_link_target is not None
                    else None
                ),
                "sha256": row["sha256"],
                "inspection_status": row["inspection_status"],
                "health_tier": row["health_tier"],
                "decision": row["decision"],
                "expected_duration_seconds": row["expected_duration_seconds"],
                "scope": scope,
                "crash_left_expected_link": crash_left_expected_link,
                "ready": error is None,
                "conflict": error,
            }
            plan_items.append(item)
            if error:
                conflicts.append(item)
            token_items.append({
                **item,
                "fingerprint": [
                    row[name]
                    for name in (
                        "size_bytes",
                        "device",
                        "inode",
                        "mtime_ns",
                        "ctime_ns",
                    )
                ],
                "destination_state": destination_state,
                "database_owner": dict(owner) if owner else None,
            })
        ready_count = sum(1 for item in plan_items if item["ready"])
        held_count = sum(1 for row in all_rows if row["decision"] == "hold")
        excluded_needs_review_count = sum(
            1
            for row in all_rows
            if row["decision"] != "hold"
            and row["health_tier"] not in {"clear", "minimal"}
        )
        remaining_count = max(0, len(all_rows) - ready_count)
        summary = {
            "selected_count": len(plan_items),
            "ready_count": ready_count,
            "conflict_count": len(conflicts),
            "excluded_needs_review_count": excluded_needs_review_count,
            "held_count": held_count,
            "remaining_count": remaining_count,
        }
        token_payload = {
            "schema": 2,
            "case_id": case_id,
            "scope": scope,
            "source_channel_id": case["source_channel_id"],
            "target_component": case["target_component"],
            "selected_item_ids": [item["item_id"] for item in plan_items],
            "selection_state": _organization_selection_state(all_rows, scope),
            "items": token_items,
            "summary": summary,
        }
        token = hashlib.sha256(_json(token_payload).encode("utf-8")).hexdigest()
        return {
            "token": token,
            "plan_token": token,
            "selection_token": selection_token,
            "scope": scope,
            "target_folder_path": str(TARGET_DIR / case["target_component"]),
            "items": plan_items,
            "conflicts": conflicts,
            **summary,
            "summary": summary,
            "approved_count": sum(
                1 for row in rows if row["decision"] == "approved"
            ),
            "source_immutable": True,
        }


def start_organization(
    case_id: str,
    plan_token: str,
    actor: str | None = None,
    background: bool = True,
    scope: str = "approved",
) -> dict[str, Any]:
    scope = _validated_organization_scope(scope)
    if not isinstance(plan_token, str) or _SHA256_RE.fullmatch(plan_token) is None:
        raise RecoveredChannelError("plan_token must be the current organization plan token")
    _recover_orphaned_jobs()
    # Keep the default call shape compatible with test/application wrappers
    # written before scoped organization existed.
    plan = (
        build_organization_plan(case_id)
        if scope == "approved"
        else build_organization_plan(case_id, scope=scope)
    )
    if not secrets.compare_digest(plan_token, plan["token"]):
        raise RecoveredChannelError("Organization plan changed; review it again", 409)
    ready_items = [item for item in plan["items"] if item["ready"]]
    ready_ids = [item["item_id"] for item in ready_items]
    if not ready_ids:
        label = "approved" if scope == "approved" else "likely usable"
        raise RecoveredChannelError(
            f"The plan has no conflict-free {label} items", 409
        )
    with get_db() as conn:
        # Serialize the final plan/rename check with every case editor and job
        # starter. The public plan is intentionally built before this short
        # transaction because it may stat slow network mounts.
        conn.execute("BEGIN IMMEDIATE")
        case = _require_case(conn, case_id)
        if str(TARGET_DIR / case["target_component"]) != plan["target_folder_path"]:
            raise RecoveredChannelError(
                "Organization plan changed; review it again", 409
            )
        if _active_job(conn, case_id) or _active_reference_repair(conn, case_id):
            raise RecoveredChannelError("This case already has an active job", 409)
        all_current_rows = _unorganized_case_rows(conn, case_id)
        if not secrets.compare_digest(
            plan["selection_token"],
            _organization_selection_token(all_current_rows, scope),
        ):
            raise RecoveredChannelError(
                "Organization plan changed; review it again", 409
            )
        current_rows = _selected_organization_rows(all_current_rows, scope)
        current_by_id = {row["item_id"]: row for row in current_rows}
        planned_ids = {item["item_id"] for item in plan["items"]}
        if planned_ids != set(current_by_id):
            raise RecoveredChannelError(
                "Organization plan changed; review it again", 409
            )
        for planned in plan["items"]:
            current = current_by_id[planned["item_id"]]
            destination = TARGET_DIR / case["target_component"] / _item_link_name(current)
            if (
                planned["video_id"] != current["video_id"]
                or planned["source_path"] != current["source_path"]
                or planned["destination_path"] != str(destination)
                or planned["sha256"] != current["sha256"]
                or planned["suffix"] != current["suffix"]
                or planned["inspection_status"] != current["inspection_status"]
                or planned["health_tier"] != current["health_tier"]
                or planned["decision"] != current["decision"]
                or planned["expected_duration_seconds"]
                != current["expected_duration_seconds"]
                or planned["scope"] != scope
            ):
                raise RecoveredChannelError(
                    "Organization plan changed; review it again", 409
                )
        ready_snapshots = []
        for planned in ready_items:
            current = current_by_id[planned["item_id"]]
            ready_snapshots.append({
                "item_id": current["item_id"],
                "video_id": current["video_id"],
                "source_path": current["source_path"],
                "suffix": current["suffix"],
                "sha256": current["sha256"],
                "inspection_status": current["inspection_status"],
                "health_tier": current["health_tier"],
                "decision": current["decision"],
                "expected_duration_seconds": current["expected_duration_seconds"],
                "fingerprint": [
                    current[name]
                    for name in (
                        "size_bytes",
                        "device",
                        "inode",
                        "mtime_ns",
                        "ctime_ns",
                    )
                ],
                "destination_path": planned["destination_path"],
                "scope": scope,
            })
        job_id = secrets.token_hex(12)
        try:
            conn.execute(
                """
                INSERT INTO recovered_channel_jobs
                    (job_id, case_id, kind, status, total, fail_count, payload_json)
                VALUES (?, ?, 'organize', 'queued', ?, ?, ?)
                """,
                (
                    job_id,
                    case_id,
                    len(ready_ids),
                    len(plan["conflicts"]),
                    _json({
                        "item_ids": ready_ids,
                        "items": ready_snapshots,
                        "scope": scope,
                        "plan_token": plan_token,
                        "initial_conflicts": [
                            item["conflict"] for item in plan["conflicts"]
                        ],
                    }),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise RecoveredChannelError(
                "This case already has an active job", 409
            ) from exc
        cursor = conn.execute(
            "UPDATE recovered_channel_cases SET status = 'organizing', "
            "updated_at = CURRENT_TIMESTAMP WHERE case_id = ?",
            (case_id,),
        )
        _event(
            conn,
            case_id,
            "organization_started",
            actor=actor,
            details={
                "job_id": job_id,
                "item_ids": ready_ids,
                "scope": scope,
                "plan_token": plan_token,
            },
        )
        conn.commit()
        job = _job_row(
            conn.execute(
                "SELECT * FROM recovered_channel_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        )
    if background:
        _launch(job_id, run_organization_job)
    else:
        try:
            run_organization_job(job_id)
        except Exception as exc:
            _persist_worker_failure(job_id, exc)
        job = get_job(case_id, job_id)
    return job


def _hash_fd(fd: int, size: int) -> str:
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        chunk = os.pread(fd, min(1024 * 1024, size - offset), offset)
        if not chunk:
            break
        digest.update(chunk)
        offset += len(chunk)
    if offset != size:
        raise RecoveredChannelError("Source became unreadable during checksum verification", 409)
    return digest.hexdigest()


def _organization_item_snapshot_matches(
    row: sqlite3.Row,
    case: sqlite3.Row,
    snapshot: dict[str, Any],
    scope: str,
) -> bool:
    destination = TARGET_DIR / case["target_component"] / _item_link_name(row)
    return (
        snapshot.get("scope") == scope
        and snapshot.get("item_id") == row["item_id"]
        and snapshot.get("video_id") == row["video_id"]
        and snapshot.get("source_path") == row["source_path"]
        and snapshot.get("suffix") == row["suffix"]
        and snapshot.get("sha256") == row["sha256"]
        and snapshot.get("inspection_status") == row["inspection_status"]
        and snapshot.get("health_tier") == row["health_tier"]
        and snapshot.get("decision") == row["decision"]
        and snapshot.get("expected_duration_seconds")
        == row["expected_duration_seconds"]
        and snapshot.get("fingerprint")
        == [
            row[name]
            for name in (
                "size_bytes",
                "device",
                "inode",
                "mtime_ns",
                "ctime_ns",
            )
        ]
        and snapshot.get("destination_path") == str(destination)
    )


def _validate_organization_item(
    conn: sqlite3.Connection,
    case: sqlite3.Row,
    item: sqlite3.Row,
    scope: str,
) -> None:
    if item["organized_path"]:
        raise RecoveredChannelError("Item is already organized", 409)
    if item["inspection_status"] != "completed":
        raise RecoveredChannelError(
            "Item no longer has a completed inspection", 409
        )
    if scope == "likely_usable":
        if item["decision"] == "hold":
            raise RecoveredChannelError(
                "Held items are excluded from likely-usable organization", 409
            )
        if item["health_tier"] not in {"clear", "minimal"}:
            raise RecoveredChannelError(
                "Item is no longer classified as likely usable", 409
            )
        duplicate_count = conn.execute(
            """
            SELECT COUNT(*) AS count FROM recovered_channel_items
            WHERE case_id = ? AND video_id = ? AND organized_path IS NULL
              AND decision != 'hold'
            """,
            (case["case_id"], item["video_id"]),
        ).fetchone()["count"]
        if duplicate_count != 1:
            raise RecoveredChannelError(
                "Exact video ID has multiple non-held candidates", 409
            )
    else:
        if item["decision"] != "approved":
            raise RecoveredChannelError(
                "Item is no longer approved for organization", 409
            )
        if item["health_tier"] not in {"clear", "minimal", "serious"}:
            raise RecoveredChannelError(
                "Approved item no longer has an eligible health result", 409
            )
        duplicate_count = conn.execute(
            """
            SELECT COUNT(*) AS count FROM recovered_channel_items
            WHERE case_id = ? AND video_id = ? AND decision = 'approved'
              AND organized_path IS NULL
            """,
            (case["case_id"], item["video_id"]),
        ).fetchone()["count"]
        if duplicate_count != 1:
            raise RecoveredChannelError(
                "Exact video ID has multiple approved candidates", 409
            )
    if (
        not isinstance(item["sha256"], str)
        or _SHA256_RE.fullmatch(item["sha256"]) is None
    ):
        raise RecoveredChannelError(
            "Item lacks a completed inspection checksum", 409
        )
    fingerprint_error = _fingerprint_error(item, case["source_channel_id"])
    if fingerprint_error:
        raise RecoveredChannelError(fingerprint_error, 409)


def _organize_one(
    case_id: str,
    item_id: str,
    *,
    scope: str = "approved",
    planned_item: dict[str, Any] | None = None,
) -> str:
    scope = _validated_organization_scope(scope)
    with get_db() as conn:
        case = _require_case(conn, case_id)
        item = _require_item(conn, case_id, item_id)
        if item["organized_path"]:
            return item["organized_path"]
        _validate_organization_item(conn, case, item, scope)
        if planned_item is not None and not _organization_item_snapshot_matches(
            item, case, planned_item, scope
        ):
            raise RecoveredChannelError(
                "Token-bound organization item changed before execution", 409
            )
        source = Path(item["source_path"])
        destination = TARGET_DIR / case["target_component"] / _item_link_name(item)
        expected_checksum = item["sha256"]

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        raise RecoveredChannelError(f"Could not open inspected source: {exc}", 409) from None
    reservation = None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise RecoveredChannelError("Inspected source is no longer a regular file", 409)
        if not path_within(Path(f"/proc/self/fd/{fd}").resolve(strict=True), (SOURCE_DIR,)):
            raise RecoveredChannelError("Opened source escaped SOURCE_DIR", 409)
        reservation = reserve_media(
            {(opened.st_dev, opened.st_ino)},
            paths=(source,),
            owner=f"recovered channel organization {case_id}",
        )
        if _hash_fd(fd, opened.st_size) != expected_checksum:
            raise RecoveredChannelError(
                "Source SHA-256 changed after inspection; inspect it again", 409
            )
        current = os.lstat(source)
        if (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) != (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        ):
            raise RecoveredChannelError("Source changed during organization", 409)

        link_target = HOST_SOURCE_BASE / source.relative_to(SOURCE_DIR)
        created_identity: tuple[int, int] | None = None
        root_fd: int | None = None
        component_fd: int | None = None
        adopted_crash_left = False
        with media_mutation_guard(
            paths=(destination,), action="publish this recovered channel link"
        ):
            try:
                root_fd, component_fd = _open_managed_component(
                    TARGET_DIR, case["target_component"], create=True
                )
                link_name = destination.name
                state = _link_state_at(component_fd, link_name)
                if state is None:
                    # dir_fd anchors publication to the verified component;
                    # symlink creation is atomic and inherently no-replace.
                    os.symlink(str(link_target), link_name, dir_fd=component_fd)
                    state = _link_state_at(component_fd, link_name)
                    if state is None:
                        raise RecoveredChannelError(
                            "Recovered link disappeared during publication", 409
                        )
                    created_identity = (state["device"], state["inode"])
                elif (
                    state["mode"] == stat.S_IFLNK
                    and state["target"] == str(link_target)
                ):
                    # A process may have died after the atomic symlink but
                    # before the SQLite transaction. The exact checksum-bound
                    # source/target pair is safe to adopt without replacement.
                    adopted_crash_left = True
                else:
                    raise RecoveredChannelError(
                        "Destination already exists and will not be overwritten", 409
                    )

                def assert_source_path_still_opened() -> None:
                    try:
                        after = os.lstat(source)
                    except OSError as exc:
                        raise RecoveredChannelError(
                            "Source disappeared before recovered link publication", 409
                        ) from exc
                    if (
                        not stat.S_ISREG(after.st_mode)
                        or (
                            after.st_dev,
                            after.st_ino,
                            after.st_size,
                            after.st_mtime_ns,
                            after.st_ctime_ns,
                        )
                        != (
                            opened.st_dev,
                            opened.st_ino,
                            opened.st_size,
                            opened.st_mtime_ns,
                            opened.st_ctime_ns,
                        )
                    ):
                        raise RecoveredChannelError(
                            "Source path changed before recovered link publication", 409
                        )

                assert_source_path_still_opened()
                _assert_pinned_managed_root(
                    TARGET_DIR, root_fd, component_fd, case["target_component"]
                )
                with get_db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    current_case = _require_case(conn, case_id)
                    current_item = _require_item(conn, case_id, item_id)
                    _validate_organization_item(
                        conn, current_case, current_item, scope
                    )
                    if (
                        planned_item is not None
                        and not _organization_item_snapshot_matches(
                            current_item,
                            current_case,
                            planned_item,
                            scope,
                        )
                    ):
                        raise RecoveredChannelError(
                            "Token-bound organization item changed before commit",
                            409,
                        )
                    current_destination = (
                        TARGET_DIR
                        / current_case["target_component"]
                        / _item_link_name(current_item)
                    )
                    if current_destination != destination:
                        raise RecoveredChannelError(
                            "Recovered channel destination changed before commit",
                            409,
                        )
                    owner = conn.execute(
                        f"SELECT symlink FROM videos WHERE video_id = ? AND {_OWNER_ROWS}",
                        (current_item["video_id"],),
                    ).fetchone()
                    if owner is not None:
                        raise RecoveredChannelError(
                            "An existing database record owns this video ID", 409
                        )
                    _drop_broken_link_note(conn, current_item["video_id"])
                    conn.execute(
                        """
                        INSERT INTO videos
                            (video_id, title, channel, channel_id, published, symlink,
                             status, is_live, adopted_real)
                        VALUES (?, ?, ?, ?, ?, ?, 'recovered', 0, 0)
                        """,
                        (
                            current_item["video_id"],
                            current_item["manual_title"]
                            or current_item["video_id"],
                            current_case["target_component"],
                            current_case["source_channel_id"],
                            current_item["manual_published"],
                            str(destination),
                        ),
                    )
                    cursor = conn.execute(
                        """
                        UPDATE recovered_channel_items
                        SET decision = 'approved', organized_path = ?,
                            organized_at = ?, error = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE case_id = ? AND item_id = ?
                          AND organized_path IS NULL AND decision = ?
                          AND inspection_status = ? AND health_tier = ?
                          AND sha256 = ? AND size_bytes = ? AND device = ?
                          AND inode = ? AND mtime_ns = ? AND ctime_ns = ?
                        """,
                        (
                            str(destination),
                            _now(),
                            case_id,
                            item_id,
                            current_item["decision"],
                            current_item["inspection_status"],
                            current_item["health_tier"],
                            current_item["sha256"],
                            current_item["size_bytes"],
                            current_item["device"],
                            current_item["inode"],
                            current_item["mtime_ns"],
                            current_item["ctime_ns"],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise RecoveredChannelError(
                            "Item state changed before publication completed", 409
                        )
                    _event(
                        conn,
                        case_id,
                        "item_organized",
                        item_id=item_id,
                        details={
                            "source_path": str(source),
                            "destination_path": str(destination),
                            "link_target": str(link_target),
                            "sha256": expected_checksum,
                            "scope": scope,
                            "decision_before": current_item["decision"],
                            "adopted_crash_left_link": adopted_crash_left,
                        },
                    )
                    # Recheck immediately before the durable commit. If an
                    # external writer swapped the path after os.symlink, the
                    # exact link created above is rolled back below.
                    assert_source_path_still_opened()
                    _assert_pinned_managed_root(
                        TARGET_DIR,
                        root_fd,
                        component_fd,
                        case["target_component"],
                    )
                    committed_state = _link_state_at(component_fd, link_name)
                    if (
                        committed_state is None
                        or committed_state["mode"] != stat.S_IFLNK
                        or committed_state["target"] != str(link_target)
                        or (
                            created_identity is not None
                            and (
                                committed_state["device"],
                                committed_state["inode"],
                            )
                            != created_identity
                        )
                    ):
                        raise RecoveredChannelError(
                            "Recovered link changed before database commit", 409
                        )
                    conn.commit()
            except Exception:
                if created_identity is not None and component_fd is not None:
                    _remove_created_symlink_at(
                        component_fd,
                        destination.name,
                        str(link_target),
                        created_identity,
                    )
                raise
            finally:
                if component_fd is not None:
                    os.close(component_fd)
                if root_fd is not None:
                    os.close(root_fd)
        log(
            f"🔗 [RECOVERED CHANNEL] Published immutable-source link "
            f"{destination} -> {link_target}"
        )
        return str(destination)
    except MediaReservationConflict as exc:
        raise RecoveredChannelError(str(exc), 409) from exc
    except RecoveredChannelError:
        raise
    except OSError as exc:
        raise RecoveredChannelError(
            f"Could not safely publish the recovered link: {exc}", 409
        ) from exc
    finally:
        release_media(reservation)
        os.close(fd)


def repair_recovered_link(
    case_id: str, item_id: str, actor: str | None = None
) -> dict[str, Any]:
    """Recreate one missing durable link without accepting any client path.

    The operation deliberately refuses every existing directory entry,
    including a broken or foreign symlink. Only the exact organized path and
    exact immutable source already recorded by this case are eligible.
    """
    with get_db() as conn:
        case = _require_case(conn, case_id)
        item = _require_item(conn, case_id, item_id)
        if not isinstance(item["organized_path"], str):
            raise RecoveredChannelError("This item has not been organized", 409)
        owner = conn.execute(
            "SELECT symlink, status FROM videos WHERE video_id = ?",
            (item["video_id"],),
        ).fetchone()
        if (
            owner is None
            or owner["status"] != "recovered"
            or owner["symlink"] != item["organized_path"]
        ):
            raise RecoveredChannelError(
                "Recovered database ownership no longer matches this item", 409
            )
        fingerprint_error = _fingerprint_error(item, case["source_channel_id"])
        if fingerprint_error:
            raise RecoveredChannelError(fingerprint_error, 409)
        if (
            not isinstance(item["sha256"], str)
            or _SHA256_RE.fullmatch(item["sha256"]) is None
        ):
            raise RecoveredChannelError(
                "The durable item has no checksum-bound inspection", 409
            )
        source = Path(item["source_path"])
        destination = Path(item["organized_path"])
        filename = _item_link_name(item)
        managed_root = next(
            (
                root
                for root in (TARGET_DIR, HIDDEN_DIR)
                if destination == root / case["target_component"] / filename
            ),
            None,
        )
        if managed_root is None:
            raise RecoveredChannelError(
                "The durable organized path is outside its recovered channel folder",
                409,
            )
        expected_checksum = item["sha256"]
        link_target = HOST_SOURCE_BASE / source.relative_to(SOURCE_DIR)

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        source_fd = os.open(source, flags)
    except OSError as exc:
        raise RecoveredChannelError(f"Could not open inspected source: {exc}", 409) from exc
    reservation = None
    root_fd: int | None = None
    component_fd: int | None = None
    created_identity: tuple[int, int] | None = None
    try:
        opened = os.fstat(source_fd)
        if not stat.S_ISREG(opened.st_mode):
            raise RecoveredChannelError("Inspected source is no longer a regular file", 409)
        try:
            opened_path = Path(f"/proc/self/fd/{source_fd}").resolve(strict=True)
        except OSError as exc:
            raise RecoveredChannelError("Could not verify inspected source", 409) from exc
        if not path_within(opened_path, (SOURCE_DIR,)):
            raise RecoveredChannelError("Opened source escaped SOURCE_DIR", 409)
        reservation = reserve_media(
            {(opened.st_dev, opened.st_ino)},
            paths=(source,),
            owner=f"recovered channel link repair {case_id}",
        )
        if _hash_fd(source_fd, opened.st_size) != expected_checksum:
            raise RecoveredChannelError(
                "Source SHA-256 changed after inspection; repair is blocked", 409
            )

        def assert_source_unchanged() -> None:
            try:
                current = os.lstat(source)
            except OSError as exc:
                raise RecoveredChannelError(
                    "Source disappeared before recovered link repair", 409
                ) from exc
            if (
                not stat.S_ISREG(current.st_mode)
                or (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                    current.st_ctime_ns,
                )
                != (
                    opened.st_dev,
                    opened.st_ino,
                    opened.st_size,
                    opened.st_mtime_ns,
                    opened.st_ctime_ns,
                )
            ):
                raise RecoveredChannelError(
                    "Source changed before recovered link repair", 409
                )

        assert_source_unchanged()
        with media_mutation_guard(
            paths=(destination,), action="repair this recovered channel link"
        ):
            root_fd, component_fd = _open_managed_component(
                managed_root,
                case["target_component"],
                create=True,
            )
            if _link_state_at(component_fd, filename) is not None:
                raise RecoveredChannelError(
                    "The organized path is no longer missing; no entry was replaced",
                    409,
                )
            os.symlink(str(link_target), filename, dir_fd=component_fd)
            created = _link_state_at(component_fd, filename)
            if created is None or created["mode"] != stat.S_IFLNK:
                raise RecoveredChannelError("Recovered link creation did not persist", 409)
            created_identity = (created["device"], created["inode"])
            try:
                assert_source_unchanged()
                _assert_pinned_managed_root(
                    managed_root,
                    root_fd,
                    component_fd,
                    case["target_component"],
                )
                with get_db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    current = conn.execute(
                        """
                        SELECT i.source_path, i.organized_path, i.sha256,
                               i.size_bytes, i.device, i.inode, i.mtime_ns, i.ctime_ns,
                               v.symlink, v.status
                        FROM recovered_channel_items AS i
                        JOIN videos AS v ON v.video_id = i.video_id
                        WHERE i.case_id = ? AND i.item_id = ?
                        """,
                        (case_id, item_id),
                    ).fetchone()
                    if (
                        current is None
                        or current["source_path"] != str(source)
                        or current["organized_path"] != str(destination)
                        or current["symlink"] != str(destination)
                        or current["status"] != "recovered"
                        or current["sha256"] != expected_checksum
                        or tuple(
                            current[name]
                            for name in (
                                "size_bytes",
                                "device",
                                "inode",
                                "mtime_ns",
                                "ctime_ns",
                            )
                        )
                        != (
                            opened.st_size,
                            opened.st_dev,
                            opened.st_ino,
                            opened.st_mtime_ns,
                            opened.st_ctime_ns,
                        )
                    ):
                        raise RecoveredChannelError(
                            "Recovered item ownership changed before repair commit", 409
                        )
                    owner_update = conn.execute(
                        "UPDATE videos SET last_updated = CURRENT_TIMESTAMP "
                        "WHERE video_id = ? AND symlink = ? AND status = 'recovered'",
                        (item["video_id"], str(destination)),
                    )
                    if owner_update.rowcount != 1:
                        raise RecoveredChannelError(
                            "Recovered database owner changed before repair commit",
                            409,
                        )
                    _event(
                        conn,
                        case_id,
                        "recovered_link_repaired",
                        actor=actor,
                        item_id=item_id,
                        details={
                            "destination_path": str(destination),
                            "link_target": str(link_target),
                            "source_path": str(source),
                            "sha256": expected_checksum,
                        },
                    )
                    assert_source_unchanged()
                    _assert_pinned_managed_root(
                        managed_root,
                        root_fd,
                        component_fd,
                        case["target_component"],
                    )
                    final_state = _link_state_at(component_fd, filename)
                    if (
                        final_state is None
                        or final_state["mode"] != stat.S_IFLNK
                        or final_state["target"] != str(link_target)
                        or (final_state["device"], final_state["inode"])
                        != created_identity
                    ):
                        raise RecoveredChannelError(
                            "Recovered link changed before repair commit", 409
                        )
                    conn.commit()
            except Exception:
                if created_identity is not None:
                    _remove_created_symlink_at(
                        component_fd,
                        filename,
                        str(link_target),
                        created_identity,
                    )
                raise
        log(
            f"🔗 [RECOVERED CHANNEL] Repaired missing link "
            f"{destination} -> {link_target}"
        )
    except MediaReservationConflict as exc:
        raise RecoveredChannelError(str(exc), 409) from exc
    except RecoveredChannelError:
        raise
    except OSError as exc:
        raise RecoveredChannelError(
            f"Could not safely repair the recovered link: {exc}", 409
        ) from exc
    finally:
        if component_fd is not None:
            os.close(component_fd)
        if root_fd is not None:
            os.close(root_fd)
        release_media(reservation)
        os.close(source_fd)

    with get_db() as conn:
        refreshed = conn.execute(
            """
            SELECT i.*, c.source_channel_id, c.target_component,
                   v.status AS recovered_owner_status,
                   v.symlink AS recovered_owner_symlink
            FROM recovered_channel_items AS i
            JOIN recovered_channel_cases AS c USING (case_id)
            LEFT JOIN videos AS v ON v.video_id = i.video_id
            WHERE i.case_id = ? AND i.item_id = ?
            """,
            (case_id, item_id),
        ).fetchone()
    return {
        "item": _item_row(refreshed),
        "message": "Missing recovered link recreated from its checksum-bound source",
        "link_repaired": True,
    }


def run_organization_job(job_id: str) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE job_id = ? AND kind = 'organize'",
            (job_id,),
        ).fetchone()
        if row is None:
            raise RecoveredChannelError("Organization job not found", 404)
        if row["status"] == "cancelling":
            _terminalize_prestart_cancel(conn, row)
            return
        if row["status"] not in {"queued", "interrupted"}:
            return
        payload = _decode_json(row["payload_json"], {})
        item_ids = payload.get("item_ids") if isinstance(payload, dict) else []
        if not isinstance(item_ids, list):
            item_ids = []
        scope = _validated_organization_scope(
            payload.get("scope", "approved")
            if isinstance(payload, dict)
            else "approved"
        )
        raw_planned_items = (
            payload.get("items", []) if isinstance(payload, dict) else []
        )
        planned_by_id = {
            item["item_id"]: item
            for item in raw_planned_items
            if isinstance(item, dict) and isinstance(item.get("item_id"), str)
        }
        if scope == "likely_usable" and set(planned_by_id) != set(item_ids):
            raise RecoveredChannelError(
                "Likely-usable job lost its token-bound item snapshot", 409
            )
        case_id = row["case_id"]
        cursor = conn.execute(
            "UPDATE recovered_channel_jobs SET status = 'running', started_at = ?, "
            "completed_at = NULL, error = NULL WHERE job_id = ? "
            "AND status IN ('queued', 'interrupted')",
            (_now(), job_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        conn.commit()
    success_count = int(row["success_count"] or 0)
    fail_count = int(row["fail_count"] or 0)
    initial_conflicts = payload.get("initial_conflicts") if isinstance(payload, dict) else []
    errors: list[str] = [
        str(error) for error in initial_conflicts or [] if error
    ]
    cancelled = False
    for position, item_id in enumerate(item_ids, start=1):
        if _job_cancel_requested(job_id):
            cancelled = True
            break
        try:
            _organize_one(
                case_id,
                item_id,
                scope=scope,
                planned_item=planned_by_id.get(item_id),
            )
            success_count += 1
        except Exception as exc:  # continue a guarded batch after per-item failure
            fail_count += 1
            message = str(exc)[:1000] or exc.__class__.__name__
            errors.append(message)
            with get_db() as conn:
                conn.execute(
                    "UPDATE recovered_channel_items SET error = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                    (message, item_id),
                )
                _event(
                    conn,
                    case_id,
                    "item_organization_failed",
                    item_id=item_id,
                    details={"error": message, "scope": scope},
                )
                conn.commit()
        with get_db() as conn:
            conn.execute(
                """
                UPDATE recovered_channel_jobs
                SET current = ?, success_count = ?, fail_count = ? WHERE job_id = ?
                """,
                (position, success_count, fail_count, job_id),
            )
            conn.commit()
    if cancelled:
        final_status = "cancelled"
    elif success_count and fail_count:
        final_status = "partial"
    elif fail_count:
        final_status = "failed"
    else:
        final_status = "completed"
    with get_db() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) AS count FROM recovered_channel_items "
            "WHERE case_id = ? AND organized_path IS NULL",
            (case_id,),
        ).fetchone()["count"]
        cursor = conn.execute(
            """
            UPDATE recovered_channel_jobs
            SET status = ?, success_count = ?, fail_count = ?, completed_at = ?,
                error = ? WHERE job_id = ? AND status IN ('running', 'cancelling')
            """,
            (
                final_status,
                success_count,
                fail_count,
                _now(),
                "; ".join(errors[:3]) if errors else None,
                job_id,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        conn.execute(
            "UPDATE recovered_channel_cases SET status = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE case_id = ?",
            ("completed" if remaining == 0 else "review", case_id),
        )
        _event(
            conn,
            case_id,
            "organization_finished",
            details={
                "job_id": job_id,
                "status": final_status,
                "success_count": success_count,
                "fail_count": fail_count,
                "scope": scope,
            },
        )
        conn.commit()


def organized_recovered_video_ids() -> set[str]:
    """Return only exact IDs backed by an owned, current recovered symlink."""
    recovered: set[str] = set()
    rows = _ownership_rows(
        """
        SELECT i.*, c.source_channel_id, c.target_component,
               v.symlink AS recovered_owner_symlink,
               v.status AS recovered_owner_status
        FROM recovered_channel_items AS i
        JOIN recovered_channel_cases AS c ON c.case_id = i.case_id
        JOIN videos AS v ON v.video_id = i.video_id
        WHERE i.organized_path IS NOT NULL AND v.status = 'recovered'
        """
    )
    for row in rows:
        link_state = _item_link_state(
            row,
            source_channel_id=row["source_channel_id"],
            target_component=row["target_component"],
        )
        if link_state["link_status"] != "healthy":
            continue
        recovered.add(row["video_id"])
    return recovered


def is_recovered_media_path(filepath: str | Path) -> bool:
    """Return whether a requested path belongs to immutable recovered media."""
    requested = Path(filepath)
    try:
        requested_entry = requested.parent.resolve(strict=False) / requested.name
    except (OSError, RuntimeError, ValueError):
        requested_entry = Path(os.path.abspath(requested))
    requested_source: Path | None = None
    requested_identity: tuple[int, int] | None = None
    try:
        resolved = resolve_media_source(requested)
        if resolved is not None:
            requested_source = resolved.resolve(strict=False)
            resolved_stat = os.stat(requested_source)
            if stat.S_ISREG(resolved_stat.st_mode):
                requested_identity = (resolved_stat.st_dev, resolved_stat.st_ino)
    except (OSError, RuntimeError, ValueError):
        pass
    rows = _ownership_rows(
        """
        SELECT source_path, organized_path, device, inode
        FROM recovered_channel_items
        """
    )
    for row in rows:
        source = Path(row["source_path"])
        try:
            source_entry = source.parent.resolve(strict=False) / source.name
        except (OSError, RuntimeError, ValueError):
            source_entry = Path(os.path.abspath(source))
        if requested_entry == source_entry:
            return True
        if requested_identity == (row["device"], row["inode"]):
            return True
        if requested_source is not None:
            try:
                if requested_source == source.resolve(strict=False):
                    return True
            except (OSError, RuntimeError, ValueError):
                pass
        if isinstance(row["organized_path"], str):
            organized = Path(row["organized_path"])
            try:
                organized_entry = organized.parent.resolve(strict=False) / organized.name
            except (OSError, RuntimeError, ValueError):
                organized_entry = Path(os.path.abspath(organized))
            if requested_entry == organized_entry:
                return True
    return False


def update_recovered_paths_after_move(old_root: Path, new_root: Path) -> int:
    """Synchronize recovered DB paths after a guarded Target/Hidden migration."""
    updates: list[tuple[str, str]] = []
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT item_id, video_id, source_path, organized_path "
            "FROM recovered_channel_items "
            "WHERE organized_path IS NOT NULL"
        ).fetchall()
        for row in rows:
            old_path = Path(row["organized_path"])
            try:
                relative = old_path.relative_to(old_root)
            except ValueError:
                continue
            new_path = new_root / relative
            # In a merge, a conflicting destination leaves the owned old link
            # in place. Never repoint history merely because some foreign entry
            # happens to exist at the would-be destination.
            if os.path.lexists(old_path):
                log(
                    f"⚠️ Recovered link was not moved because its destination conflicts: {old_path}"
                )
                continue
            try:
                source = Path(row["source_path"])
                expected_target = HOST_SOURCE_BASE / source.relative_to(SOURCE_DIR)
                translated_target = resolve_media_source(new_path)
                if (
                    not new_path.is_symlink()
                    or (
                        os.readlink(new_path) != str(expected_target)
                        and (
                            translated_target is None
                            or Path(translated_target) != source
                        )
                    )
                ):
                    log(
                        f"⛔ Refusing recovered path update for non-owned destination: {new_path}"
                    )
                    continue
            except (OSError, ValueError):
                continue
            updates.append((row["item_id"], str(new_path)))
        for item_id, new_path in updates:
            old = conn.execute(
                "SELECT organized_path, video_id FROM recovered_channel_items WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            if old is None or not isinstance(old["organized_path"], str):
                raise RecoveredChannelMutationError(
                    "Recovered link ownership changed during channel migration"
                )
            owner_update = conn.execute(
                "UPDATE videos SET symlink = ?, last_updated = CURRENT_TIMESTAMP "
                "WHERE video_id = ? AND symlink = ? AND status = 'recovered'",
                (new_path, old["video_id"], old["organized_path"]),
            )
            if owner_update.rowcount != 1:
                raise RecoveredChannelMutationError(
                    f"Recovered database owner no longer matches {old['organized_path']}"
                )
            item_update = conn.execute(
                "UPDATE recovered_channel_items SET organized_path = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE item_id = ? AND organized_path = ?",
                (new_path, item_id, old["organized_path"]),
            )
            if item_update.rowcount != 1:
                raise RecoveredChannelMutationError(
                    "Recovered item history changed during channel migration"
                )
        conn.commit()
    return len(updates)


def reset_runtime_for_tests() -> None:
    """Clear process-local worker bookkeeping after tests have stopped workers."""
    global _orphan_jobs_recovered
    with _runtime_lock:
        for parent_job_id, child_job_id in list(_active_salvage_jobs.items()):
            salvage.cancel_job(child_job_id)
            _active_salvage_jobs.pop(parent_job_id, None)
        _threads.clear()
        _thread_kinds.clear()
        _orphan_jobs_recovered = False
