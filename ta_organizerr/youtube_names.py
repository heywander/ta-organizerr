"""Ask YouTube for the title and date of lost videos it still has.

A video TubeArchivist has forgotten may still be on YouTube, public or
unlisted. Then YouTube has the real title and upload date, which beats any
name read from a folder or an archived page. This asks once per video with
yt-dlp, the tool TubeArchivist itself uses, and stores what comes back as a
suggestion like every other source of names.

What YouTube says about a video is kept, so one that is private or removed
is not asked about again. A refusal that is about this server rather than the
video ("confirm you're not a bot", too many requests) stops the run without
marking anything as gone.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import subprocess
import time
from typing import Any

from . import recovered_channels as cases
from . import wayback
from .db import get_db
from .logging_util import log
from .utils import NAME_FROM_FOLDER_NOTE, is_valid_youtube_id

_TIMEOUT = 90
_PAUSE_SECONDS = 1.5
_ACTIVE = "('queued', 'running', 'cancelling')"
# Phrases yt-dlp reports, lowercased, and what they mean for the video.
_BLOCKED = ("not a bot", "http error 429", "too many requests", "rate-limit", "rate limit")
_PRIVATE = ("private video", "members-only", "join this channel")
_GONE = (
    "video unavailable", "this video is unavailable", "has been removed", "been terminated",
    "no longer available", "does not exist", "account associated with this video",
)
_RESTRICTED = ("confirm your age", "age-restricted", "sign in to")
STATE_WORDS = {
    "found": "found on YouTube",
    "private": "private on YouTube",
    "gone": "removed from YouTube",
    "restricted": "on YouTube but only for signed-in viewers",
    "error": "could not be asked",
}


def ask(video_id: str) -> dict[str, Any]:
    """Ask YouTube about one video. Never raises for an answer from YouTube."""
    if not is_valid_youtube_id(video_id):
        return {"state": "error", "detail": "Not a video ID"}
    command = [
        "yt-dlp", "--no-update", "--skip-download", "--no-warnings", "--no-playlist",
        "--dump-json", "--", f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return {"state": "error", "detail": "YouTube did not answer in time"}
    except OSError as exc:
        return {"state": "error", "detail": f"yt-dlp could not be run: {exc}"}
    if result.returncode == 0 and result.stdout.strip():
        try:
            data = json.loads(result.stdout.strip().splitlines()[-1])
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("title"), str) and data["title"].strip():
            day = data.get("upload_date")
            published = (
                f"{day[:4]}-{day[4:6]}-{day[6:8]}"
                if isinstance(day, str) and len(day) == 8 and day.isdigit()
                else None
            )
            return {
                "state": "found",
                "title": data["title"].strip(),
                "published": published,
                "channel_id": data.get("channel_id"),
                "detail": str(data.get("availability") or "public"),
            }
    message = (result.stderr or "").strip().splitlines()[-1:] or ["yt-dlp gave no answer"]
    detail = message[0][:300]
    lowered = (result.stderr or "").lower()
    for state, phrases in (
        ("blocked", _BLOCKED), ("private", _PRIVATE), ("gone", _GONE), ("restricted", _RESTRICTED)
    ):
        if any(phrase in lowered for phrase in phrases):
            return {"state": state, "detail": detail}
    return {"state": "error", "detail": detail}


def _wanted(conn: sqlite3.Connection, case: sqlite3.Row, *, again: bool) -> list[sqlite3.Row]:
    """Videos of the case that have no name a person or a real source gave them."""
    rows = conn.execute(
        """
        SELECT i.item_id, i.video_id, c.state AS asked, w.kind AS suggestion_kind
        FROM recovered_channel_items AS i
        LEFT JOIN youtube_name_checks AS c
          ON c.channel_id = ? AND c.video_id = i.video_id
        LEFT JOIN wayback_video_names AS w
          ON w.channel_id = ? AND w.video_id = i.video_id
        WHERE i.case_id = ?
          AND (i.manual_title IS NULL OR i.manual_title = '' OR i.metadata_notes = ?)
          AND i.handback_status IS NULL
        ORDER BY i.video_id
        """,
        (case["source_channel_id"], case["source_channel_id"], case["case_id"], NAME_FROM_FOLDER_NOTE),
    ).fetchall()
    return [
        row for row in rows
        if row["suggestion_kind"] != "youtube"
        and (again or row["asked"] not in {"found", "private", "gone"})
    ]


def status(case_id: str) -> dict[str, Any]:
    with get_db() as conn:
        case = cases._require_case(conn, case_id)
        answers = conn.execute(
            """
            SELECT c.state, COUNT(*) AS total FROM youtube_name_checks AS c
            JOIN recovered_channel_items AS i ON i.video_id = c.video_id
            WHERE i.case_id = ? AND c.channel_id = ? GROUP BY c.state
            """,
            (case_id, case["source_channel_id"]),
        ).fetchall()
        to_ask = len(_wanted(conn, case, again=False))
        active = conn.execute(
            f"SELECT * FROM recovered_channel_jobs WHERE case_id = ? AND kind = 'names' AND status IN {_ACTIVE}",
            (case_id,),
        ).fetchone()
        last = conn.execute(
            "SELECT status, error, completed_at FROM recovered_channel_jobs "
            "WHERE case_id = ? AND kind = 'names' ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (case_id,),
        ).fetchone()
    return {
        "case_id": case_id,
        "to_ask": to_ask,
        "answers": {row["state"]: int(row["total"]) for row in answers},
        "job": cases._job_row(active) if active is not None else None,
        "last_run": dict(last) if last is not None else None,
    }


def start(
    case_id: str, actor: str | None = None, background: bool = True, again: bool = False
) -> dict[str, Any]:
    cases._recover_orphaned_jobs()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        case = cases._require_case(conn, case_id)
        if cases._active_job(conn, case_id) or cases._active_reference_repair(conn, case_id):
            raise cases.RecoveredChannelError("This case already has an active job", 409)
        rows = _wanted(conn, case, again=again)
        if not rows:
            raise cases.RecoveredChannelError(
                "YouTube has already been asked about every video that still needs a name", 409
            )
        job_id = secrets.token_hex(12)
        payload = {
            "scope": "youtube_names",
            "resume_status": case["status"],
            "item_ids": [row["item_id"] for row in rows],
        }
        conn.execute(
            "INSERT INTO recovered_channel_jobs (job_id, case_id, kind, status, total, payload_json) "
            "VALUES (?, ?, 'names', 'queued', ?, ?)",
            (job_id, case_id, len(rows), cases._json(payload)),
        )
        cases._event(
            conn, case_id, "youtube_lookup_started", actor=actor,
            details={"job_id": job_id, "videos": len(rows)},
        )
        conn.commit()
    if background:
        cases._launch(job_id, run_job, kind="names")
    else:
        try:
            run_job(job_id)
        except Exception as exc:  # noqa: BLE001 — same boundary as the worker thread
            cases._persist_worker_failure(job_id, exc)
    return cases.get_job(case_id, job_id)


def _remember(conn: sqlite3.Connection, channel_id: str, video_id: str, answer: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO youtube_name_checks (channel_id, video_id, state, detail, checked_at) "
        "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(channel_id, video_id) DO UPDATE SET "
        "state = excluded.state, detail = excluded.detail, checked_at = CURRENT_TIMESTAMP",
        (channel_id, video_id, answer["state"], answer.get("detail")),
    )
    if answer["state"] != "found":
        return
    source = f"https://www.youtube.com/watch?v={video_id}"
    published = answer.get("published")
    conn.execute(
        """
        INSERT INTO wayback_video_names
            (channel_id, video_id, title, published, published_precision,
             title_source_url, date_source_url, kind, source_label)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'youtube', NULL)
        ON CONFLICT(channel_id, video_id) DO UPDATE SET
            title = excluded.title,
            published = COALESCE(excluded.published, wayback_video_names.published),
            published_precision = COALESCE(excluded.published_precision,
                                           wayback_video_names.published_precision),
            title_source_url = excluded.title_source_url,
            date_source_url = COALESCE(excluded.date_source_url, wayback_video_names.date_source_url),
            title_capture = NULL, kind = 'youtube', source_label = NULL
        """,
        (
            channel_id, video_id, answer["title"], published, "exact" if published else None,
            source, source if published else None,
        ),
    )


def run_job(job_id: str) -> None:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT * FROM recovered_channel_jobs WHERE job_id = ? AND kind = 'names'", (job_id,)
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
        channel_id = cases._require_case(conn, case_id)["source_channel_id"]
        conn.execute(
            "UPDATE recovered_channel_jobs SET status = 'running', started_at = ? WHERE job_id = ?",
            (cases._now(), job_id),
        )
        conn.commit()

    found = other = 0
    cancelled = False
    blocked: str | None = None
    for position, item_id in enumerate(item_ids or [], start=1):
        if cases._job_cancel_requested(job_id):
            cancelled = True
            break
        with get_db() as conn:
            row = conn.execute(
                "SELECT video_id FROM recovered_channel_items WHERE case_id = ? AND item_id = ?",
                (case_id, item_id),
            ).fetchone()
        if row is not None:
            answer = ask(row["video_id"])
            if answer["state"] == "blocked":
                blocked = (
                    "YouTube turned this server away: " + str(answer.get("detail") or "")
                    + " Nothing was marked as gone. Try again later."
                )
                break
            with get_db() as conn:
                _remember(conn, channel_id, row["video_id"], answer)
                conn.commit()
            if answer["state"] == "found":
                found += 1
            else:
                other += 1
        with get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_jobs SET current = ?, success_count = ?, fail_count = ? "
                "WHERE job_id = ?",
                (position, found, other, job_id),
            )
            conn.commit()
        if position < len(item_ids):
            time.sleep(_PAUSE_SECONDS)

    final = "cancelled" if cancelled else "failed" if blocked else "completed"
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE recovered_channel_jobs SET status = ?, success_count = ?, fail_count = ?, "
            "completed_at = ?, error = ? WHERE job_id = ? AND status IN ('running', 'cancelling')",
            (final, found, other, cases._now(), blocked, job_id),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return
        cases._settle_case_after_job(conn, case_id, job_id)
        cases._event(
            conn, case_id, "youtube_lookup_finished",
            details={"job_id": job_id, "status": final, "found": found, "not_found": other},
        )
        conn.commit()
    log(f"🔎 [YOUTUBE NAMES] {channel_id}: {found} found, {other} not available.")
