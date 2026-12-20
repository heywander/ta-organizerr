"""Hand videos of a recovered investigation back to TubeArchivist.

TubeArchivist's "Manual media files import" reads its import folder. For each
video it first asks YouTube; only when YouTube no longer has the video does
it fall back to the ``.info.json`` beside the file. So TubeSorter never has
to decide whether a video is still online: it always writes what it knows,
and TubeArchivist uses it only when it has nothing better.

Three properties of that import shape everything here:

* It stops the whole run at the first file ``ffprobe`` cannot read or the
  first metadata file with a key missing. Only videos that passed a full
  decode are offered, and every key it reads without a default is written.
* It moves the imported file to ``<channel id>/<video id>.mp4``, which is
  where the original already is, and overwrites it. The copy must therefore
  be byte-identical: it is hashed while it is written and compared with the
  checksum the decode recorded.
* It re-encodes anything that is not an ``.mp4``. Those are not offered.

Preparing changes nothing the library depends on: the link, the record and
the original stay as they are. Ownership passes only when a later scan sees
that TubeArchivist lists the video; then the video leaves the investigation
and the scan links it like any other.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import recovered_channels as cases
from . import ta_api, thumbnails
from .config import IMPORT_DIR
from .db import get_db
from .logging_util import log

PREPARED = "prepared"
_COPY_CHUNK = 4 * 1024 * 1024
_SPACE_MARGIN = 64 * 1024 * 1024
_THUMBNAIL_TIMEOUT = 60
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_ACTIVE = "('queued', 'running', 'cancelling')"

# Why a video is not offered, in the order the reasons are checked. The text
# is shown to the person, so each one says what to do about it.
_REASONS = {
    "prepared": "Already waiting in TubeArchivist's import folder.",
    "not_mp4": "Not an .mp4 file. TubeArchivist would re-encode it, losing quality.",
    "no_name": "Needs a title and a date first.",
    "not_checked": "Not checked yet. Run \"Do these videos play?\" first.",
    "damaged": "Has damage or could not be read. TubeArchivist's import stops at such a file.",
    "changed": "The file changed since it was checked. Check it again.",
    "repair": "Has a repair on record. Finish or discard the repair first.",
}


class _Cancelled(Exception):
    pass


def _reason(conn: sqlite3.Connection, case: sqlite3.Row, row: sqlite3.Row) -> str | None:
    """The key in ``_REASONS`` that keeps this video back, or ``None`` if ready."""
    if row["handback_status"] == PREPARED:
        return "prepared"
    if row["suffix"] != ".mp4":
        return "not_mp4"
    if not row["manual_title"] or not row["manual_published"]:
        return "no_name"
    if row["inspection_status"] not in {"completed", "inconclusive"}:
        return "not_checked"
    if (
        row["inspection_status"] != "completed"
        or row["health_tier"] not in {"clear", "minimal"}
        or not row["sha256"]
    ):
        return "damaged"
    if cases._fingerprint_error(row, case["source_channel_id"]) is not None:
        return "changed"
    repair = conn.execute(
        "SELECT 1 FROM recovered_media_repairs WHERE damaged_item_id = ? OR reference_item_id = ? LIMIT 1",
        (row["item_id"], row["item_id"]),
    ).fetchone()
    return "repair" if repair is not None else None


def _free_bytes() -> int | None:
    try:
        return shutil.disk_usage(IMPORT_DIR).free
    except OSError:
        return None


def _staged_names(video_id: str) -> dict[str, str]:
    return {
        "media": f"{video_id}.mp4",
        "metadata": f"{video_id}.info.json",
        "thumbnail": f"{video_id}.jpg",
    }


def status(case_id: str) -> dict[str, Any]:
    """What could be sent, what is waiting, and what holds the rest back."""
    with get_db() as conn:
        case = cases._require_case(conn, case_id)
        rows = conn.execute(
            "SELECT * FROM recovered_channel_items WHERE case_id = ? ORDER BY video_id",
            (case_id,),
        ).fetchall()
        reasons = [(row, _reason(conn, case, row)) for row in rows]
        returned = conn.execute(
            "SELECT COUNT(*) FROM recovered_channel_events WHERE case_id = ? AND event = 'video_returned'",
            (case_id,),
        ).fetchone()[0]
        active = conn.execute(
            f"SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND kind = 'handback' AND status IN {_ACTIVE}",
            (case_id,),
        ).fetchone()
    ready = [row for row, reason in reasons if reason is None]
    held: dict[str, int] = {}
    for _row, reason in reasons:
        if reason not in (None, "prepared"):
            held[reason] = held.get(reason, 0) + 1
    waiting = 0
    for row, reason in reasons:
        if reason == "prepared":
            files = cases._decode_json(row["handback_files"], None)
            if isinstance(files, dict) and os.path.lexists(IMPORT_DIR / str(files.get("media"))):
                waiting += 1
    version: str | None = None
    import_running: bool | None = None
    try:
        version = ta_api.get_version()[1]
        import_running = ta_api.manual_import_running()
    except Exception:  # noqa: BLE001 — a status page must load without TubeArchivist
        pass
    return {
        "case_id": case_id,
        "ready": len(ready),
        "ready_bytes": sum(int(row["size_bytes"]) for row in ready),
        "prepared": sum(1 for _row, reason in reasons if reason == "prepared"),
        # Prepared videos whose copy is still in the import folder, so
        # TubeArchivist's import has not taken them yet.
        "prepared_still_in_folder": waiting,
        # Prepared videos whose copy is gone: TubeArchivist has taken them. A
        # scan finishes the handover; until then they still sit in the case.
        "prepared_taken": sum(1 for _row, reason in reasons if reason == "prepared") - waiting,
        "returned": int(returned),
        "held": [
            {"reason": key, "videos": total, "message": _REASONS[key]}
            for key, total in sorted(held.items(), key=lambda item: -item[1])
        ],
        "import_folder": str(IMPORT_DIR),
        "free_bytes": _free_bytes(),
        "tubearchivist_version": version,
        # ``None`` when TubeArchivist could not be asked.
        "tubearchivist_import_running": import_running,
        "job": cases._job_row(active) if active is not None else None,
    }


def start(
    case_id: str,
    actor: str | None = None,
    background: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """Queue copying ready videos into TubeArchivist's import folder.

    ``limit`` sends only the first few, smallest first: a way to see one
    video through TubeArchivist's import before trusting it with the rest.
    """
    if limit is not None and (type(limit) is not int or limit < 1):
        raise cases.RecoveredChannelError("limit must be a whole number of at least 1")
    cases._recover_orphaned_jobs()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = cases._require_case(conn, case_id)
        if cases._active_job(conn, case_id) or cases._active_reference_repair(conn, case_id):
            raise cases.RecoveredChannelError("This case already has an active job", 409)
        rows = conn.execute(
            "SELECT * FROM recovered_channel_items WHERE case_id = ? ORDER BY video_id",
            (case_id,),
        ).fetchall()
        ready = [row for row in rows if _reason(conn, case, row) is None]
        if not ready:
            raise cases.RecoveredChannelError("No video is ready to send to TubeArchivist", 409)
        if limit is not None:
            ready = sorted(ready, key=lambda row: int(row["size_bytes"]))[:limit]
        needed = sum(int(row["size_bytes"]) for row in ready)
        free = _free_bytes()
        if free is not None and free < needed + _SPACE_MARGIN:
            raise cases.RecoveredChannelError(
                "The import folder does not have room for the copies: "
                f"{needed // (1024 * 1024)} MB needed, {free // (1024 * 1024)} MB free.",
                409,
            )
        job_id = secrets.token_hex(12)
        payload = {
            "scope": "handback",
            "resume_status": case["status"],
            "item_ids": [row["item_id"] for row in ready],
        }
        conn.execute(
            "INSERT INTO recovered_channel_jobs (job_id, case_id, kind, status, total, payload_json) "
            "VALUES (?, ?, 'handback', 'queued', ?, ?)",
            (job_id, case_id, len(ready), cases._json(payload)),
        )
        cases._event(
            conn, case_id, "handback_started", actor=actor,
            details={"job_id": job_id, "videos": len(ready), "bytes": needed},
        )
        conn.commit()
    if background:
        cases._launch(job_id, run_job, kind="handback")
    else:
        try:
            run_job(job_id)
        except Exception as exc:  # noqa: BLE001 — same boundary as the worker thread
            cases._persist_worker_failure(job_id, exc)
    return cases.get_job(case_id, job_id)


def _copy_verified(source: Path, expected_sha256: str, job_id: str) -> Path:
    """Copy ``source`` into the import folder under a hidden name and prove it.

    TubeArchivist will put this copy over the original, so a copy that differs
    by one byte must never be published. The scanner ignores dot-names, so a
    half-written file is invisible to it.
    """
    fd, temp_name = tempfile.mkstemp(dir=IMPORT_DIR, prefix=".stage-", suffix=".tmp")
    temp = Path(temp_name)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            copied = 0
            while chunk := src.read(_COPY_CHUNK):
                out.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
                if copied % (16 * _COPY_CHUNK) == 0 and cases._job_cancel_requested(job_id):
                    raise _Cancelled()
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != expected_sha256:
            raise OSError("The copy does not match the checked file; nothing was sent")
        os.chmod(temp, 0o644)
        return temp
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _write_metadata(case: sqlite3.Row, row: sqlite3.Row) -> Path:
    """Write the ``.info.json`` TubeArchivist falls back on when YouTube has nothing.

    ``id``, ``channel_id``, ``title``, ``thumbnail``, ``upload_date`` and
    ``uploader`` are read without a default by TubeArchivist 0.5.x; a missing
    one ends its whole import run, so all six are always present.
    """
    video_id = row["video_id"]
    payload = {
        "id": video_id,
        "title": row["manual_title"],
        "upload_date": str(row["manual_published"]).replace("-", ""),
        "channel_id": case["source_channel_id"],
        "uploader": case["target_channel_name"],
        "channel": case["target_channel_name"],
        "thumbnail": None,
        "description": (
            "Restored by TubeSorter. YouTube no longer has this video, so the title and "
            "date come from TubeSorter's records and the original description is lost."
        ),
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        "categories": [],
        "tags": [],
    }
    fd, temp_name = tempfile.mkstemp(dir=IMPORT_DIR, prefix=".metadata-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return Path(temp_name)


def _grab_thumbnail(source: Path) -> Path | None:
    """One frame of the video as a JPEG, or ``None``; the import works without it.

    TubeArchivist never takes a frame itself: an offline import without a
    picture beside it gets the grey placeholder.
    """
    fd, temp_name = tempfile.mkstemp(dir=IMPORT_DIR, prefix=".thumb-", suffix=".tmp")
    os.close(fd)
    temp = Path(temp_name)
    for seek in ("8", "0"):
        try:
            subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", seek, "-i", str(source), "-frames:v", "1",
                    "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", "-f", "mjpeg", str(temp),
                ],
                check=False, capture_output=True, timeout=_THUMBNAIL_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            break
        try:
            if temp.stat().st_size > 0:
                os.chmod(temp, 0o644)
                return temp
        except OSError:
            break
    temp.unlink(missing_ok=True)
    return None


def _thumbnail_for(video_id: str, source: Path) -> Path | None:
    """The picture to send with a video: its original one if saved, else a frame."""
    saved = thumbnails.saved_thumbnail(video_id)
    if saved is not None:
        fd, temp_name = tempfile.mkstemp(dir=IMPORT_DIR, prefix=".thumb-", suffix=".tmp")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as out, saved.open("rb") as picture:
                shutil.copyfileobj(picture, out)
            os.chmod(temp, 0o644)
            return temp
        except OSError:
            temp.unlink(missing_ok=True)
    return _grab_thumbnail(source)


def _prepare_one(case: sqlite3.Row, row: sqlite3.Row, job_id: str) -> dict[str, Any] | None:
    """Stage one video. Returns the staged file names, or ``None`` when
    TubeArchivist already lists the video and nothing needs copying."""
    video_id = row["video_id"]
    if _VIDEO_ID_RE.fullmatch(video_id) is None:
        raise OSError("Not an exact video ID")
    if ta_api.get_video(video_id) is not None:
        return None
    names = _staged_names(video_id)
    for name in names.values():
        if os.path.lexists(IMPORT_DIR / name):
            raise OSError(f"{name} is already in the import folder")
    source = Path(row["source_path"])
    free = _free_bytes()
    if free is not None and free < int(row["size_bytes"]) + _SPACE_MARGIN:
        raise OSError("The import folder is out of room")
    temps: list[Path] = []
    published: list[Path] = []
    try:
        media = _copy_verified(source, row["sha256"], job_id)
        temps.append(media)
        metadata = _write_metadata(case, row)
        temps.append(metadata)
        thumbnail = _thumbnail_for(video_id, source)
        if thumbnail is not None:
            temps.append(thumbnail)
        # The media file goes last, so the three appear as late and as close
        # together as possible: TubeArchivist's import stops at a picture or
        # metadata file that has no video beside it.
        for temp, key in ((thumbnail, "thumbnail"), (metadata, "metadata"), (media, "media")):
            if temp is None:
                continue
            os.replace(temp, IMPORT_DIR / names[key])
            published.append(IMPORT_DIR / names[key])
    except BaseException:
        # Remove only what this call created; a file that was already in the
        # folder is someone else's.
        for path in (*temps, *published):
            path.unlink(missing_ok=True)
        raise
    return {
        "media": names["media"],
        "metadata": names["metadata"],
        "thumbnail": names["thumbnail"] if thumbnail is not None else None,
        "size_bytes": int(row["size_bytes"]),
    }


def run_job(job_id: str) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE job_id = ? AND kind = 'handback'",
            (job_id,),
        ).fetchone()
        if job is None:
            raise cases.RecoveredChannelError("Job not found", 404)
        if job["status"] == "cancelling":
            cases._terminalize_prestart_cancel(conn, job)
            conn.commit()
            return
        if job["status"] != "queued":
            return
        payload = cases._decode_json(job["payload_json"], {})
        item_ids = payload.get("item_ids") if isinstance(payload, dict) else []
        case_id = job["case_id"]
        conn.execute(
            "UPDATE recovered_channel_jobs SET status = 'running', started_at = ? WHERE job_id = ?",
            (cases._now(), job_id),
        )
        conn.commit()

    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    done = failed = 0
    cancelled = False
    stopped: str | None = None
    for position, item_id in enumerate(item_ids or [], start=1):
        if cases._job_cancel_requested(job_id):
            cancelled = True
            break
        with get_db() as conn:
            case = cases._require_case(conn, case_id)
            row = conn.execute(
                "SELECT * FROM recovered_channel_items WHERE case_id = ? AND item_id = ?",
                (case_id, item_id),
            ).fetchone()
            reason = _reason(conn, case, row) if row is not None else "changed"
        error: str | None = None
        files: dict[str, Any] | None = None
        if reason is not None:
            error = _REASONS.get(reason, "No longer ready")
        else:
            try:
                files = _prepare_one(case, row, job_id)
            except _Cancelled:
                cancelled = True
                break
            except ta_api.TaApiError as exc:
                # Without TubeArchivist's answer a video it already has could
                # be imported twice. Stop instead of guessing.
                stopped = f"TubeArchivist could not be asked: {exc}"
                break
            except (OSError, subprocess.SubprocessError) as exc:
                error = str(exc)
        with get_db() as conn:
            if error is None:
                conn.execute(
                    "UPDATE recovered_channel_items SET handback_status = ?, handback_at = ?, "
                    "handback_files = ?, handback_error = NULL, updated_at = CURRENT_TIMESTAMP "
                    "WHERE item_id = ?",
                    (PREPARED, cases._now(), cases._json(files) if files else None, item_id),
                )
                cases._event(
                    conn, case_id, "video_prepared_for_tubearchivist", item_id=item_id,
                    details={"video_id": row["video_id"], "files": files},
                )
                done += 1
            else:
                conn.execute(
                    "UPDATE recovered_channel_items SET handback_error = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                    (error, item_id),
                )
                failed += 1
            conn.execute(
                "UPDATE recovered_channel_jobs SET current = ?, success_count = ?, fail_count = ? "
                "WHERE job_id = ?",
                (position, done, failed, job_id),
            )
            conn.commit()

    final = "cancelled" if cancelled else "failed" if stopped else "partial" if failed else "completed"
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE recovered_channel_jobs SET status = ?, success_count = ?, fail_count = ?, "
            "completed_at = ?, error = ? WHERE job_id = ? AND status IN ('running', 'cancelling')",
            (
                final, done, failed, cases._now(),
                stopped or (f"{failed} video(s) could not be prepared" if failed else None),
                job_id,
            ),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        cases._settle_case_after_job(conn, case_id, job_id)
        cases._event(
            conn, case_id, "handback_finished",
            details={"job_id": job_id, "status": final, "prepared": done, "failed": failed},
        )
        conn.commit()
    log(f"📦 [SEND BACK] {done} video(s) placed in TubeArchivist's import folder, {failed} not.")


def start_import(case_id: str, actor: str | None = None) -> dict[str, Any]:
    """Ask TubeArchivist to run its manual import now.

    Refused while any copy is still being written: the import stops at a
    metadata file whose video has not arrived yet.
    """
    with get_db() as conn:
        cases._require_case(conn, case_id)
        copying = conn.execute(
            f"SELECT 1 FROM recovered_channel_jobs WHERE kind = 'handback' AND status IN {_ACTIVE} LIMIT 1"
        ).fetchone()
    if copying is not None:
        raise cases.RecoveredChannelError(
            "Videos are still being copied into the import folder. Wait for that to finish.", 409
        )
    if status(case_id)["prepared_still_in_folder"] == 0:
        raise cases.RecoveredChannelError(
            "Nothing of this investigation is waiting in the import folder", 409
        )
    try:
        if ta_api.manual_import_running():
            return {"started": False, "already_running": True, "task_id": None}
        task_id = ta_api.start_manual_import()
    except ta_api.TaApiError as exc:
        raise cases.RecoveredChannelError(f"TubeArchivist's import was not started: {exc}", 502) from exc
    with get_db() as conn:
        cases._event(
            conn, case_id, "tubearchivist_import_started", actor=actor, details={"task_id": task_id}
        )
        conn.commit()
    log("📦 [SEND BACK] Asked TubeArchivist to run its manual import.")
    return {"started": True, "already_running": False, "task_id": task_id}


def close_emptied_case(case_id: str, actor: str | None = None) -> dict[str, Any]:
    """Close an investigation whose every video went back to TubeArchivist.

    Nothing of it is left to manage, so the case is removed and the channel
    stops being marked as recovered: it is an ordinary TubeArchivist channel
    again and keeps the folder it has. The case's history stays in the event
    log. An investigation that still holds a video is never closed this way.
    """
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = cases._require_case(conn, case_id)
        held = conn.execute(
            "SELECT COUNT(*) FROM recovered_channel_items WHERE case_id = ?", (case_id,)
        ).fetchone()[0]
        if held:
            raise cases.RecoveredChannelError(
                f"This investigation still holds {held} video(s) and cannot be closed", 409
            )
        returned = conn.execute(
            "SELECT COUNT(*) FROM recovered_channel_events WHERE case_id = ? AND event = 'video_returned'",
            (case_id,),
        ).fetchone()[0]
        if not returned:
            raise cases.RecoveredChannelError(
                "Only an investigation whose videos went back to TubeArchivist can be closed", 409
            )
        if cases._active_job(conn, case_id) or cases._active_reference_repair(conn, case_id):
            raise cases.RecoveredChannelError("Wait for the active job first", 409)
        channel_id = case["source_channel_id"]
        cases._event(
            conn, case_id, "case_closed", actor=actor,
            details={
                "source_channel_id": channel_id,
                "target_component": case["target_component"],
                "videos_returned": int(returned),
            },
        )
        conn.execute("DELETE FROM recovered_channel_jobs WHERE case_id = ?", (case_id,))
        conn.execute("DELETE FROM recovered_channel_attach_plans WHERE channel_id = ?", (channel_id,))
        conn.execute("DELETE FROM recovered_channel_cases WHERE case_id = ?", (case_id,))
        conn.execute(
            "UPDATE channel_identities SET provenance = 'normal', revision = revision + 1, "
            "updated_at = CURRENT_TIMESTAMP WHERE channel_id = ? AND provenance = 'recovered'",
            (channel_id,),
        )
        conn.commit()
    log(f"📦 [SEND BACK] Closed the emptied investigation of {channel_id}; it is an ordinary channel again.")
    return {"closed": True, "source_channel_id": channel_id, "videos_returned": int(returned)}


def withdraw(case_id: str, actor: str | None = None) -> dict[str, Any]:
    """Take prepared copies back out of the import folder.

    Only files TubeSorter put there, still the size it wrote, are removed. A
    video whose copy is gone has been taken by TubeArchivist and stays
    prepared, so the next scan can hand it over.
    """
    removed = taken = 0
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cases._require_case(conn, case_id)
        if cases._active_job(conn, case_id):
            raise cases.RecoveredChannelError("Wait for the active job first", 409)
        rows = conn.execute(
            "SELECT * FROM recovered_channel_items WHERE case_id = ? AND handback_status = ?",
            (case_id, PREPARED),
        ).fetchall()
        for row in rows:
            files = cases._decode_json(row["handback_files"], None)
            names = _staged_names(row["video_id"])
            if not isinstance(files, dict) or files.get("media") != names["media"]:
                taken += 1
                continue
            media = IMPORT_DIR / names["media"]
            try:
                state = os.lstat(media)
            except OSError:
                taken += 1
                continue
            if not stat.S_ISREG(state.st_mode) or state.st_size != files.get("size_bytes"):
                taken += 1
                continue
            for key in ("media", "metadata", "thumbnail"):
                if key == "thumbnail" and not files.get("thumbnail"):
                    continue
                (IMPORT_DIR / names[key]).unlink(missing_ok=True)
            conn.execute(
                "UPDATE recovered_channel_items SET handback_status = NULL, handback_at = NULL, "
                "handback_files = NULL, updated_at = CURRENT_TIMESTAMP WHERE item_id = ?",
                (row["item_id"],),
            )
            cases._event(
                conn, case_id, "video_withdrawn_from_tubearchivist", actor=actor,
                item_id=row["item_id"], details={"video_id": row["video_id"]},
            )
            removed += 1
        conn.commit()
    return {"withdrawn": removed, "already_taken": taken}


def release_returned(video_map: dict[str, dict]) -> int:
    """Let go of prepared videos that TubeArchivist now lists.

    Called by the scan with TubeArchivist's full list, before it reads the
    records. The video's record becomes an ordinary ``linked`` one that still
    names the old link, so this same scan links the video in the normal
    layout and then retires the old link, exactly as it does when a title
    changes. The item leaves the investigation; its history stays in the
    case's events.
    """
    released = 0
    with get_db() as conn:
        rows = conn.execute(
            "SELECT item_id, case_id, video_id, organized_path FROM recovered_channel_items "
            "WHERE handback_status = ?",
            (PREPARED,),
        ).fetchall()
        for row in rows:
            meta = video_map.get(row["video_id"])
            if not isinstance(meta, dict):
                continue
            conn.execute(
                "UPDATE videos SET status = 'linked', last_updated = CURRENT_TIMESTAMP "
                "WHERE video_id = ? AND status = 'recovered'",
                (row["video_id"],),
            )
            conn.execute(
                "DELETE FROM recovered_channel_items WHERE item_id = ?", (row["item_id"],)
            )
            cases._event(
                conn, row["case_id"], "video_returned",
                details={
                    "video_id": row["video_id"],
                    "title": meta.get("title"),
                    "former_link": row["organized_path"],
                },
            )
            released += 1
        conn.commit()
    if released:
        log(f"📦 [SEND BACK] TubeArchivist now lists {released} video(s); they left their investigations.")
    return released
