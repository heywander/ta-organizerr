"""Find source downloads that no longer play, alert, and re-download them.

Three parts, in increasing order of risk:

* **Detection** never writes to the source folder. A quick sweep reads each
  file's structure; a slow background pass fully decodes a few files at a
  time. A storage outage raises one alert instead of marking the library bad.
* **Alerts** are rows in ``source_health_events``. The same rows drive the
  in-app list and an optional outbound webhook, so each event is delivered
  once even across restarts.
* **Re-download** asks TubeArchivist to download a video it already has.
  TubeArchivist writes the new file over the old one, so a verified copy of
  the damaged file is taken first and kept until the replacement has passed a
  full decode. This module never deletes anything from TubeArchivist and
  never writes into the source folder itself.

One coordinator thread advances everything. Every re-download transition is
committed before its side effect, so a restart can always tell what happened.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import requests

from . import availability, reconciliation, recovered_channels, reference_repair
from . import salvage, ta_api, transcode
from .config import (
    DATA_DIR,
    SALVAGE_DIR,
    SOURCE_DIR,
    SOURCE_HEALTH_AUTO_DAILY_LIMIT,
    SOURCE_HEALTH_AUTO_REDOWNLOAD,
    SOURCE_HEALTH_CONFIRM_MINUTES,
    SOURCE_HEALTH_DEEP_PER_HOUR,
    SOURCE_HEALTH_DEEP_RECHECK_DAYS,
    SOURCE_HEALTH_DEEP_WINDOW,
    SOURCE_HEALTH_ENABLED,
    SOURCE_HEALTH_OUTAGE_PERCENT,
    SOURCE_HEALTH_PROBE_TIMEOUT_SECONDS,
    SOURCE_HEALTH_PROBE_WORKERS,
    SOURCE_HEALTH_QUICK_INTERVAL_HOURS,
    SOURCE_HEALTH_QUICK_RECHECK_DAYS,
    SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS,
    SOURCE_HEALTH_SETTLE_MINUTES,
    SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS,
    SOURCE_HEALTH_WEBHOOK_FORMAT,
    SOURCE_HEALTH_WEBHOOK_URL,
)
from .db import get_db
from .logging_util import log
from .media_reservations import (
    MediaReservation,
    MediaReservationConflict,
    release_media,
    reserve_media,
)
from .utils import is_valid_youtube_id, path_within


ACTIVE_STATUSES = (
    "queued", "probing", "backing_up", "requesting", "downloading", "verifying",
)
IN_PROGRESS_STATUSES = ACTIVE_STATUSES[1:]
TERMINAL_STATUSES = (
    "completed", "failed", "unavailable", "blocked", "cancelled", "needs_review",
)
_MANUAL_STATES = ("bad", "suspect", "warning")
_BACKUP_PARENT = "source-redownloads"
_MP4_SUFFIXES = {".mp4", ".m4v", ".mov"}
_TICK_SECONDS = 15.0
_STARTUP_DELAY_SECONDS = 30.0
_STABLE_SECONDS = 60
_FAST_POLL_SECONDS = 15
_SLOW_POLL_SECONDS = 60
_FAST_POLL_MINUTES = 10
_NEVER_QUEUED_MINUTES = 15
_GONE_UNCHANGED_MINUTES = 10
_MAX_STEP_ATTEMPTS = 3
_SUSPECT_RECHECKS_PER_TICK = 5
_NOTIFY_KINDS = {
    "channel_gone",
    "channel_back",
    "channel_labelled",
    "channel_label_blocked",
    "bad",
    "storage_problem",
    "redownload_completed",
    "redownload_failed",
    "redownload_unavailable",
    "redownload_needs_review",
    "redownload_blocked",
}
_NOTIFY_MAX_ATTEMPTS = 3
_NOTIFY_RETRY_MINUTES = 5
_NOTIFY_TITLES_PER_MESSAGE = 10
_UNREADABLE_MARKERS = (
    "time limit",
    "ffprobe failed",
    "safety limit",
    "input/output error",
    "permission denied",
    "stale file handle",
    "transport endpoint",
    "no such file",
    "resource temporarily unavailable",
    "cannot allocate",
    "bytes changed",
)
_KEY_AUTO = "source_health.auto_redownload"
_KEY_LAST_SWEEP = "source_health.last_sweep_at"
_KEY_STORAGE = "source_health.storage_problem"


class SourceHealthError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_runtime_lock = threading.RLock()
_sweep_lock = threading.Lock()
_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None
_sweep_thread: threading.Thread | None = None
_lock_fd: int | None = None
_sweep_state: dict[str, Any] = {"running": False, "current": 0, "total": 0}
_deep_job: dict[str, Any] | None = None
_last_routine_deep: datetime | None = None
_reservations: dict[str, MediaReservation] = {}
_verify_jobs: dict[str, str] = {}
_poll: dict[str, dict[str, Any]] = {}
_next_notify_at: datetime | None = None


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _ts(moment: datetime) -> str:
    return _utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    for pattern in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, pattern).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _config_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_config WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


def _config_set(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM app_config WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO app_config (key, value) VALUES (?, ?)", (key, value)
        )


def _json(value: object, default: Any) -> Any:
    if not isinstance(value, str) or not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def _source_path(rel_path: str) -> Path:
    return SOURCE_DIR / rel_path


def _backup_root() -> Path:
    return SALVAGE_DIR / _BACKUP_PARENT


def _video_label(conn: sqlite3.Connection, video_id: str | None) -> dict[str, Any]:
    if not video_id:
        return {}
    row = conn.execute(
        "SELECT title, channel FROM videos WHERE video_id = ?", (video_id,)
    ).fetchone()
    return {
        "video_id": video_id,
        "title": (row["title"] if row is not None else None) or video_id,
        "channel": row["channel"] if row is not None else None,
    }


def _emit(
    conn: sqlite3.Connection,
    video_id: str | None,
    kind: str,
    details: dict[str, Any] | None = None,
    *,
    now: datetime,
) -> None:
    payload = {**_video_label(conn, video_id), **(details or {})}
    conn.execute(
        "INSERT INTO source_health_events (video_id, kind, details_json, created_at) "
        "VALUES (?, ?, ?, ?)",
        (video_id, kind, json.dumps(payload, ensure_ascii=True), _ts(now)),
    )


# --------------------------------------------------------------------------
# File condition
# --------------------------------------------------------------------------

def _derived_state(row: sqlite3.Row | dict[str, Any]) -> tuple[str, str | None]:
    """Work out a file's condition from its recorded check results."""
    findings = _json(row["findings_json"], [])
    first_finding = findings[0] if findings else None
    if row["deep_status"] == "serious":
        return "bad", first_finding or "The full decode found serious damage."
    if row["quick_status"] == "invalid":
        reason = row["quick_detail"] or "The file could not be opened as a video."
        return ("bad" if (row["quick_fail_count"] or 0) >= 2 else "suspect"), reason
    if row["deep_requested_at"] and row["deep_status"] is None and not row["deep_batch"]:
        return "suspect", row["quick_detail"] or "Waiting for a full decode."
    if row["deep_status"] == "minimal":
        return "warning", first_finding or "The full decode reported minor warnings."
    if row["quick_status"] == "ok" or row["deep_status"] == "clear":
        return "ok", None
    return "unchecked", row["quick_detail"] if row["quick_status"] == "unreadable" else None


def _refresh_state(conn: sqlite3.Connection, video_id: str, now: datetime) -> str | None:
    row = conn.execute(
        "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
    ).fetchone()
    if row is None:
        return None
    state, reason = _derived_state(row)
    if state == row["state"]:
        if reason != row["state_reason"]:
            conn.execute(
                "UPDATE source_health SET state_reason = ?, updated_at = ? WHERE video_id = ?",
                (reason, _ts(now), video_id),
            )
        return state
    conn.execute(
        "UPDATE source_health SET state = ?, state_reason = ?, state_changed_at = ?, "
        "updated_at = ? WHERE video_id = ?",
        (state, reason, _ts(now), _ts(now), video_id),
    )
    if state == "bad":
        _emit(conn, video_id, "bad", {"reason": reason}, now=now)
    elif row["state"] == "bad" and state == "ok":
        _emit(conn, video_id, "recovered", None, now=now)
    return state


def mp4_layout_problem(fd: int, size: int) -> str | None:
    """Walk the top-level boxes of an MP4 and report a broken layout.

    This reads a few bytes per box, so it stays cheap on huge files. It catches
    a file that was cut short after its index was written at the front, which
    a container probe alone reports as healthy.
    """
    offset = 0
    seen: set[bytes] = set()
    for _ in range(100_000):
        if offset + 8 > size:
            break
        header = os.pread(fd, 16, offset)
        if len(header) < 8:
            raise OSError(errno.EIO, "short read while walking the container")
        box_size, box_type = struct.unpack(">I4s", header[:8])
        header_length = 8
        if box_size == 1:
            if len(header) < 16:
                return "A container box header is cut short at the end of the file."
            box_size = struct.unpack(">Q", header[8:16])[0]
            header_length = 16
        elif box_size == 0:
            box_size = size - offset
        name = "".join(chr(b) if 32 <= b < 127 else "?" for b in box_type)
        if box_size < header_length:
            return f"A container box ('{name}') has an impossible size at byte {offset}."
        if offset + box_size > size:
            missing = offset + box_size - size
            return (
                f"The '{name}' box runs {missing} bytes past the end of the file, "
                "so the file is cut short."
            )
        seen.add(box_type)
        offset += box_size
    if b"moov" not in seen:
        return "The file has no index (moov box)."
    return None


def _classify_probe_error(error: str) -> str:
    """Sort a probe failure into invalid, unreadable, changed, or unsupported."""
    lowered = error.lower()
    if error.startswith(salvage._CANDIDATE_SNAPSHOT_ERROR_PREFIX):
        return "changed"
    if error.startswith("Media source is not a regular file"):
        return "changed"
    if error.startswith("Unsupported media container"):
        return "unsupported"
    if any(marker in lowered for marker in _UNREADABLE_MARKERS):
        return "unreadable"
    return "invalid"


_FFMPEG_PREFIX_RE = re.compile(r"\[[^\]\n]*@ 0x[0-9a-fA-F]+\]\s*")
_PROC_PATH_RE = re.compile(r"/proc/self/fd/\d+:\s*")


def _readable_error(error: str) -> str:
    """Turn a decoder message into something an administrator can act on."""
    if "moov atom not found" in error.lower():
        return (
            "The file has no index (moov atom not found), so players cannot open it. "
            "This usually means the download was cut short."
        )
    cleaned = _PROC_PATH_RE.sub("", _FFMPEG_PREFIX_RE.sub("", error))
    return " ".join(cleaned.split())[:1000]


def _quick_check(entry: dict[str, Any]) -> tuple[str, str | None, dict[str, Any] | None]:
    """Return ``(status, detail, probe)`` for one source file, reading only."""
    path = Path(entry["path"])
    identity = (entry["device"], entry["inode"])
    layout: str | None = None
    if path.suffix.lower() in _MP4_SUFFIXES:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return "changed", "The file is no longer there.", None
        except OSError as exc:
            return "unreadable", f"Could not open the file: {exc.strerror or exc}", None
        try:
            file_stat = os.fstat(fd)
            if (file_stat.st_dev, file_stat.st_ino) != identity:
                return "changed", "The file changed after it was listed.", None
            layout = mp4_layout_problem(fd, file_stat.st_size)
        except OSError as exc:
            return "unreadable", f"Could not read the file: {exc.strerror or exc}", None
        finally:
            os.close(fd)
    probe, error = salvage._quick_probe_path(
        path,
        expected_identity=identity,
        expected_video_id=entry["video_id"],
        timeout_seconds=float(SOURCE_HEALTH_PROBE_TIMEOUT_SECONDS),
    )
    if error:
        return _classify_probe_error(error), _readable_error(error), None
    if layout:
        return "layout", layout, probe
    return "ok", None, probe


def _probe_metrics(probe: dict[str, Any] | None) -> tuple[float | None, int | None]:
    if not isinstance(probe, dict):
        return None, None
    heights = [
        int(stream["height"])
        for stream in probe.get("streams") or []
        if isinstance(stream, dict)
        and stream.get("type") == "video"
        and not stream.get("attached_pic")
        and isinstance(stream.get("height"), int)
    ]
    duration = probe.get("duration_seconds")
    if duration is None:
        duration = probe.get("declared_duration_seconds")
    return (
        float(duration) if isinstance(duration, (int, float)) else None,
        max(heights) if heights else None,
    )


def _file_changed(row: sqlite3.Row | None, entry: dict[str, Any]) -> bool:
    # Size and modification time only: an array mover can change the inode of
    # an otherwise untouched file.
    return row is None or (row["size_bytes"], row["mtime_ns"]) != (
        entry["size_bytes"], entry["mtime_ns"],
    )


def _apply_invalid(
    conn: sqlite3.Connection,
    video_id: str,
    detail: str | None,
    now: datetime,
) -> None:
    """Record a "cannot be opened as a video" result.

    The first one makes the file a suspect. A second one at least the
    confirmation interval later, on the same bytes, makes it bad.
    """
    row = conn.execute(
        "SELECT quick_fail_count, quick_first_failed_at FROM source_health WHERE video_id = ?",
        (video_id,),
    ).fetchone()
    count = (row["quick_fail_count"] or 0) if row is not None else 0
    first = _parse(row["quick_first_failed_at"]) if row is not None else None
    confirmed = 0
    if count <= 0 or first is None:
        count, first = 1, now
    elif now - first >= timedelta(minutes=SOURCE_HEALTH_CONFIRM_MINUTES):
        count, confirmed = min(count + 1, 99), 1
    conn.execute(
        "UPDATE source_health SET quick_status = 'invalid', quick_detail = ?, "
        "quick_checked_at = ?, quick_fail_count = ?, quick_first_failed_at = ?, "
        "confirmed = MAX(confirmed, ?), deep_requested_at = NULL, deep_batch = NULL, "
        "updated_at = ? "
        "WHERE video_id = ?",
        (detail, _ts(now), count, _ts(first), confirmed, _ts(now), video_id),
    )


def _apply_quick(
    conn: sqlite3.Connection,
    row: sqlite3.Row | None,
    entry: dict[str, Any],
    status: str,
    detail: str | None,
    probe: dict[str, Any] | None,
    now: datetime,
) -> None:
    video_id = entry["video_id"]
    if status in {"changed", "unsupported"}:
        return
    stamp = _ts(now)
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO source_health "
            "(video_id, channel_dir, source_rel_path, state, last_seen_at, updated_at) "
            "VALUES (?, ?, ?, 'unchecked', ?, ?)",
            (video_id, entry["channel_dir"], entry["rel"], stamp, stamp),
        )
    elif _file_changed(row, entry):
        # New bytes: everything learned about the old ones is void.
        conn.execute(
            "UPDATE source_health SET quick_status = NULL, quick_detail = NULL, "
            "quick_checked_at = NULL, quick_fail_count = 0, quick_first_failed_at = NULL, "
            "deep_status = NULL, deep_checked_at = NULL, deep_requested_at = NULL, "
            "deep_batch = NULL, deep_not_before = NULL, confirmed = 0, sha256 = NULL, "
            "findings_json = NULL, declared_duration = NULL, video_height = NULL, "
            "dismissed_at = NULL "
            "WHERE video_id = ?",
            (video_id,),
        )
    conn.execute(
        "UPDATE source_health SET channel_dir = ?, source_rel_path = ?, device = ?, "
        "inode = ?, size_bytes = ?, mtime_ns = ?, last_seen_at = ?, updated_at = ? "
        "WHERE video_id = ?",
        (
            entry["channel_dir"], entry["rel"], entry["device"], entry["inode"],
            entry["size_bytes"], entry["mtime_ns"], stamp, stamp, video_id,
        ),
    )
    if status == "unreadable":
        conn.execute(
            "UPDATE source_health SET quick_status = COALESCE(quick_status, 'unreadable'), "
            "quick_detail = CASE WHEN quick_status IS NULL OR quick_status = 'unreadable' "
            "THEN ? ELSE quick_detail END WHERE video_id = ?",
            (detail, video_id),
        )
    elif status == "invalid":
        _apply_invalid(conn, video_id, detail, now)
    else:
        duration, height = _probe_metrics(probe)
        conn.execute(
            "UPDATE source_health SET quick_status = 'ok', quick_detail = ?, "
            "quick_checked_at = ?, quick_fail_count = 0, quick_first_failed_at = NULL, "
            "declared_duration = COALESCE(?, declared_duration), "
            "video_height = COALESCE(?, video_height) WHERE video_id = ?",
            (detail if status == "layout" else None, stamp, duration, height, video_id),
        )
        if status == "layout":
            # Ask for a full decode once per set of bytes; a clean decode
            # settles it and the layout note is not raised again. A request
            # that came from a channel check becomes an ordinary one, so the
            # file is listed as a suspect and decoded ahead of the batch.
            conn.execute(
                "UPDATE source_health SET deep_requested_at = COALESCE(deep_requested_at, ?), "
                "deep_batch = NULL WHERE video_id = ? AND deep_status IS NULL",
                (stamp, video_id),
            )
        else:
            conn.execute(
                "UPDATE source_health SET confirmed = 0 "
                "WHERE video_id = ? AND (deep_status IS NULL OR deep_status != 'serious')",
                (video_id,),
            )
    _refresh_state(conn, video_id, now)


# --------------------------------------------------------------------------
# Quick sweep
# --------------------------------------------------------------------------

def _set_storage_problem(
    now: datetime, message: str, *, library_sweep: bool = True
) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        already = _config_get(conn, _KEY_STORAGE)
        if already is None:
            _config_set(
                conn, _KEY_STORAGE, json.dumps({"message": message, "since": _ts(now)})
            )
            _emit(conn, None, "storage_problem", {"reason": message}, now=now)
        else:
            previous = _json(already, {})
            _config_set(
                conn,
                _KEY_STORAGE,
                json.dumps({"message": message, "since": previous.get("since") or _ts(now)}),
            )
        if library_sweep:
            _config_set(conn, _KEY_LAST_SWEEP, _ts(now))
        conn.commit()
    log(f"⚠️ [SOURCE HEALTH] {message} Nothing was marked.")
    return {"status": "storage_problem", "message": message}


def _collect_entries(
    excluded: dict[str, set[str]], channel: str | None = None
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """List checkable source files as ``{video_id: entry}`` plus all IDs seen.

    ``excluded`` maps a channel folder to the video IDs in it that belong to
    a recovered-channel investigation. With ``channel``, only that channel's
    folder is listed.
    """
    entries: dict[str, dict[str, Any]] = {}
    present: set[str] = set()
    duplicates: set[str] = set()
    root = SOURCE_DIR / channel if channel is not None else None
    for entry in reconciliation._walk_real_source_files(root):
        video_id = entry.get("video_id")
        if not video_id or not is_valid_youtube_id(video_id):
            continue
        try:
            relative = Path(entry["path"]).relative_to(SOURCE_DIR)
        except ValueError:
            continue
        channel_dir = relative.parts[0] if len(relative.parts) > 1 else None
        if video_id in excluded.get(channel_dir or "", ()):
            # A file that belongs to a recovered-channel investigation is not
            # managed by TubeArchivist and has its own inspection workflow.
            # Other files in the same folder, which TubeArchivist still
            # knows, are checked like any other.
            continue
        present.add(video_id)
        if video_id in entries:
            duplicates.add(video_id)
            continue
        entries[video_id] = {**entry, "rel": str(relative), "channel_dir": channel_dir}
    for video_id in duplicates:
        # Two files for one ID: which one TubeArchivist owns is ambiguous.
        entries.pop(video_id, None)
    return entries, present


def run_quick_sweep(
    now: datetime | None = None, *, force: bool = False, channel: str | None = None
) -> dict[str, Any]:
    """Check the structure of every source file that is due. Read-only.

    With ``channel``, only that channel's folder is checked, and each file
    that passes is queued for a full decode as part of a channel check.
    """
    moment = _utc(now)
    if not _sweep_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        with _runtime_lock:
            _sweep_state.update(
                {
                    "running": True, "current": 0, "total": 0,
                    "started_at": _ts(moment), "channel": channel,
                }
            )
        result = _run_quick_sweep_locked(moment, force, channel)
        with _runtime_lock:
            _sweep_state["last_result"] = result
        return result
    finally:
        with _runtime_lock:
            _sweep_state["running"] = False
        _sweep_lock.release()


def _run_quick_sweep_locked(
    now: datetime, force: bool, channel: str | None = None
) -> dict[str, Any]:
    scoped = channel is not None
    with get_db() as conn:
        known = {
            row["video_id"]: row
            for row in (
                conn.execute("SELECT * FROM source_health WHERE channel_dir = ?", (channel,))
                if scoped
                else conn.execute("SELECT * FROM source_health")
            )
        }
        excluded: dict[str, set[str]] = {}
        for row in conn.execute(
            "SELECT c.source_channel_id, i.video_id FROM recovered_channel_items AS i "
            "JOIN recovered_channel_cases AS c ON c.case_id = i.case_id"
        ):
            excluded.setdefault(row["source_channel_id"], set()).add(row["video_id"])
        active = {
            row["video_id"]
            for row in conn.execute(
                "SELECT video_id FROM source_redownloads WHERE status IN "
                f"({','.join('?' for _ in ACTIVE_STATUSES)})",
                ACTIVE_STATUSES,
            )
        }
    if not SOURCE_DIR.is_dir():
        return _set_storage_problem(now, "The source folder is not available.")
    entries, present = _collect_entries(excluded, channel)
    if scoped and not present:
        # The folder is gone or empty. The library sweep decides what that
        # means; a channel check never forgets or marks anything over it.
        return {"status": "skipped", "message": "No source files were found for this channel."}
    if known and not scoped:
        seen_known = sum(1 for video_id in known if video_id in present)
        if not present:
            return _set_storage_problem(
                now, "The source folder is empty, but videos were there before."
            )
        if len(known) >= 20 and seen_known * 2 < len(known):
            return _set_storage_problem(
                now,
                f"Only {seen_known} of {len(known)} known source videos are visible. "
                "A disk or mount may be missing.",
            )

    recheck_cutoff = _ts(now - timedelta(days=SOURCE_HEALTH_QUICK_RECHECK_DAYS))
    settle_seconds = SOURCE_HEALTH_SETTLE_MINUTES * 60
    to_check: list[dict[str, Any]] = []
    settling = 0
    for video_id, entry in entries.items():
        if video_id in active:
            continue
        newest = max(entry["mtime_ns"], entry["ctime_ns"]) / 1_000_000_000
        if settle_seconds and now.timestamp() - newest < settle_seconds:
            # TubeArchivist may still be writing this file.
            settling += 1
            continue
        row = known.get(video_id)
        due = (
            force
            or _file_changed(row, entry)
            or row["quick_checked_at"] is None
            or row["quick_checked_at"] < recheck_cutoff
        )
        if due:
            to_check.append(entry)

    with _runtime_lock:
        _sweep_state["total"] = len(to_check)
    results: list[tuple[dict[str, Any], tuple[str, str | None, dict[str, Any] | None]]] = []
    if to_check:
        with ThreadPoolExecutor(
            max_workers=SOURCE_HEALTH_PROBE_WORKERS, thread_name_prefix="source-health-probe"
        ) as pool:
            for entry, outcome in zip(to_check, pool.map(_safe_quick_check, to_check)):
                results.append((entry, outcome))
                with _runtime_lock:
                    _sweep_state["current"] = len(results)
                if _stop_event.is_set():
                    break
    if _stop_event.is_set():
        return {"status": "stopped"}

    counts = {"ok": 0, "layout": 0, "invalid": 0, "unreadable": 0, "changed": 0, "unsupported": 0}
    for _entry, (status, _detail, _probe) in results:
        counts[status] = counts.get(status, 0) + 1
    checked = len(results) - counts["changed"] - counts["unsupported"]
    failures = counts["invalid"] + counts["unreadable"]
    if checked >= 20 and failures * 100 > SOURCE_HEALTH_OUTAGE_PERCENT * checked:
        return _set_storage_problem(
            now,
            f"{failures} of {checked} checked source videos could not be read. That many "
            "at once usually means a storage problem. If the files really are damaged, "
            "raise SOURCE_HEALTH_OUTAGE_PERCENT.",
            library_sweep=not scoped,
        )

    stamp = _ts(now)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = {
            row["video_id"]: row for row in conn.execute("SELECT * FROM source_health")
        }
        for entry, (status, detail, probe) in results:
            _apply_quick(conn, current.get(entry["video_id"]), entry, status, detail, probe, now)
            if scoped and status == "ok":
                # New and rewritten files join the channel check too.
                conn.execute(
                    "UPDATE source_health SET deep_requested_at = ?, deep_batch = ? "
                    "WHERE video_id = ? AND deep_requested_at IS NULL",
                    (stamp, channel, entry["video_id"]),
                )
        conn.executemany(
            "UPDATE source_health SET last_seen_at = ? WHERE video_id = ?",
            [(stamp, video_id) for video_id in present],
        )
        if scoped:
            # Forgetting vanished files, the sweep clock and the storage
            # alert all belong to the library-wide sweep.
            conn.commit()
            return _sweep_summary(counts, checked, settling, len(present), 0, channel)
        # A record whose file is gone is forgotten, unless an attempt still
        # holds a kept copy that the Health page must be able to offer up.
        holding = {
            row["video_id"]
            for row in conn.execute(
                "SELECT DISTINCT video_id FROM source_redownloads WHERE backup_path IS NOT NULL"
            )
        }
        gone = [
            video_id
            for video_id in current
            if video_id not in present and video_id not in active and video_id not in holding
        ]
        conn.executemany(
            "DELETE FROM source_health WHERE video_id = ?", [(video_id,) for video_id in gone]
        )
        _config_set(conn, _KEY_LAST_SWEEP, stamp)
        _config_set(conn, _KEY_STORAGE, None)
        conn.commit()
    return _sweep_summary(counts, checked, settling, len(present), len(gone), None)


def _sweep_summary(
    counts: dict[str, int],
    checked: int,
    settling: int,
    tracked: int,
    removed: int,
    channel: str | None,
) -> dict[str, Any]:
    summary = {
        "status": "completed",
        "checked": checked,
        "healthy": counts["ok"],
        "flagged": counts["invalid"] + counts["layout"],
        "unreadable": counts["unreadable"],
        "settling": settling,
        "tracked": tracked,
        "removed": removed,
    }
    if checked:
        where = f" in channel {channel}" if channel is not None else ""
        log(
            f"🩺 [SOURCE HEALTH] Quick sweep checked {checked} files{where}: "
            f"{summary['flagged']} flagged, {counts['unreadable']} unreadable."
        )
    return summary


def _safe_quick_check(entry: dict[str, Any]) -> tuple[str, str | None, dict[str, Any] | None]:
    try:
        return _quick_check(entry)
    except Exception as exc:  # noqa: BLE001 — one odd file must not end the sweep
        return "unreadable", f"Unexpected check failure: {exc.__class__.__name__}", None


def request_sweep(*, force: bool = True, channel: str | None = None) -> bool:
    """Start a quick sweep on its own thread; ``False`` if one is running."""
    global _sweep_thread
    with _runtime_lock:
        if _sweep_state.get("running") or (
            _sweep_thread is not None and _sweep_thread.is_alive()
        ):
            return False
        _sweep_state["running"] = True
        _sweep_thread = threading.Thread(
            target=_sweep_worker, args=(force, channel), daemon=True,
            name="source-health-sweep",
        )
        _sweep_thread.start()
        return True


def _sweep_worker(force: bool, channel: str | None = None) -> None:
    try:
        run_quick_sweep(force=force, channel=channel)
    except Exception as exc:  # noqa: BLE001 — worker boundary
        log(f"⚠️ [SOURCE HEALTH] Quick sweep failed: {exc}")
        with _runtime_lock:
            _sweep_state["running"] = False


def _maybe_start_sweep(now: datetime) -> None:
    with get_db() as conn:
        last = _parse(_config_get(conn, _KEY_LAST_SWEEP))
    if last is not None and now - last < timedelta(hours=SOURCE_HEALTH_QUICK_INTERVAL_HOURS):
        return
    request_sweep(force=False)


def _entry_for_row(row: sqlite3.Row) -> dict[str, Any] | None:
    path = _source_path(row["source_rel_path"])
    try:
        file_stat = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(file_stat.st_mode):
        return None
    return {
        "path": str(path),
        "video_id": row["video_id"],
        "rel": row["source_rel_path"],
        "channel_dir": row["channel_dir"],
        "size_bytes": file_stat.st_size,
        "mtime_ns": file_stat.st_mtime_ns,
        "ctime_ns": file_stat.st_ctime_ns,
        "device": file_stat.st_dev,
        "inode": file_stat.st_ino,
    }


def _recheck_due_suspects(now: datetime) -> int:
    """Give files that failed once their confirming second look."""
    cutoff = _ts(now - timedelta(minutes=SOURCE_HEALTH_CONFIRM_MINUTES))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM source_health h WHERE quick_status = 'invalid' "
            "AND quick_fail_count = 1 AND quick_first_failed_at <= ? "
            "AND NOT EXISTS (SELECT 1 FROM source_redownloads r WHERE r.video_id = h.video_id "
            f"AND r.status IN ({','.join('?' for _ in ACTIVE_STATUSES)})) "
            "ORDER BY quick_first_failed_at LIMIT ?",
            (cutoff, *ACTIVE_STATUSES, _SUSPECT_RECHECKS_PER_TICK),
        ).fetchall()
    done = 0
    for row in rows:
        entry = _entry_for_row(row)
        if entry is None or _file_changed(row, entry):
            # Gone or rewritten: the next sweep starts over on the new bytes.
            with get_db() as conn:
                conn.execute(
                    "UPDATE source_health SET quick_fail_count = 0, quick_first_failed_at = NULL, "
                    "quick_status = NULL, quick_checked_at = NULL WHERE video_id = ?",
                    (row["video_id"],),
                )
                _refresh_state(conn, row["video_id"], now)
                conn.commit()
            continue
        status, detail, probe = _safe_quick_check(entry)
        if status == "unreadable":
            continue
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT * FROM source_health WHERE video_id = ?", (row["video_id"],)
            ).fetchone()
            if fresh is not None:
                _apply_quick(conn, fresh, entry, status, detail, probe, now)
            conn.commit()
        done += 1
    return done


def request_recheck(video_id: str) -> dict[str, Any]:
    """Queue one video for a full decode ahead of the routine pass."""
    now = _utc()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
        ).fetchone()
        if row is None:
            raise SourceHealthError("This video is not tracked", 404)
        conn.execute(
            "UPDATE source_health SET quick_status = NULL, quick_checked_at = NULL, "
            "quick_fail_count = 0, quick_first_failed_at = NULL, deep_status = NULL, "
            "deep_checked_at = NULL, deep_requested_at = ?, deep_batch = NULL, "
            "deep_not_before = NULL, confirmed = 0, findings_json = NULL, updated_at = ? "
            "WHERE video_id = ?",
            (_ts(now), _ts(now), video_id),
        )
        entry = _entry_for_row(row)
        conn.commit()
    if entry is not None:
        status, detail, probe = _safe_quick_check(entry)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
            ).fetchone()
            if fresh is not None:
                _apply_quick(conn, fresh, entry, status, detail, probe, now)
                if status in {"ok", "layout"}:
                    conn.execute(
                        "UPDATE source_health SET deep_requested_at = ?, deep_batch = NULL "
                        "WHERE video_id = ?",
                        (_ts(now), video_id),
                    )
                    _refresh_state(conn, video_id, now)
            conn.commit()
    return _video_payload(video_id)


def dismiss(video_id: str, dismissed: bool) -> dict[str, Any]:
    now = _utc()
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE source_health SET dismissed_at = ?, updated_at = ? WHERE video_id = ?",
            (_ts(now) if dismissed else None, _ts(now), video_id),
        )
        conn.commit()
    if cursor.rowcount != 1:
        raise SourceHealthError("This video is not tracked", 404)
    return _video_payload(video_id)


# --------------------------------------------------------------------------
# Channel check
# --------------------------------------------------------------------------

_CHANNEL_SELECT = (
    "SELECT h.channel_dir AS channel_id, "
    "COALESCE(MAX(ci.display_name), MAX(v.channel)) AS name, "
    "COUNT(*) AS tracked, "
    "SUM(h.deep_checked_at IS NOT NULL) AS deep_checked, "
    "SUM(h.deep_requested_at IS NOT NULL AND h.deep_batch IS NOT NULL) AS check_queued, "
    "SUM(h.state = 'bad' AND h.dismissed_at IS NULL) AS bad, "
    "SUM(h.state = 'suspect' AND h.dismissed_at IS NULL) AS suspect, "
    "SUM(h.state = 'warning' AND h.dismissed_at IS NULL) AS warning, "
    "COALESCE(SUM(h.size_bytes), 0) AS size_bytes "
    "FROM source_health h "
    "LEFT JOIN videos v ON v.video_id = h.video_id "
    "LEFT JOIN channel_identities ci ON ci.channel_id = h.channel_dir "
)


def _channel_row_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "channel_id": row["channel_id"],
        "name": row["name"] or row["channel_id"],
        "tracked": row["tracked"],
        "deep_checked": row["deep_checked"] or 0,
        "check_queued": row["check_queued"] or 0,
        "bad": row["bad"] or 0,
        "suspect": row["suspect"] or 0,
        "warning": row["warning"] or 0,
        "size_bytes": row["size_bytes"] or 0,
    }


def list_channels() -> list[dict[str, Any]]:
    """Every channel folder with tracked source files, with its counts."""
    with get_db() as conn:
        rows = conn.execute(
            _CHANNEL_SELECT + "WHERE h.channel_dir IS NOT NULL GROUP BY h.channel_dir"
        ).fetchall()
    channels = [_channel_row_payload(row) for row in rows]
    return sorted(channels, key=lambda item: (str(item["name"]).casefold(), item["channel_id"]))


def _channel_payload(channel_id: str) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            _CHANNEL_SELECT + "WHERE h.channel_dir = ? GROUP BY h.channel_dir", (channel_id,)
        ).fetchone()
    if row is None:
        raise SourceHealthError("No source files are tracked for this channel", 404)
    return _channel_row_payload(row)


def request_channel_check(
    channel_id: str, actor: str | None, now: datetime | None = None
) -> dict[str, Any]:
    """Check one channel now: a quick check, then a full decode of each file.

    The decodes are queued ahead of the routine pass and run one at a time
    while nothing else is using the disks. Read-only, like every check.
    """
    if not SOURCE_HEALTH_ENABLED:
        raise SourceHealthError(
            "Source health is turned off (SOURCE_HEALTH_ENABLED=false), so nothing "
            "would run this check.",
            409,
        )
    moment = _utc(now)
    clause, params = _active_redownload_clause("source_health")
    _channel_payload(channel_id)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE source_health SET deep_requested_at = ?, deep_batch = ?, updated_at = ? "
            "WHERE channel_dir = ? AND deep_requested_at IS NULL "
            # A file that will not open at all is already being followed up.
            f"AND (quick_status IS NULL OR quick_status != 'invalid') AND {clause}",
            (_ts(moment), channel_id, _ts(moment), channel_id, *params),
        )
        queued = cursor.rowcount
        conn.commit()
    quick_started = request_sweep(force=True, channel=channel_id)
    log(
        f"🩺 [SOURCE HEALTH] Channel check of {channel_id} requested by "
        f"{actor or 'an administrator'}: {queued} files queued for a full decode."
    )
    return {
        "channel": _channel_payload(channel_id),
        "queued": queued,
        "quick_check_started": quick_started,
    }


def cancel_channel_check(channel_id: str, actor: str | None) -> dict[str, Any]:
    """Withdraw the full decodes a channel check queued and has not run yet."""
    _channel_payload(channel_id)
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE source_health SET deep_requested_at = NULL, deep_batch = NULL "
            "WHERE deep_batch = ? AND deep_requested_at IS NOT NULL",
            (channel_id,),
        )
        withdrawn = cursor.rowcount
        conn.commit()
    if withdrawn:
        log(
            f"🩺 [SOURCE HEALTH] Channel check of {channel_id} stopped by "
            f"{actor or 'an administrator'}: {withdrawn} full decodes withdrawn."
        )
    return {"channel": _channel_payload(channel_id), "withdrawn": withdrawn}


# --------------------------------------------------------------------------
# Deep pass
# --------------------------------------------------------------------------

def _active_redownload_clause(alias: str = "h") -> tuple[str, tuple[str, ...]]:
    marks = ",".join("?" for _ in ACTIVE_STATUSES)
    return (
        f"NOT EXISTS (SELECT 1 FROM source_redownloads r WHERE r.video_id = {alias}.video_id "
        f"AND r.status IN ({marks}))",
        ACTIVE_STATUSES,
    )


def _other_work_idle() -> bool:
    """A background decode only starts when nothing else wants the disks."""
    if salvage.active_job_count():
        return False
    if recovered_channels.inspection_active():
        return False
    with transcode._active_transcodes_lock:
        if transcode._active_transcodes:
            return False
    with get_db() as conn:
        marks = ",".join("?" for _ in reference_repair._ACTIVE)
        if conn.execute(
            f"SELECT 1 FROM recovered_media_repairs WHERE status IN ({marks}) LIMIT 1",
            tuple(reference_repair._ACTIVE),
        ).fetchone():
            return False
        if conn.execute(
            "SELECT 1 FROM source_redownloads WHERE status IN ('backing_up', 'verifying') LIMIT 1"
        ).fetchone():
            return False
    return True


def _routine_deep_allowed(now: datetime) -> bool:
    if SOURCE_HEALTH_DEEP_PER_HOUR <= 0:
        return False
    if _last_routine_deep is not None:
        spacing = timedelta(seconds=3600 / SOURCE_HEALTH_DEEP_PER_HOUR)
        if now - _last_routine_deep < spacing:
            return False
    if SOURCE_HEALTH_DEEP_WINDOW is not None:
        local = now.astimezone()
        minute = local.hour * 60 + local.minute
        start, end = SOURCE_HEALTH_DEEP_WINDOW
        inside = start <= minute < end if start < end else (minute >= start or minute < end)
        if not inside:
            return False
    return True


def _next_deep_candidate(now: datetime) -> tuple[sqlite3.Row | None, bool]:
    clause, params = _active_redownload_clause()
    ready = "(h.deep_not_before IS NULL OR h.deep_not_before <= ?)"
    with get_db() as conn:
        row = conn.execute(
            f"SELECT * FROM source_health h WHERE h.deep_requested_at IS NOT NULL AND {ready} "
            # Single requests and suspects go ahead of a whole-channel check.
            f"AND {clause} ORDER BY h.deep_batch IS NOT NULL, h.deep_requested_at, "
            "h.video_id LIMIT 1",
            (_ts(now), *params),
        ).fetchone()
        if row is not None:
            return row, False
        if not _routine_deep_allowed(now):
            return None, True
        cutoff = _ts(now - timedelta(days=SOURCE_HEALTH_DEEP_RECHECK_DAYS))
        row = conn.execute(
            f"SELECT * FROM source_health h WHERE h.quick_status = 'ok' AND {ready} "
            "AND (h.deep_checked_at IS NULL OR h.deep_checked_at < ?) "
            f"AND {clause} "
            "ORDER BY h.deep_checked_at IS NOT NULL, h.deep_checked_at, h.video_id LIMIT 1",
            (_ts(now), cutoff, *params),
        ).fetchone()
        return row, True


def _defer_deep(video_id: str, until: datetime) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE source_health SET deep_not_before = ? WHERE video_id = ?",
            (_ts(until), video_id),
        )
        conn.commit()


def _advance_deep(now: datetime) -> None:
    global _deep_job, _last_routine_deep
    if _deep_job is not None:
        job = salvage.get_job(_deep_job["job_id"])
        if job is not None and job["status"] in {"queued", "running"}:
            return
        finished, _deep_job = _deep_job, None
        if job is None:
            _defer_deep(finished["video_id"], now + timedelta(minutes=10))
            return
        _apply_deep_result(finished["video_id"], job, finished, now)
        salvage.discard_job(job["id"])
        return
    if not _other_work_idle():
        return
    row, routine = _next_deep_candidate(now)
    if row is None:
        return
    entry = _entry_for_row(row)
    if entry is None or _file_changed(row, entry):
        # The quick sweep owns noticing new bytes; look again after it has.
        _defer_deep(row["video_id"], now + timedelta(hours=1))
        return
    job, message, status = salvage.start_job(entry["path"], "diagnose", background=True)
    if job is None:
        if status in {409, 429}:
            _defer_deep(row["video_id"], now + timedelta(minutes=10))
        else:
            _apply_deep_failure(row["video_id"], message or "The file could not be opened.", now)
        return
    _deep_job = {
        "job_id": job["id"],
        "video_id": row["video_id"],
        "size_bytes": entry["size_bytes"],
        "mtime_ns": entry["mtime_ns"],
    }
    if routine:
        _last_routine_deep = now


def _apply_deep_failure(video_id: str, error: str, now: datetime) -> None:
    kind = _classify_probe_error(error)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if kind in {"unreadable", "changed", "unsupported"}:
            conn.execute(
                "UPDATE source_health SET deep_not_before = ? WHERE video_id = ?",
                (_ts(now + timedelta(hours=1)), video_id),
            )
        else:
            # The decoder could not even parse the container.
            conn.execute(
                "UPDATE source_health SET deep_status = 'failed', deep_checked_at = ?, "
                "deep_requested_at = NULL, deep_batch = NULL, deep_not_before = NULL "
                "WHERE video_id = ?",
                (_ts(now), video_id),
            )
            _apply_invalid(conn, video_id, _readable_error(error), now)
            _refresh_state(conn, video_id, now)
        conn.commit()


def _diagnosis_summary(result: dict[str, Any]) -> dict[str, Any]:
    tier, findings = recovered_channels._classify_diagnosis(result)
    source = result.get("source") if isinstance(result.get("source"), dict) else {}
    duration, height = _probe_metrics(source)
    return {
        "tier": tier,
        "messages": [str(item.get("message")) for item in findings if item.get("message")][:20],
        "sha256": result.get("input_sha256"),
        "declared_duration": duration,
        "readable_duration": source.get("readable_duration_seconds"),
        "height": height,
    }


def _apply_deep_result(
    video_id: str,
    job: dict[str, Any],
    started: dict[str, Any],
    now: datetime,
) -> None:
    if job["status"] == "cancelled":
        # An operator's job took priority. Try again shortly.
        _defer_deep(video_id, now + timedelta(minutes=10))
        return
    if job["status"] == "failed":
        _apply_deep_failure(video_id, str(job.get("error") or "Diagnosis failed"), now)
        return
    summary = _diagnosis_summary(job.get("result") or {})
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
        ).fetchone()
        if row is None or (row["size_bytes"], row["mtime_ns"]) != (
            started["size_bytes"], started["mtime_ns"],
        ):
            conn.commit()
            return
        confirmed = 0
        requested: str | None = None
        not_before: str | None = None
        if summary["tier"] == "serious":
            previous = _parse(row["deep_checked_at"])
            interval = timedelta(minutes=SOURCE_HEALTH_CONFIRM_MINUTES)
            if (
                row["deep_status"] == "serious"
                and row["sha256"] == summary["sha256"]
                and previous is not None
                and now - previous >= interval
            ):
                confirmed = 1
            elif row["confirmed"]:
                confirmed = 1
            else:
                # One more full decode, later, before anything automatic acts.
                requested, not_before = _ts(now), _ts(now + interval)
        conn.execute(
            "UPDATE source_health SET deep_status = ?, deep_checked_at = ?, "
            "deep_requested_at = ?, deep_batch = NULL, deep_not_before = ?, confirmed = ?, "
            "sha256 = ?, "
            "findings_json = ?, declared_duration = COALESCE(?, declared_duration), "
            "video_height = COALESCE(?, video_height), updated_at = ? WHERE video_id = ?",
            (
                summary["tier"], _ts(now), requested, not_before, confirmed,
                summary["sha256"], json.dumps(summary["messages"], ensure_ascii=True),
                summary["declared_duration"], summary["height"], _ts(now), video_id,
            ),
        )
        _refresh_state(conn, video_id, now)
        conn.commit()


# --------------------------------------------------------------------------
# Re-download through TubeArchivist
# --------------------------------------------------------------------------

def _stat_tuple(path: Path) -> tuple[int, int, int, int] | None:
    try:
        file_stat = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(file_stat.st_mode):
        return None
    return file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns, file_stat.st_ctime_ns


def _fingerprint_tuple(value: object) -> tuple[int, int, int, int] | None:
    data = _json(value, None)
    if not isinstance(data, dict):
        return None
    try:
        return (
            int(data["inode"]), int(data["size_bytes"]),
            int(data["mtime_ns"]), int(data["ctime_ns"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _release(redownload_id: str) -> None:
    with _runtime_lock:
        reservation = _reservations.pop(redownload_id, None)
        _poll.pop(redownload_id, None)
    release_media(reservation)


def _ensure_reservation(redownload_id: str, path: Path) -> bool:
    """Keep other writers off the file while TubeArchivist replaces it.

    Leases live in memory, so after a restart this simply takes a new one.
    """
    with _runtime_lock:
        if redownload_id in _reservations:
            return True
    try:
        file_stat = os.lstat(path)
    except OSError:
        return False
    try:
        reservation = reserve_media(
            {(file_stat.st_dev, file_stat.st_ino)},
            paths=(path,),
            owner=f"source re-download {redownload_id[:8]}",
        )
    except MediaReservationConflict:
        return False
    with _runtime_lock:
        _reservations[redownload_id] = reservation
    return True


def _update(
    conn: sqlite3.Connection,
    redownload_id: str,
    expected_status: str,
    now: datetime,
    **fields: Any,
) -> bool:
    fields["updated_at"] = _ts(now)
    assignments = ", ".join(f"{name} = ?" for name in fields)
    cursor = conn.execute(
        f"UPDATE source_redownloads SET {assignments} WHERE redownload_id = ? AND status = ?",
        (*fields.values(), redownload_id, expected_status),
    )
    return cursor.rowcount == 1


def _finish(
    row: dict[str, Any],
    status: str,
    error: str | None,
    now: datetime,
    **fields: Any,
) -> None:
    """Move an attempt to a terminal status, keeping any backup it made."""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = _update(
            conn, row["redownload_id"], row["status"], now,
            status=status, error=error, completed_at=_ts(now), **fields,
        )
        if changed and status != "cancelled":
            _emit(
                conn, row["video_id"], f"redownload_{status}",
                {"reason": error, "trigger": row["trigger"]}, now=now,
            )
        conn.commit()
    with _runtime_lock:
        _verify_jobs.pop(row["redownload_id"], None)
    _release(row["redownload_id"])
    if changed and status != "cancelled":
        log(f"🩺 [SOURCE HEALTH] Re-download of {row['video_id']} ended {status}: {error or 'ok'}")


def _defer(row: dict[str, Any], now: datetime, delay: timedelta, *, to_queue: bool = True) -> None:
    with get_db() as conn:
        _update(
            conn, row["redownload_id"], row["status"], now,
            status="queued" if to_queue else row["status"],
            not_before=_ts(now + delay),
        )
        conn.commit()


def _health_row(video_id: str) -> sqlite3.Row | None:
    with get_db() as conn:
        return conn.execute(
            "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
        ).fetchone()


def _ta_video_height(video: dict[str, Any]) -> int | None:
    heights = [
        int(stream["height"])
        for stream in video.get("streams") or []
        if isinstance(stream, dict)
        and stream.get("type") == "video"
        and isinstance(stream.get("height"), int)
    ]
    return max(heights) if heights else None


def _same_media_path(media_url: str, source_rel_path: str) -> bool:
    """Whether TubeArchivist's ``media_url`` names the tracked source file.

    The API reports ``<media root>/<channel ID>/<video ID>.mp4`` with the path
    URL-quoted (for example ``/youtube/UC.../abc.mp4``), while the tracked path
    is relative to the source folder. Only the trailing components that the
    tracked path has are compared, so any media root is accepted.
    """
    wanted = PurePosixPath(source_rel_path).parts
    reported = tuple(
        part
        for part in PurePosixPath(urllib.parse.unquote(media_url)).parts
        if part != "/"
    )
    return bool(wanted) and reported[-len(wanted):] == wanted


def _step_queued(row: dict[str, Any], now: datetime) -> None:
    video_id = row["video_id"]
    health = _health_row(video_id)
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    supported, reason, _version = ta_api.redownload_support()
    if not supported:
        _finish(row, "blocked", reason or "TubeArchivist does not support re-download.", now)
        return
    path = _source_path(health["source_rel_path"])
    if path.suffix.lower() != ".mp4":
        _finish(
            row, "blocked",
            "TubeArchivist always writes .mp4 files, so it would not replace this one.", now,
        )
        return
    if _stat_tuple(path) is None:
        _finish(row, "blocked", "The source file is no longer there.", now)
        return
    try:
        video = ta_api.get_video(video_id)
    except ta_api.TaApiError as exc:
        attempts = (row["attempts"] or 0) + 1
        if attempts >= _MAX_STEP_ATTEMPTS:
            _finish(row, "failed", str(exc), now, attempts=attempts)
        else:
            with get_db() as conn:
                _update(
                    conn, row["redownload_id"], "queued", now,
                    attempts=attempts, not_before=_ts(now + timedelta(minutes=10)),
                )
                conn.commit()
        return
    if video is None:
        _finish(
            row, "blocked",
            "TubeArchivist no longer lists this video, so it cannot replace the file.", now,
        )
        return
    channel = video.get("channel") if isinstance(video.get("channel"), dict) else {}
    if channel.get("channel_id") != health["channel_dir"]:
        _finish(
            row, "blocked",
            "TubeArchivist files this video under a different channel folder, "
            "so the new download would not replace this file.", now,
        )
        return
    media_url = video.get("media_url")
    if (
        isinstance(media_url, str)
        and media_url
        and not _same_media_path(media_url, health["source_rel_path"])
    ):
        # Paths stay out of the stored reason, which is also sent in alerts.
        log(
            f"🩺 [SOURCE HEALTH] {video_id}: TubeArchivist reports the file at "
            f"{urllib.parse.unquote(media_url)[:300]!r}; the damaged file is "
            f"{health['source_rel_path']!r} inside the source folder."
        )
        _finish(
            row, "blocked",
            "TubeArchivist stores this video at a different path than the damaged file. "
            "Both paths are in the activity log.",
            now,
        )
        return
    if row["trigger"] == "auto":
        if not health["confirmed"] or health["state"] != "bad" or health["dismissed_at"]:
            _finish(row, "cancelled", "The damage is no longer confirmed.", now)
            return
        if not _auto_budget_left(now, excluding=row["redownload_id"]):
            _defer(row, now, timedelta(hours=1))
            return
    player = video.get("player") if isinstance(video.get("player"), dict) else {}
    ta_duration = player.get("duration")
    old_duration = health["declared_duration"]
    if old_duration is None and isinstance(ta_duration, (int, float)) and ta_duration > 0:
        old_duration = float(ta_duration)
    old_height = health["video_height"] or _ta_video_height(video)
    with get_db() as conn:
        _update(
            conn, row["redownload_id"], "queued", now,
            status="probing", old_duration=old_duration, old_height=old_height,
            not_before=None,
        )
        conn.commit()


# How long a stored "this channel is reachable" answer is trusted before the
# channel is asked about again. A "gone" answer (terminated or deleted) is
# trusted for as long as an unavailable video waits before it is retried.
_CHANNEL_ACCESSIBLE_FRESH = timedelta(hours=24)


def _stored_channel_state(channel_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT designation, current_state, current_reason_code, current_state_at "
            "FROM channel_identities WHERE channel_id = ?",
            (channel_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def channel_known_gone(stored: dict[str, Any] | None) -> bool:
    """A channel marked terminated or deleted, or last seen as either."""
    return bool(
        stored
        and (
            stored.get("designation") in availability.DESIGNATION_STATES
            or stored.get("current_state") in availability.EXPLICIT_GONE_STATES
        )
    )


def _channel_check(
    channel_id: str, redownload_id: str, now: datetime
) -> tuple[str, str | None, bool]:
    """Is the channel still on YouTube? Returns (state, reason, pause).

    A recent answer from the Online availability page, or from an earlier
    re-download in the same channel, is reused, so many damaged videos in one
    channel cost one channel lookup. A new answer is recorded with the other
    availability evidence.
    """
    stored = _stored_channel_state(channel_id)
    if stored is not None:
        if stored["designation"] in availability.DESIGNATION_STATES:
            return (
                availability.DESIGNATION_STATES[stored["designation"]],
                f"designated_{stored['designation']}",
                False,
            )
        try:
            age = now - availability._parse_time(str(stored["current_state_at"]))
        except (TypeError, ValueError):
            age = None
        if age is not None and age >= timedelta(0):
            if (
                stored["current_state"] in availability.EXPLICIT_GONE_STATES
                and age <= timedelta(days=SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS)
            ):
                return stored["current_state"], stored["current_reason_code"], False
            if stored["current_state"] == "accessible" and age <= _CHANNEL_ACCESSIBLE_FRESH:
                return "accessible", stored["current_reason_code"], False
    try:
        result = availability.probe("channel", channel_id)
    except Exception as exc:  # noqa: BLE001 — a probe crash is a transient failure
        return "transient_failure", exc.__class__.__name__, False
    state = str(result.get("state") or "unavailable_unknown")
    pause = bool(result.get("pause"))
    if state != "transient_failure" and not pause:
        try:
            availability.record_observation(
                f"source-health:{redownload_id}", "channel", channel_id, channel_id,
                result, observed_at=_ts(now),
            )
        except Exception as exc:  # noqa: BLE001 — the answer still stands unrecorded
            log(f"⚠️ [SOURCE HEALTH] Could not record the channel check for {channel_id}: {exc}")
    return state, result.get("reason_code"), pause


def _retry_online_check(
    row: dict[str, Any], now: datetime, state: str, reason: Any, pause: bool, subject: str
) -> None:
    """The lookup did not give an answer: wait and ask again, a few times."""
    attempts = (row["attempts"] or 0) + 1
    if attempts >= _MAX_STEP_ATTEMPTS:
        _finish(
            row, "failed",
            f"Could not find out whether the {subject} is still online.", now,
            attempts=attempts, availability_state=state, availability_reason=reason,
        )
        return
    delay = timedelta(hours=6) if pause else timedelta(minutes=30)
    with get_db() as conn:
        _update(
            conn, row["redownload_id"], "probing", now,
            status="queued", attempts=attempts, not_before=_ts(now + delay),
            availability_state=state, availability_reason=reason,
        )
        conn.commit()


def _step_probing(row: dict[str, Any], now: datetime) -> None:
    health = _health_row(row["video_id"])
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    channel_id = health["channel_dir"] or ""
    # The channel first: when it is gone from YouTube, none of its videos can
    # be downloaded again, and there is no point asking about each one.
    if availability._CHANNEL_ID_RE.fullmatch(channel_id):
        channel_state, channel_reason, channel_pause = _channel_check(
            channel_id, row["redownload_id"], now
        )
        if channel_state in availability.EXPLICIT_GONE_STATES:
            _finish(
                row, "unavailable",
                "The channel is no longer on YouTube, so this video cannot be downloaded "
                "again. The damaged file was left untouched.",
                now,
                availability_state=f"channel_{availability.EXPLICIT_GONE_STATES[channel_state]}",
                availability_reason=channel_reason,
            )
            return
        if channel_state == "transient_failure" or channel_pause:
            _retry_online_check(
                row, now, "transient_failure", channel_reason, channel_pause, "channel"
            )
            return
    try:
        result = availability._rate_limited_video_probe(row["video_id"], channel_id)
    except Exception as exc:  # noqa: BLE001 — a probe crash is a transient failure
        result = {"state": "transient_failure", "reason_code": exc.__class__.__name__}
    state = str(result.get("state") or "unavailable_unknown")
    reason = result.get("reason_code")
    if state == "available" and not result.get("pause"):
        with get_db() as conn:
            _update(
                conn, row["redownload_id"], "probing", now,
                status="backing_up", availability_state=state, availability_reason=reason,
            )
            conn.commit()
        return
    if state == "transient_failure" or result.get("pause"):
        _retry_online_check(row, now, state, reason, bool(result.get("pause")), "video")
        return
    # Gone, private, removed, restricted: the damaged copy is the only copy.
    _finish(
        row, "unavailable",
        f"The video is not available online any more ({state.replace('_', ' ')}). "
        "The damaged file was left untouched.",
        now, availability_state=state, availability_reason=reason,
    )


def _backup_path_is_safe(path: Path) -> bool:
    try:
        return path_within(path, (_backup_root(),)) and path.name.startswith("original")
    except (OSError, RuntimeError, ValueError):
        return False


def _remove_backup(path_text: str | None) -> bool:
    """Delete one backup file and its (then empty) attempt directory."""
    if not path_text:
        return False
    path = Path(path_text)
    if not _backup_path_is_safe(path):
        return False
    directory = path.parent
    removed = False
    try:
        if stat.S_ISREG(os.lstat(path).st_mode):
            os.unlink(path)
            removed = True
    except OSError:
        pass
    _clear_attempt_dir(directory)
    return removed


def _clear_attempt_dir(directory: Path, *, partial_only: bool = False) -> None:
    try:
        if directory.parent.resolve(strict=True) != _backup_root().resolve(strict=True):
            return
        if stat.S_ISLNK(os.lstat(directory).st_mode):
            return
        for child in directory.iterdir():
            is_partial = child.name.startswith(".backup-")
            if partial_only and not is_partial:
                continue
            if is_partial or not partial_only:
                if stat.S_ISREG(os.lstat(child).st_mode):
                    os.unlink(child)
        if not partial_only:
            os.rmdir(directory)
    except OSError:
        pass


def _adopt_previous_backup(row: dict[str, Any], source_sha: str, now: datetime) -> bool:
    """Reuse a verified copy left by an earlier attempt on the same bytes."""
    with get_db() as conn:
        previous = conn.execute(
            "SELECT redownload_id, backup_path FROM source_redownloads "
            "WHERE video_id = ? AND redownload_id != ? AND backup_path IS NOT NULL "
            "AND backup_sha256 = ? ORDER BY created_at DESC",
            (row["video_id"], row["redownload_id"], source_sha),
        ).fetchall()
    for candidate in previous:
        path = Path(candidate["backup_path"])
        if not _backup_path_is_safe(path):
            continue
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            continue
        try:
            if reference_repair._hash_fd(fd) != source_sha:
                continue
        except (OSError, reference_repair.ReferenceRepairError):
            continue
        finally:
            os.close(fd)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE source_redownloads SET backup_path = NULL WHERE redownload_id = ?",
                (candidate["redownload_id"],),
            )
            _update(conn, row["redownload_id"], "backing_up", now, backup_path=str(path))
            conn.commit()
        return True
    return False


def _step_backing_up(row: dict[str, Any], now: datetime) -> None:
    health = _health_row(row["video_id"])
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    path = _source_path(health["source_rel_path"])
    try:
        media = salvage._open_media(str(path))
    except salvage.SalvageError as exc:
        _finish(row, "blocked", f"The damaged file could not be opened: {exc}", now)
        return
    partial: Path | None = None
    directory: Path | None = None
    try:
        if reference_repair._has_symlink_below(SOURCE_DIR, media.resolved_path):
            _finish(row, "blocked", "The source path goes through a symbolic link.", now)
            return
        if not _ensure_reservation(row["redownload_id"], path):
            with _runtime_lock:
                _poll.setdefault(row["redownload_id"], {})["next"] = now + timedelta(minutes=2)
            return
        try:
            source_sha = reference_repair._hash_fd(media.fd)
        except (OSError, reference_repair.ReferenceRepairError) as exc:
            _finish(
                row, "blocked",
                f"The damaged file cannot be read completely, so no copy could be kept: {exc}",
                now,
            )
            return
        if not _adopt_previous_backup(row, source_sha, now):
            try:
                directory = reference_repair._prepare_dir(
                    row["redownload_id"], parent=_BACKUP_PARENT
                )
            except (OSError, reference_repair.ReferenceRepairError, salvage.SalvageError) as exc:
                _finish(row, "blocked", f"Could not prepare the backup folder: {exc}", now)
                return
            final = directory / f"original{media.suffix}"
            # Journal where the copy will live before any bytes are written.
            with get_db() as conn:
                _update(conn, row["redownload_id"], "backing_up", now, backup_path=str(final))
                conn.commit()
            free = shutil.disk_usage(directory).free
            if free < media.size + reference_repair._FREE_RESERVE:
                _clear_attempt_dir(directory)
                _finish(
                    row, "blocked",
                    "Not enough free space to keep a copy of the damaged file.",
                    now, backup_path=None,
                )
                return
            partial = directory / f".backup-{secrets.token_hex(6)}.partial{media.suffix}"
            try:
                checksum, _copied = reference_repair._copy_fd(media.fd, partial, 0o600)
            except (OSError, reference_repair.ReferenceRepairError) as exc:
                _clear_attempt_dir(directory)
                _finish(
                    row, "blocked",
                    f"The damaged file cannot be read completely, so no copy could be kept: {exc}",
                    now, backup_path=None,
                )
                return
            if checksum != source_sha:
                _clear_attempt_dir(directory)
                _finish(
                    row, "failed", "The source file changed while it was being copied.",
                    now, backup_path=None,
                )
                return
            os.replace(partial, final)
            partial = None
            directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        fingerprint = reference_repair._fingerprint(os.fstat(media.fd))
        with get_db() as conn:
            _update(
                conn, row["redownload_id"], "backing_up", now,
                status="requesting", backup_sha256=source_sha,
                old_fingerprint_json=json.dumps(fingerprint),
            )
            conn.commit()
    finally:
        media.close()
        if partial is not None:
            try:
                os.unlink(partial)
            except OSError:
                pass


def _step_requesting(row: dict[str, Any], now: datetime) -> None:
    health = _health_row(row["video_id"])
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    path = _source_path(health["source_rel_path"])
    _ensure_reservation(row["redownload_id"], path)
    video_id = row["video_id"]
    try:
        item = ta_api.get_download_item(video_id)
        if item is not None and item.get("message"):
            # Left over from an earlier failed download of this same video.
            ta_api.delete_download_item(video_id)
            item = None
        already_replaced = _stat_tuple(path) != _fingerprint_tuple(row["old_fingerprint_json"])
        task_id = row["ta_task_id"]
        if item is None and not already_replaced:
            task_id = ta_api.request_redownload(video_id)
    except ta_api.TaApiError as exc:
        attempts = (row["attempts"] or 0) + 1
        if attempts >= _MAX_STEP_ATTEMPTS:
            _finish(row, "failed", f"TubeArchivist did not accept the request: {exc}", now,
                    attempts=attempts)
        else:
            with get_db() as conn:
                _update(conn, row["redownload_id"], "requesting", now, attempts=attempts)
                conn.commit()
            with _runtime_lock:
                _poll.setdefault(row["redownload_id"], {})["next"] = now + timedelta(minutes=1)
        return
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _update(
            conn, row["redownload_id"], "requesting", now,
            status="downloading", ta_task_id=task_id,
            requested_at=row["requested_at"] or _ts(now),
            queue_seen=1 if item is not None else 0,
        ):
            _emit(conn, video_id, "redownload_started", {"trigger": row["trigger"]}, now=now)
        conn.commit()
    log(f"🩺 [SOURCE HEALTH] Asked TubeArchivist to download {video_id} again.")


def _step_downloading(row: dict[str, Any], now: datetime) -> None:
    health = _health_row(row["video_id"])
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    path = _source_path(health["source_rel_path"])
    requested = _parse(row["requested_at"]) or now
    age = now - requested
    with _runtime_lock:
        state = _poll.setdefault(row["redownload_id"], {})
        state["next"] = now + timedelta(
            seconds=_FAST_POLL_SECONDS
            if age < timedelta(minutes=_FAST_POLL_MINUTES)
            else _SLOW_POLL_SECONDS
        )
    _ensure_reservation(row["redownload_id"], path)
    try:
        item = ta_api.get_download_item(row["video_id"])
    except ta_api.TaApiError:
        item = None
        if age < timedelta(hours=SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS):
            return
    timed_out = age >= timedelta(hours=SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS)
    if item is not None:
        message = item.get("message")
        if message:
            _finish(
                row, "failed", f"TubeArchivist could not download it: {str(message)[:500]}",
                now, ta_message=str(message)[:2000], queue_seen=1,
            )
            return
        if not row["queue_seen"]:
            with get_db() as conn:
                _update(conn, row["redownload_id"], "downloading", now, queue_seen=1)
                conn.commit()
        with _runtime_lock:
            state.pop("stable", None)
            state.pop("gone_since", None)
        if timed_out:
            _finish(row, "failed", "TubeArchivist did not finish the download in time.", now)
        return

    current = _stat_tuple(path)
    original = _fingerprint_tuple(row["old_fingerprint_json"])
    if current is not None and current != original:
        with _runtime_lock:
            stable = state.get("stable")
            if stable is None or stable[0] != current:
                # Possibly mid-copy. Wait for it to stop changing.
                state["stable"] = (current, now)
                return
            settled = now - stable[1] >= timedelta(seconds=_STABLE_SECONDS)
        if settled:
            with get_db() as conn:
                _update(conn, row["redownload_id"], "downloading", now, status="verifying")
                conn.commit()
            # The verifying decode takes its own lease on the new file.
            _release(row["redownload_id"])
        return

    with _runtime_lock:
        gone_since = state.setdefault("gone_since", now)
    if row["queue_seen"] and now - gone_since >= timedelta(minutes=_GONE_UNCHANGED_MINUTES):
        _finish(
            row, "failed",
            "TubeArchivist's queue entry went away but the file was not replaced.", now,
        )
    elif not row["queue_seen"] and age >= timedelta(minutes=_NEVER_QUEUED_MINUTES):
        _finish(row, "failed", "TubeArchivist never queued the download.", now)
    elif timed_out:
        _finish(row, "failed", "TubeArchivist did not finish the download in time.", now)


def _record_new_file(
    conn: sqlite3.Connection,
    video_id: str,
    path: Path,
    summary: dict[str, Any] | None,
    now: datetime,
    *,
    unparseable: str | None = None,
) -> None:
    """Bring the health row in line with the file TubeArchivist just wrote."""
    current = None
    try:
        current = os.lstat(path)
    except OSError:
        pass
    stamp = _ts(now)
    if current is not None:
        conn.execute(
            "UPDATE source_health SET device = ?, inode = ?, size_bytes = ?, mtime_ns = ? "
            "WHERE video_id = ?",
            (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, video_id),
        )
    if summary is not None:
        conn.execute(
            "UPDATE source_health SET quick_status = 'ok', quick_detail = NULL, "
            "quick_checked_at = ?, quick_fail_count = 0, quick_first_failed_at = NULL, "
            "deep_status = ?, deep_checked_at = ?, deep_requested_at = NULL, deep_batch = NULL, "
            "deep_not_before = NULL, confirmed = 0, sha256 = ?, findings_json = ?, "
            "declared_duration = ?, video_height = ?, dismissed_at = NULL, updated_at = ? "
            "WHERE video_id = ?",
            (
                stamp, summary["tier"], stamp, summary["sha256"],
                json.dumps(summary["messages"], ensure_ascii=True),
                summary["declared_duration"], summary["height"], stamp, video_id,
            ),
        )
    else:
        conn.execute(
            "UPDATE source_health SET quick_status = 'invalid', quick_detail = ?, "
            "quick_checked_at = ?, quick_fail_count = 1, quick_first_failed_at = ?, "
            "deep_status = NULL, deep_checked_at = NULL, deep_requested_at = NULL, "
            "deep_batch = NULL, deep_not_before = NULL, confirmed = 0, sha256 = NULL, "
            "findings_json = NULL, dismissed_at = NULL, updated_at = ? WHERE video_id = ?",
            (unparseable, stamp, stamp, stamp, video_id),
        )
    _refresh_state(conn, video_id, now)


def _needs_review(
    row: dict[str, Any],
    path: Path,
    reason: str,
    summary: dict[str, Any] | None,
    now: datetime,
) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _update(
            conn, row["redownload_id"], "verifying", now,
            status="needs_review", error=reason, completed_at=_ts(now),
            new_sha256=summary["sha256"] if summary else None,
        ):
            _record_new_file(
                conn, row["video_id"], path, summary, now,
                unparseable=None if summary else reason,
            )
            _emit(
                conn, row["video_id"], "redownload_needs_review",
                {"reason": reason, "trigger": row["trigger"]}, now=now,
            )
        conn.commit()
    _release(row["redownload_id"])
    log(f"🩺 [SOURCE HEALTH] Re-download of {row['video_id']} needs review: {reason}")


def _step_verifying(row: dict[str, Any], now: datetime) -> None:
    health = _health_row(row["video_id"])
    if health is None:
        _finish(row, "blocked", "This video is no longer tracked.", now)
        return
    path = _source_path(health["source_rel_path"])
    redownload_id = row["redownload_id"]
    with _runtime_lock:
        job_id = _verify_jobs.get(redownload_id)
    if job_id is None:
        expected = row["old_duration"] if (row["old_duration"] or 0) > 0 else None
        job, message, status = salvage.start_job(
            str(path), "diagnose", expected_duration_seconds=expected
        )
        if job is None:
            if status in {409, 429}:
                return
            _needs_review(
                row, path, f"The new file could not be checked: {message}", None, now
            )
            return
        with _runtime_lock:
            _verify_jobs[redownload_id] = job["id"]
        return
    job = salvage.get_job(job_id)
    if job is not None and job["status"] in {"queued", "running"}:
        return
    with _runtime_lock:
        _verify_jobs.pop(redownload_id, None)
    if job is None or job["status"] == "cancelled":
        return
    if job["status"] == "failed":
        error = str(job.get("error") or "The check failed")
        if _classify_probe_error(error) in {"unreadable", "changed"}:
            return
        _needs_review(row, path, f"The new file does not open as a video: {error[:500]}", None, now)
        return
    summary = _diagnosis_summary(job.get("result") or {})
    if summary["sha256"] and summary["sha256"] == row["backup_sha256"]:
        # Same bytes as the damaged copy: TubeArchivist has not replaced it.
        # Go back to waiting, measured from the file as it is now.
        current = None
        try:
            current = reference_repair._fingerprint(os.lstat(path))
        except OSError:
            pass
        with get_db() as conn:
            _update(
                conn, redownload_id, "verifying", now, status="downloading",
                old_fingerprint_json=json.dumps(current) if current else row["old_fingerprint_json"],
            )
            conn.commit()
        return
    old_height, new_height = row["old_height"], summary["height"]
    if summary["tier"] != "clear":
        reason = (summary["messages"] or ["The new file did not decode cleanly."])[0]
        _needs_review(row, path, f"The new file has problems: {reason}", summary, now)
        return
    if old_height and new_height and new_height < old_height:
        _needs_review(
            row, path,
            f"The new file is lower resolution ({new_height}p instead of {old_height}p).",
            summary, now,
        )
        return
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        completed = _update(
            conn, redownload_id, "verifying", now,
            status="completed", completed_at=_ts(now), new_sha256=summary["sha256"],
            error=None,
        )
        if completed:
            _record_new_file(conn, row["video_id"], path, summary, now)
            # The stored codecs describe the old file.
            conn.execute(
                "UPDATE videos SET video_codec = NULL, audio_codec = NULL WHERE video_id = ?",
                (row["video_id"],),
            )
            _emit(
                conn, row["video_id"], "redownload_completed",
                {"trigger": row["trigger"]}, now=now,
            )
        conn.commit()
    _release(redownload_id)
    if completed:
        # Only now, with a verified replacement in place, drop the damaged copy.
        if _remove_backup(row["backup_path"]):
            with get_db() as conn:
                conn.execute(
                    "UPDATE source_redownloads SET backup_path = NULL WHERE redownload_id = ?",
                    (redownload_id,),
                )
                conn.commit()
        log(f"✅ [SOURCE HEALTH] {row['video_id']} was re-downloaded and checks out.")


_STEPS = {
    "queued": _step_queued,
    "probing": _step_probing,
    "backing_up": _step_backing_up,
    "requesting": _step_requesting,
    "downloading": _step_downloading,
    "verifying": _step_verifying,
}


def _advance_redownloads(now: datetime) -> str | None:
    """Advance the one re-download in flight by a single step."""
    marks = ",".join("?" for _ in IN_PROGRESS_STATUSES)
    with get_db() as conn:
        row = conn.execute(
            f"SELECT * FROM source_redownloads WHERE status IN ({marks}) "
            "ORDER BY created_at, rowid LIMIT 1",
            IN_PROGRESS_STATUSES,
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM source_redownloads WHERE status = 'queued' "
                "AND (not_before IS NULL OR not_before <= ?) "
                "ORDER BY created_at, rowid LIMIT 1",
                (_ts(now),),
            ).fetchone()
    if row is None:
        return None
    current = dict(row)
    with _runtime_lock:
        waiting_until = _poll.get(current["redownload_id"], {}).get("next")
    if waiting_until is not None and now < waiting_until:
        return current["status"]
    try:
        _STEPS[current["status"]](current, now)
    except Exception as exc:  # noqa: BLE001 — never let one attempt stop the worker
        log(f"⚠️ [SOURCE HEALTH] Re-download step {current['status']} failed: {exc}")
        _finish(current, "failed", f"Unexpected error: {exc}"[:1000], now)
    return current["status"]


def _auto_budget_left(now: datetime, *, excluding: str | None = None) -> bool:
    if SOURCE_HEALTH_AUTO_DAILY_LIMIT <= 0:
        return False
    with get_db() as conn:
        used = conn.execute(
            "SELECT COUNT(*) FROM source_redownloads WHERE trigger = 'auto' "
            "AND requested_at IS NOT NULL AND requested_at >= ? AND redownload_id != ?",
            (_ts(now - timedelta(hours=24)), excluding or ""),
        ).fetchone()[0]
    return used < SOURCE_HEALTH_AUTO_DAILY_LIMIT


def auto_redownload_enabled() -> bool:
    with get_db() as conn:
        stored = _config_get(conn, _KEY_AUTO)
    if stored is None:
        return SOURCE_HEALTH_AUTO_REDOWNLOAD
    return stored == "1"


def _auto_enqueue(now: datetime) -> int:
    """Queue confirmed-bad videos when the administrator has opted in."""
    if not auto_redownload_enabled():
        return 0
    supported, _reason, _version = ta_api.redownload_support()
    if not supported:
        return 0
    clause, params = _active_redownload_clause()
    cooldown = _ts(now - timedelta(days=SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT h.video_id FROM source_health h WHERE h.state = 'bad' AND h.confirmed = 1 "
            f"AND h.dismissed_at IS NULL AND {clause} "
            "AND NOT EXISTS (SELECT 1 FROM source_redownloads p WHERE p.video_id = h.video_id "
            "AND p.created_at >= ?) "
            "AND NOT EXISTS (SELECT 1 FROM source_redownloads q WHERE q.video_id = h.video_id "
            "AND q.status = 'needs_review') "
            "ORDER BY h.state_changed_at, h.video_id LIMIT ?",
            (*params, cooldown, max(1, SOURCE_HEALTH_AUTO_DAILY_LIMIT)),
        ).fetchall()
        waiting = conn.execute(
            "SELECT COUNT(*) FROM source_redownloads WHERE trigger = 'auto' "
            "AND status IN ('queued', 'probing', 'backing_up', 'requesting')"
        ).fetchone()[0]
        used = conn.execute(
            "SELECT COUNT(*) FROM source_redownloads WHERE trigger = 'auto' "
            "AND requested_at IS NOT NULL AND requested_at >= ?",
            (_ts(now - timedelta(hours=24)),),
        ).fetchone()[0]
    room = SOURCE_HEALTH_AUTO_DAILY_LIMIT - used - waiting
    queued = 0
    for row in rows:
        if queued >= room:
            break
        try:
            request_redownload(row["video_id"], trigger="auto", actor=None, now=now)
            queued += 1
        except SourceHealthError:
            continue
    return queued


def request_redownload(
    video_id: str,
    *,
    trigger: str,
    actor: str | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Queue one video to be downloaded again through TubeArchivist."""
    if trigger not in {"manual", "auto"}:
        raise SourceHealthError("Unknown trigger", 400)
    if not SOURCE_HEALTH_ENABLED:
        raise SourceHealthError(
            "Source health is turned off (SOURCE_HEALTH_ENABLED=false), so nothing "
            "would carry out the re-download",
            409,
        )
    moment = _utc(now)
    redownload_id = secrets.token_hex(12)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        health = conn.execute(
            "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
        ).fetchone()
        if health is None:
            raise SourceHealthError("This video is not tracked", 404)
        allowed = ("bad",) if trigger == "auto" else _MANUAL_STATES
        if health["state"] not in allowed:
            raise SourceHealthError(
                "This file is not flagged as damaged, so it will not be replaced", 409
            )
        try:
            conn.execute(
                "INSERT INTO source_redownloads "
                "(redownload_id, video_id, status, trigger, actor, created_at, updated_at) "
                "VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                (redownload_id, video_id, trigger, actor, _ts(moment), _ts(moment)),
            )
        except sqlite3.IntegrityError:
            raise SourceHealthError(
                "A re-download of this video is already in progress", 409
            ) from None
        conn.commit()
    return get_redownload(redownload_id)


def _public_redownload(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["redownload_id"],
        "video_id": row["video_id"],
        "status": row["status"],
        "active": row["status"] in ACTIVE_STATUSES,
        "trigger": row["trigger"],
        "actor": row["actor"],
        "availability_state": row["availability_state"],
        "ta_message": row["ta_message"],
        "error": row["error"],
        "has_backup": bool(row["backup_path"]),
        "created_at": row["created_at"],
        "requested_at": row["requested_at"],
        "completed_at": row["completed_at"],
    }


def get_redownload(redownload_id: str) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM source_redownloads WHERE redownload_id = ?", (redownload_id,)
        ).fetchone()
    if row is None:
        raise SourceHealthError("Re-download not found", 404)
    return _public_redownload(row)


def cancel_redownload(redownload_id: str, actor: str | None) -> dict[str, Any]:
    """Withdraw an attempt that has not yet been sent to TubeArchivist."""
    now = _utc()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM source_redownloads WHERE redownload_id = ?", (redownload_id,)
        ).fetchone()
    if row is None:
        raise SourceHealthError("Re-download not found", 404)
    if row["status"] != "queued":
        raise SourceHealthError(
            "This re-download has already started and can no longer be withdrawn", 409
        )
    _finish(dict(row), "cancelled", f"Withdrawn by {actor or 'an administrator'}", now)
    return get_redownload(redownload_id)


def accept_replacement(redownload_id: str, actor: str | None) -> dict[str, Any]:
    """Keep a replacement that was held for review and drop the old copy."""
    now = _utc()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM source_redownloads WHERE redownload_id = ?", (redownload_id,)
        ).fetchone()
        if row is None:
            raise SourceHealthError("Re-download not found", 404)
        if row["status"] != "needs_review":
            raise SourceHealthError("Only a replacement held for review can be accepted", 409)
        _update(
            conn, redownload_id, "needs_review", now, status="completed",
            error=f"Accepted by {actor or 'an administrator'}: {row['error'] or ''}".strip(),
        )
        conn.commit()
    if _remove_backup(row["backup_path"]):
        with get_db() as conn:
            conn.execute(
                "UPDATE source_redownloads SET backup_path = NULL WHERE redownload_id = ?",
                (redownload_id,),
            )
            conn.commit()
    return get_redownload(redownload_id)


def delete_backup(redownload_id: str, actor: str | None) -> dict[str, Any]:
    """Delete the kept copy of a damaged file once it is no longer wanted."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM source_redownloads WHERE redownload_id = ?", (redownload_id,)
        ).fetchone()
    if row is None:
        raise SourceHealthError("Re-download not found", 404)
    if row["status"] in ACTIVE_STATUSES:
        raise SourceHealthError("The copy is still needed while the re-download runs", 409)
    if not row["backup_path"]:
        raise SourceHealthError("There is no kept copy for this re-download", 409)
    _remove_backup(row["backup_path"])
    with get_db() as conn:
        conn.execute(
            "UPDATE source_redownloads SET backup_path = NULL WHERE redownload_id = ?",
            (redownload_id,),
        )
        conn.commit()
    log(f"🩺 [SOURCE HEALTH] Kept copy for {row['video_id']} deleted by {actor or 'an administrator'}.")
    return get_redownload(redownload_id)


def recover_interrupted() -> None:
    """Tidy attempts a restart caught mid-step. Starts no threads.

    Steps that had not yet asked TubeArchivist for anything start over. An
    attempt that had, keeps its status: the worker works out from
    TubeArchivist's queue and the file itself what happened in between.
    """
    now = _utc()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM source_redownloads WHERE status IN ('probing', 'backing_up')"
        ).fetchall()
        for row in rows:
            fields: dict[str, Any] = {"status": "queued", "not_before": None}
            if row["status"] == "backing_up" and not row["backup_sha256"]:
                if row["backup_path"]:
                    _clear_attempt_dir(Path(row["backup_path"]).parent)
                else:
                    _clear_attempt_dir(_backup_root() / row["redownload_id"])
                fields["backup_path"] = None
            _update(conn, row["redownload_id"], row["status"], now, **fields)
        conn.commit()


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

def _event_line(kind: str, details: dict[str, Any]) -> str:
    title = details.get("title") or details.get("video_id") or "A source video"
    channel = f" ({details['channel']})" if details.get("channel") else ""
    reason = f": {details['reason']}" if details.get("reason") else ""
    if kind.startswith("channel_"):
        name = details.get("channel") or details.get("channel_id") or "A channel"
        word = "deleted" if details.get("designation") == "deleted" else "terminated"
        if kind == "channel_gone":
            ending = (
                "its folder will be labelled automatically"
                if details.get("auto_label")
                else "review the folder label under Health, Online availability"
            )
            return f"Channel gone from YouTube ({word}): {name}. Confirmed twice, a day apart; {ending}."
        if kind == "channel_back":
            return (
                f"Channel is reachable again: {name}. Its folder is still labelled "
                f"{word}; the label can be removed under Health, Online availability."
            )
        if kind == "channel_labelled":
            return f"Folder labelled {word}: {name}"
        if kind == "channel_label_blocked":
            return f"Could not label the folder of {name} as {word}{reason}"
    if kind == "bad":
        return f"Will not play: {title}{channel}{reason}"
    if kind == "storage_problem":
        return f"Source storage problem{reason}"
    if kind == "redownload_completed":
        return f"Re-downloaded and verified: {title}{channel}"
    if kind == "redownload_failed":
        return f"Re-download failed: {title}{channel}{reason}"
    if kind == "redownload_unavailable":
        return f"No longer online, kept as is: {title}{channel}"
    if kind == "redownload_needs_review":
        return f"Re-downloaded but needs a look: {title}{channel}{reason}"
    if kind == "redownload_blocked":
        return f"Could not start a re-download: {title}{channel}{reason}"
    return f"{kind}: {title}{channel}"


def _build_message(events: list[tuple[str, dict[str, Any]]]) -> tuple[str, str]:
    lines = [_event_line(kind, details)[:300] for kind, details in events]
    shown = lines[:_NOTIFY_TITLES_PER_MESSAGE]
    if len(lines) > len(shown):
        shown.append(f"+{len(lines) - len(shown)} more")
    bad = sum(1 for kind, _details in events if kind == "bad")
    channel_events = sum(1 for kind, _details in events if kind.startswith("channel_"))
    if channel_events == len(events):
        title = (
            "TubeSorter: channel alert"
            if len(events) == 1
            else f"TubeSorter: {len(events)} channel updates"
        )
    elif channel_events:
        title = f"TubeSorter: {len(events)} updates"
    elif len(events) == 1:
        title = "TubeSorter: source video alert"
    elif bad == len(events):
        title = f"TubeSorter: {bad} source videos will not play"
    else:
        title = f"TubeSorter: {len(events)} source video updates"
    return title, "\n".join(shown)[:1800]


def _send_webhook(
    title: str,
    message: str,
    events: list[tuple[str, dict[str, Any]]],
) -> tuple[bool, str | None]:
    """POST one alert. The URL may hold a secret and is never logged."""
    try:
        if SOURCE_HEALTH_WEBHOOK_FORMAT == "ntfy":
            response = requests.post(
                SOURCE_HEALTH_WEBHOOK_URL,
                data=message.encode("utf-8"),
                headers={
                    "Title": title.encode("ascii", "ignore").decode(),
                    "Tags": "warning",
                    "Content-Type": "text/plain; charset=utf-8",
                },
                timeout=(5, 10),
                allow_redirects=False,
            )
        else:
            response = requests.post(
                SOURCE_HEALTH_WEBHOOK_URL,
                json={
                    "title": title,
                    "message": message,
                    "content": f"**{title}**\n{message}"[:1900],
                    "text": f"{title}\n{message}",
                    "priority": 5,
                    "event": events[0][0] if len(events) == 1 else "batch",
                    "videos": [
                        {
                            "video_id": details.get("video_id"),
                            "title": details.get("title"),
                            "channel": details.get("channel"),
                            "event": kind,
                        }
                        for kind, details in events
                        if details.get("video_id")
                    ][:50],
                },
                timeout=(5, 10),
                allow_redirects=False,
            )
    except requests.RequestException as exc:
        return False, exc.__class__.__name__
    status = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status < 300:
        return True, None
    return False, f"HTTP {status}"


def _flush_notifications(now: datetime) -> int:
    """Deliver pending alerts; return how many events were sent."""
    global _next_notify_at
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM source_health_events WHERE notified_at IS NULL "
            "AND notify_attempts < ? ORDER BY event_id LIMIT 200",
            (_NOTIFY_MAX_ATTEMPTS,),
        ).fetchall()
    if not rows:
        return 0
    wanted = [row for row in rows if row["kind"] in _NOTIFY_KINDS]
    quiet = [row["event_id"] for row in rows if row["kind"] not in _NOTIFY_KINDS]
    if not SOURCE_HEALTH_WEBHOOK_URL:
        # Nothing to send to. Mark them so a URL added later does not replay
        # the whole history at once.
        quiet.extend(row["event_id"] for row in wanted)
        wanted = []
    if quiet:
        with get_db() as conn:
            conn.executemany(
                "UPDATE source_health_events SET notified_at = ? WHERE event_id = ?",
                [(_ts(now), event_id) for event_id in quiet],
            )
            conn.commit()
    if not wanted:
        return 0
    if _next_notify_at is not None and now < _next_notify_at:
        return 0
    events = [(row["kind"], _json(row["details_json"], {})) for row in wanted]
    title, message = _build_message(events)
    delivered, problem = _send_webhook(title, message, events)
    ids = [(row["event_id"],) for row in wanted]
    with get_db() as conn:
        if delivered:
            conn.executemany(
                "UPDATE source_health_events SET notified_at = ? WHERE event_id = ?",
                [(_ts(now), event_id) for (event_id,) in ids],
            )
        else:
            conn.executemany(
                "UPDATE source_health_events SET notify_attempts = notify_attempts + 1 "
                "WHERE event_id = ?",
                ids,
            )
        conn.commit()
    if delivered:
        _next_notify_at = None
        return len(wanted)
    _next_notify_at = now + timedelta(minutes=_NOTIFY_RETRY_MINUTES)
    log(f"⚠️ [SOURCE HEALTH] Alert webhook failed ({problem}).")
    return 0


def send_test_notification() -> tuple[bool, str | None]:
    if not SOURCE_HEALTH_WEBHOOK_URL:
        return False, "SOURCE_HEALTH_WEBHOOK_URL is not set"
    return _send_webhook(
        "TubeSorter: test alert",
        "This is a test from the Health page. Alerts for damaged source videos arrive here.",
        [("test", {})],
    )


# --------------------------------------------------------------------------
# Read models
# --------------------------------------------------------------------------

def _row_payload(
    row: sqlite3.Row,
    attempts: list[sqlite3.Row],
    supported: bool,
) -> dict[str, Any]:
    latest = attempts[0] if attempts else None
    backup = next((item for item in attempts if item["backup_path"]), None)
    active = latest is not None and latest["status"] in ACTIVE_STATUSES
    return {
        "video_id": row["video_id"],
        "title": row["title"] or row["video_id"],
        "channel": row["channel"],
        "channel_dir": row["channel_dir"],
        "source_rel_path": row["source_rel_path"],
        "size_bytes": row["size_bytes"],
        "state": row["state"],
        "state_reason": row["state_reason"],
        "state_changed_at": row["state_changed_at"],
        "confirmed": bool(row["confirmed"]),
        "dismissed": bool(row["dismissed_at"]),
        "quick_status": row["quick_status"],
        "quick_detail": row["quick_detail"],
        "quick_checked_at": row["quick_checked_at"],
        "deep_status": row["deep_status"],
        "deep_checked_at": row["deep_checked_at"],
        "deep_pending": bool(row["deep_requested_at"]),
        "channel_check": bool(row["deep_requested_at"] and row["deep_batch"]),
        "channel_gone": channel_known_gone(
            {
                "designation": row["channel_designation"],
                "current_state": row["channel_state"],
            }
        ),
        "findings": _json(row["findings_json"], []),
        "redownload": _public_redownload(latest) if latest is not None else None,
        "backup_redownload_id": backup["redownload_id"] if backup is not None else None,
        "can_redownload": bool(
            supported
            and not active
            and row["state"] in _MANUAL_STATES
            and str(row["source_rel_path"]).lower().endswith(".mp4")
        ),
    }


_LIST_FILTERS = {
    "attention": (
        "h.dismissed_at IS NULL AND (h.state IN ('bad', 'suspect') OR EXISTS ("
        "SELECT 1 FROM source_redownloads r WHERE r.video_id = h.video_id AND r.status IN "
        "('queued','probing','backing_up','requesting','downloading','verifying','needs_review')))"
    ),
    "bad": "h.state = 'bad' AND h.dismissed_at IS NULL",
    "suspect": "h.state = 'suspect' AND h.dismissed_at IS NULL",
    "warning": "h.state = 'warning' AND h.dismissed_at IS NULL",
    "redownloads": "EXISTS (SELECT 1 FROM source_redownloads r WHERE r.video_id = h.video_id)",
    "dismissed": "h.dismissed_at IS NOT NULL",
    "all": "1",
}
_LIST_ORDER = (
    "CASE h.state WHEN 'bad' THEN 0 WHEN 'suspect' THEN 1 WHEN 'warning' THEN 2 "
    "WHEN 'unchecked' THEN 3 ELSE 4 END, h.state_changed_at DESC, h.video_id"
)


def _attempts_for(conn: sqlite3.Connection, video_ids: list[str]) -> dict[str, list[sqlite3.Row]]:
    grouped: dict[str, list[sqlite3.Row]] = {video_id: [] for video_id in video_ids}
    if not video_ids:
        return grouped
    marks = ",".join("?" for _ in video_ids)
    for row in conn.execute(
        f"SELECT * FROM source_redownloads WHERE video_id IN ({marks}) "
        "ORDER BY created_at DESC, rowid DESC",
        video_ids,
    ):
        grouped[row["video_id"]].append(row)
    return grouped


def list_videos(
    filter_name: str = "attention",
    page: int = 1,
    per_page: int = 100,
    channel: str | None = None,
) -> dict[str, Any]:
    where = _LIST_FILTERS.get(filter_name)
    if where is None:
        raise SourceHealthError("Unknown filter", 400)
    params: tuple[Any, ...] = ()
    if channel:
        where = f"({where}) AND h.channel_dir = ?"
        params = (channel,)
    supported, _reason, _version = ta_api.redownload_support()
    with get_db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM source_health h WHERE {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT h.*, v.title AS title, v.channel AS channel, "
            "ci.designation AS channel_designation, ci.current_state AS channel_state "
            "FROM source_health h "
            "LEFT JOIN videos v ON v.video_id = h.video_id "
            f"LEFT JOIN channel_identities ci ON ci.channel_id = h.channel_dir WHERE {where} "
            f"ORDER BY {_LIST_ORDER} LIMIT ? OFFSET ?",
            (*params, per_page, (page - 1) * per_page),
        ).fetchall()
        attempts = _attempts_for(conn, [row["video_id"] for row in rows])
    return {
        "videos": [_row_payload(row, attempts[row["video_id"]], supported) for row in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
        "filter": filter_name,
        "channel": channel or None,
    }


def _video_payload(video_id: str) -> dict[str, Any]:
    supported, _reason, _version = ta_api.redownload_support()
    with get_db() as conn:
        row = conn.execute(
            "SELECT h.*, v.title AS title, v.channel AS channel, "
            "ci.designation AS channel_designation, ci.current_state AS channel_state "
            "FROM source_health h "
            "LEFT JOIN videos v ON v.video_id = h.video_id "
            "LEFT JOIN channel_identities ci ON ci.channel_id = h.channel_dir "
            "WHERE h.video_id = ?",
            (video_id,),
        ).fetchone()
        if row is None:
            raise SourceHealthError("This video is not tracked", 404)
        attempts = _attempts_for(conn, [video_id])
    return _row_payload(row, attempts[video_id], supported)


def overview() -> dict[str, Any]:
    """Counts for the top-bar badge and the Health page summary. No TA calls."""
    with get_db() as conn:
        states = {
            row["state"]: row["count"]
            for row in conn.execute(
                "SELECT state, COUNT(*) AS count FROM source_health "
                "WHERE dismissed_at IS NULL GROUP BY state"
            )
        }
        tracked = conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0]
        deep_checked = conn.execute(
            "SELECT COUNT(*) FROM source_health WHERE deep_checked_at IS NOT NULL"
        ).fetchone()[0]
        channel_check_queued = conn.execute(
            "SELECT COUNT(*) FROM source_health "
            "WHERE deep_requested_at IS NOT NULL AND deep_batch IS NOT NULL"
        ).fetchone()[0]
        marks = ",".join("?" for _ in ACTIVE_STATUSES)
        redownloading = conn.execute(
            f"SELECT COUNT(*) FROM source_redownloads WHERE status IN ({marks})",
            ACTIVE_STATUSES,
        ).fetchone()[0]
        needs_review = conn.execute(
            "SELECT COUNT(*) FROM source_redownloads WHERE status = 'needs_review'"
        ).fetchone()[0]
        storage = _json(_config_get(conn, _KEY_STORAGE), None)
        last_sweep = _config_get(conn, _KEY_LAST_SWEEP)
    with _runtime_lock:
        sweep = {
            "running": bool(_sweep_state.get("running")),
            "current": _sweep_state.get("current", 0),
            "total": _sweep_state.get("total", 0),
            "channel": _sweep_state.get("channel") if _sweep_state.get("running") else None,
            "last_sweep_at": last_sweep,
        }
        deep_video = _deep_job["video_id"] if _deep_job is not None else None
    bad = states.get("bad", 0)
    from . import channel_watch

    channels = channel_watch.summary()
    return {
        "enabled": SOURCE_HEALTH_ENABLED,
        # Channels confirmed gone that still await a label decision, and
        # labelled channels that answer again.
        "channels_gone": channels["channels_gone"],
        "channels_back": channels["channels_back"],
        "attention": bad + needs_review + (1 if storage else 0),
        "bad": bad,
        "suspect": states.get("suspect", 0),
        "warning": states.get("warning", 0),
        "redownloading": redownloading,
        "needs_review": needs_review,
        "tracked": tracked,
        "deep_checked": deep_checked,
        "deep_running_video": deep_video,
        "channel_check_queued": channel_check_queued,
        "storage_problem": storage,
        "sweep": sweep,
    }


def get_settings() -> dict[str, Any]:
    supported, reason, version = ta_api.redownload_support()
    return {
        "enabled": SOURCE_HEALTH_ENABLED,
        "auto_redownload": auto_redownload_enabled(),
        "auto_daily_limit": SOURCE_HEALTH_AUTO_DAILY_LIMIT,
        "redownload_supported": supported,
        "redownload_blocked_reason": reason,
        "tubearchivist_version": version,
        "webhook_configured": bool(SOURCE_HEALTH_WEBHOOK_URL),
        "webhook_format": SOURCE_HEALTH_WEBHOOK_FORMAT,
        "quick_interval_hours": SOURCE_HEALTH_QUICK_INTERVAL_HOURS,
        "deep_per_hour": SOURCE_HEALTH_DEEP_PER_HOUR,
        "worker_running": bool(_worker_thread is not None and _worker_thread.is_alive()),
    }


def set_auto_redownload(enabled: bool, actor: str | None) -> dict[str, Any]:
    if enabled:
        supported, reason, _version = ta_api.redownload_support(refresh=True)
        if not supported:
            raise SourceHealthError(
                reason or "TubeArchivist does not support re-download", 409
            )
    with get_db() as conn:
        _config_set(conn, _KEY_AUTO, "1" if enabled else "0")
        conn.commit()
    log(
        f"🩺 [SOURCE HEALTH] Automatic re-download turned "
        f"{'on' if enabled else 'off'} by {actor or 'an administrator'}."
    )
    return get_settings()


# --------------------------------------------------------------------------
# Coordinator
# --------------------------------------------------------------------------

def _channel_watch_tick(moment: datetime) -> None:
    # Imported here: channel watch builds on the availability services, which
    # this module does not otherwise need at import time.
    from . import channel_watch

    channel_watch.tick(moment)


def tick(detect: bool = True, now: datetime | None = None) -> None:
    """Advance everything by one small step. Safe to call repeatedly."""
    moment = _utc(now)
    stages = [("re-download", lambda: _advance_redownloads(moment))]
    if detect:
        stages += [
            ("sweep", lambda: _maybe_start_sweep(moment)),
            ("recheck", lambda: _recheck_due_suspects(moment)),
            ("deep pass", lambda: _advance_deep(moment)),
            ("auto re-download", lambda: _auto_enqueue(moment)),
            ("channel watch", lambda: _channel_watch_tick(moment)),
        ]
    stages.append(("alerts", lambda: _flush_notifications(moment)))
    for name, stage in stages:
        try:
            stage()
        except Exception as exc:  # noqa: BLE001 — one stage must not stop the rest
            log(f"⚠️ [SOURCE HEALTH] {name} step failed: {exc}")


def _worker_loop(detect: bool) -> None:
    # Give startup recovery and the first library scan a head start.
    if _stop_event.wait(_STARTUP_DELAY_SECONDS):
        return
    while not _stop_event.is_set():
        tick(detect)
        _stop_event.wait(_TICK_SECONDS)


def _acquire_process_lock() -> bool:
    """Hold a lock for the life of the process so only one worker ever runs."""
    global _lock_fd
    if _lock_fd is not None:
        return True
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            DATA_DIR / "source-health.lock",
            os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
    except OSError as exc:
        log(f"⚠️ [SOURCE HEALTH] Could not open the worker lock: {exc}")
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _lock_fd = fd
    return True


def start_worker(detect: bool = True) -> bool:
    """Start the coordinator thread once per process.

    ``detect=False`` leaves out the sweeps and background decodes but still
    advances re-downloads an administrator starts by hand.
    """
    global _worker_thread
    if not SOURCE_HEALTH_ENABLED:
        return False
    with _runtime_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return True
        if not _acquire_process_lock():
            log("ℹ️ [SOURCE HEALTH] Another process already runs the health worker.")
            return False
        _stop_event.clear()
        _worker_thread = threading.Thread(
            target=_worker_loop, args=(detect,), daemon=True, name="source-health"
        )
        _worker_thread.start()
    return True


def reset_runtime_for_tests() -> None:
    global _deep_job, _last_routine_deep, _next_notify_at, _worker_thread, _sweep_thread, _lock_fd
    _stop_event.set()
    for thread in (_worker_thread, _sweep_thread):
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
    with _runtime_lock:
        for reservation in _reservations.values():
            release_media(reservation)
        _reservations.clear()
        _verify_jobs.clear()
        _poll.clear()
        _sweep_state.clear()
        _sweep_state.update({"running": False, "current": 0, "total": 0})
        _deep_job = None
        _last_routine_deep = None
        _next_notify_at = None
        _worker_thread = None
        _sweep_thread = None
        if _lock_fd is not None:
            try:
                os.close(_lock_fd)
            except OSError:
                pass
            _lock_fd = None
    _stop_event.clear()
