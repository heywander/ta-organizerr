"""Channel watch: notice when a channel is gone from YouTube, and say so.

Online availability records what YouTube answers for a channel, and a folder
can be labelled ``[Terminated]`` or ``[Deleted]`` once two matching explicit
answers lie at least 24 hours apart. Until now every one of those checks had
to be started by hand. This module does the waiting:

* **Follow-up.** When a channel reads terminated or deleted, the second check
  is run automatically once the 24 hours have passed, and again later if that
  check came back unclear.
* **Routine recheck.** Every channel is rechecked every
  ``CHANNEL_WATCH_RECHECK_DAYS`` days, slowly, one at a time.
* **Alerts.** When the evidence is complete, one alert says the channel is
  gone. If a labelled channel is reachable again, one alert says it is back.
* **Labelling (opt-in).** With automatic labelling on, a confirmed channel's
  folder is renamed through the ordinary guarded plan, and only when that plan
  has no blockers. Off, the alert asks for a review instead.

Nothing here decides what a YouTube answer means or how a folder is renamed;
it only starts the existing check and applies the existing plan. It is ticked
by the source-health coordinator, so it runs in exactly one thread.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from . import availability, availability_designation
from .config import (
    CHANNEL_WATCH_AUTO_LABEL,
    CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT,
    CHANNEL_WATCH_ENABLED,
    CHANNEL_WATCH_RECHECK_DAYS,
)
from .db import get_db
from .logging_util import log


AUTO_ACTOR = "automatic"
_CHECK_ACTOR = "channel-watch"
_KEY_AUTO_LABEL = "channel_watch.auto_label"

_TICK_SPACING = timedelta(seconds=60)
# At most one routine recheck is started in this long; follow-ups are not held
# back, because each one is the single check a waiting channel needs.
_ROUTINE_SPACING = timedelta(minutes=10)
# After a follow-up that did not give an explicit answer, ask again this late.
_RETRY_AFTER_UNCLEAR = timedelta(hours=12)
# YouTube asked us to slow down: start nothing for this long.
_RATE_LIMIT_PAUSE = timedelta(hours=6)
# A channel whose plan was blocked is looked at again this late.
_LABEL_RETRY = timedelta(hours=24)
_UNCLEAR_STATES = {"transient_failure", "unavailable_unknown", "restricted"}

_next_tick_at: datetime | None = None
_next_routine_at: datetime | None = None
_paused_until: datetime | None = None
_last_started: str | None = None


def reset_runtime_for_tests() -> None:
    global _next_tick_at, _next_routine_at, _paused_until, _last_started
    _next_tick_at = _next_routine_at = _paused_until = None
    _last_started = None


def _ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return availability._parse_time(str(value))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def auto_label_enabled() -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT value FROM app_config WHERE key = ?", (_KEY_AUTO_LABEL,)
        ).fetchone()
    if row is None or row["value"] is None:
        return CHANNEL_WATCH_AUTO_LABEL
    return row["value"] == "1"


def set_auto_label(enabled: bool, actor: str | None) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO app_config (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_KEY_AUTO_LABEL, "1" if enabled else "0"),
        )
        conn.commit()
    log(
        f"📡 [CHANNEL WATCH] Automatic folder labelling turned "
        f"{'on' if enabled else 'off'} by {actor or 'an administrator'}."
    )
    return get_settings()


def get_settings() -> dict[str, Any]:
    return {
        "enabled": CHANNEL_WATCH_ENABLED,
        "recheck_days": CHANNEL_WATCH_RECHECK_DAYS,
        "auto_label": auto_label_enabled(),
        "auto_label_daily_limit": CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT,
    }


# --------------------------------------------------------------------------
# What is known about each channel
# --------------------------------------------------------------------------

def _channels(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every known channel with its evidence summary and watch notes."""
    observations: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(
        """
        SELECT observation_id, job_id, subject_id, channel_id, normalized_state,
               reason_code, provider, raw_reason, evidence_json, observed_at
        FROM availability_observations
        WHERE subject_type = 'channel'
          AND normalized_state IN (
              'terminated_explicit', 'deleted_explicit', 'accessible',
              'conflicting_evidence'
          )
        ORDER BY channel_id, observed_at, observation_id
        """
    ):
        observations.setdefault(row["channel_id"], []).append(row)
    notes = {
        row["channel_id"]: row
        for row in conn.execute("SELECT * FROM channel_watch_state")
    }
    channels = []
    for row in conn.execute("SELECT * FROM channel_identities ORDER BY channel_id"):
        channel_id = row["channel_id"]
        eligibility = availability._gone_eligibility_from_rows(
            row["current_state"],
            row["current_reason_code"],
            observations.get(channel_id, []),
            requested_channel_id=channel_id,
            now=now,
        )
        channels.append({
            "channel_id": channel_id,
            "name": row["display_name"] or channel_id,
            "designation": row["designation"],
            "state": row["current_state"],
            "reason": row["current_reason_code"],
            "state_at": _parse(row["current_state_at"]),
            "eligibility": eligibility,
            "note": notes.get(channel_id),
        })
    return channels


def _note(conn: sqlite3.Connection, channel_id: str, **fields: Any) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO channel_watch_state (channel_id) VALUES (?)",
        (channel_id,),
    )
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(
        f"UPDATE channel_watch_state SET {assignments} WHERE channel_id = ?",
        (*fields.values(), channel_id),
    )


def _emit(conn: sqlite3.Connection, kind: str, details: dict[str, Any], now: datetime) -> None:
    """Queue an alert in the shared outbox the source-health worker delivers."""
    conn.execute(
        "INSERT INTO source_health_events (video_id, kind, details_json, created_at) "
        "VALUES (NULL, ?, ?, ?)",
        (kind, json.dumps(details, ensure_ascii=True), _ts(now)),
    )


def _label_word(designation: str) -> str:
    return "deleted" if designation == "deleted" else "terminated"


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

def _announce(now: datetime) -> int:
    """Say once that a channel is confirmed gone, or that a labelled one is back."""
    sent = 0
    with get_db() as conn:
        for channel in _channels(conn, now):
            note = channel["note"]
            announced = note["announced"] if note is not None else None
            labelled = channel["designation"] in availability.DESIGNATION_STATES
            if labelled:
                # A labelled channel that answers again deserves a look.
                key = "back" if channel["state"] == "accessible" else announced
            elif channel["eligibility"]["eligible"]:
                key = f"gone:{channel['eligibility']['designation']}"
            else:
                key = None
            if key == announced:
                continue
            if key is None:
                _note(conn, channel["channel_id"], announced=None, announced_at=None)
                continue
            if key == "back":
                _emit(conn, "channel_back", {
                    "channel": channel["name"],
                    "channel_id": channel["channel_id"],
                    "designation": channel["designation"],
                }, now)
                log(
                    f"📡 [CHANNEL WATCH] {channel['name']} ({channel['channel_id']}) is "
                    f"reachable again but its folder is labelled {channel['designation']}."
                )
            else:
                kind = channel["eligibility"]["designation"]
                _emit(conn, "channel_gone", {
                    "channel": channel["name"],
                    "channel_id": channel["channel_id"],
                    "designation": kind,
                    "auto_label": auto_label_enabled(),
                }, now)
                log(
                    f"📡 [CHANNEL WATCH] {channel['name']} ({channel['channel_id']}) is "
                    f"confirmed {_label_word(kind)}: two matching answers a day apart."
                )
            _note(conn, channel["channel_id"], announced=key, announced_at=_ts(now))
            sent += 1
        conn.commit()
    return sent


# --------------------------------------------------------------------------
# Automatic labelling (opt-in)
# --------------------------------------------------------------------------

def _labels_applied_since(conn: sqlite3.Connection, since: datetime) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM availability_designation_events "
        "WHERE actor = ? AND event LIKE 'channel_designated_%' AND created_at >= ?",
        (AUTO_ACTOR, since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchone()[0])


def _removed_after(conn: sqlite3.Connection, channel_id: str, qualified_at: datetime | None) -> bool:
    """An administrator took this label off after the evidence was complete.

    That is a decision about this evidence. It is not overruled automatically;
    only evidence that restarts and completes again can bring the label back.
    """
    row = conn.execute(
        "SELECT created_at FROM availability_designation_events "
        "WHERE channel_id = ? AND event = 'channel_designation_removed' "
        "ORDER BY event_id DESC LIMIT 1",
        (channel_id,),
    ).fetchone()
    if row is None:
        return False
    removed_at = _parse(row["created_at"])
    return removed_at is None or qualified_at is None or removed_at >= qualified_at


# A rename keeps broken links exactly as they are, and a channel that is gone
# often has some. That note alone does not hold up an automatic rename.
_HARMLESS_WARNINGS = {"broken_symlinks_preserved"}


def _warnings_need_a_person(warnings: list[Any]) -> bool:
    return any(
        not isinstance(item, dict) or item.get("code") not in _HARMLESS_WARNINGS
        for item in warnings
    )


def _auto_label(now: datetime) -> str | None:
    """Label one confirmed channel. Returns its ID when a folder was renamed."""
    if not auto_label_enabled() or CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT <= 0:
        return None
    with get_db() as conn:
        if _labels_applied_since(conn, now - timedelta(hours=24)) >= CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT:
            return None
        candidates = []
        for channel in _channels(conn, now):
            eligibility = channel["eligibility"]
            if channel["designation"] != "none" or not eligibility["eligible"]:
                continue
            note = channel["note"]
            attempted = _parse(note["label_attempted_at"]) if note is not None else None
            if attempted is not None and now - attempted < _LABEL_RETRY:
                continue
            if _removed_after(conn, channel["channel_id"], _parse(eligibility.get("qualified_at"))):
                continue
            candidates.append(channel)
    for channel in candidates:
        channel_id = channel["channel_id"]
        kind = channel["eligibility"]["designation"]
        problem: str | None = None
        result: dict[str, Any] | None = None
        try:
            plan = availability_designation.build_designation_plan(channel_id, kind)
            if plan["mode"] == "metadata_only":
                # No library folder exists yet (for instance a channel whose
                # name was lost and that has not been rebuilt). There is
                # nothing to rename, and its future name is not ours to fix.
                problem = "no_folder"
            elif plan["blockers"] or not plan["safe_to_apply"]:
                first = plan["blockers"][0] if plan["blockers"] else {}
                problem = str(first.get("message") or first.get("code") or "The plan is blocked")
            elif _warnings_need_a_person(plan.get("warnings") or []):
                problem = "The dry run has warnings that need a person to read them"
            else:
                result = availability_designation.apply_designation(
                    channel_id,
                    plan["plan_token"],
                    availability_designation.confirmation_phrase(channel_id, kind),
                    actor=AUTO_ACTOR,
                    designation=kind,
                )
        except availability.AvailabilityError as exc:
            problem = str(exc)
        with get_db() as conn:
            previous = channel["note"]["label_problem"] if channel["note"] is not None else None
            _note(conn, channel_id, label_attempted_at=_ts(now), label_problem=problem)
            if result is not None:
                _emit(conn, "channel_labelled", {
                    "channel": channel["name"],
                    "channel_id": channel_id,
                    "designation": kind,
                    "folder": result.get("storage_component"),
                }, now)
            elif problem not in (None, "no_folder", previous):
                _emit(conn, "channel_label_blocked", {
                    "channel": channel["name"],
                    "channel_id": channel_id,
                    "designation": kind,
                    "reason": problem,
                }, now)
            conn.commit()
        if result is not None:
            log(
                f"📡 [CHANNEL WATCH] Labelled {channel['name']} ({channel_id}) as "
                f"{_label_word(kind)} automatically."
            )
            return channel_id
    return None


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

def _next_due(now: datetime) -> tuple[str, str] | None:
    """The channel to check next and why: follow-up, retry or routine."""
    with get_db() as conn:
        channels = _channels(conn, now)
    retry: list[tuple[datetime, str]] = []
    routine: list[tuple[datetime, str]] = []
    for channel in channels:
        eligibility = channel["eligibility"]
        checked = channel["state_at"]
        if channel["designation"] == "none" and not eligibility["eligible"]:
            if (
                channel["state"] in availability.EXPLICIT_GONE_STATES
                and eligibility["status"] == "ready_for_followup"
            ):
                return channel["channel_id"], "follow-up"
            if (
                eligibility["status"] == "latest_not_explicit"
                and channel["state"] in _UNCLEAR_STATES
                and checked is not None
                and now - checked >= _RETRY_AFTER_UNCLEAR
            ):
                retry.append((checked, channel["channel_id"]))
                continue
        if CHANNEL_WATCH_RECHECK_DAYS > 0 and (
            checked is None or now - checked >= timedelta(days=CHANNEL_WATCH_RECHECK_DAYS)
        ):
            routine.append((
                checked or datetime.min.replace(tzinfo=timezone.utc),
                channel["channel_id"],
            ))
    if retry:
        return min(retry)[1], "retry"
    if routine and (_next_routine_at is None or now >= _next_routine_at):
        return min(routine)[1], "routine"
    return None


def _job_active(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM availability_jobs WHERE status IN ('queued', 'running', 'cancelling') LIMIT 1"
    ).fetchone() is not None


def _start_check(now: datetime) -> str | None:
    global _last_started, _next_routine_at, _paused_until
    with get_db() as conn:
        if _job_active(conn):
            return None
        if _last_started is not None:
            # Our last check has finished. If YouTube asked us to slow down,
            # start nothing for a while rather than work through the list.
            row = conn.execute(
                "SELECT current_reason_code FROM channel_identities WHERE channel_id = ?",
                (_last_started,),
            ).fetchone()
            _last_started = None
            if row is not None and row["current_reason_code"] == "rate_limited_or_challenged":
                _paused_until = now + _RATE_LIMIT_PAUSE
                log("📡 [CHANNEL WATCH] YouTube asked for a pause; no automatic checks for 6 hours.")
                return None
    due = _next_due(now)
    if due is None:
        return None
    channel_id, why = due
    try:
        availability.start_channel_check(channel_id, actor=_CHECK_ACTOR)
    except availability.AvailabilityError as exc:
        log(f"⚠️ [CHANNEL WATCH] Could not start the {why} check for {channel_id}: {exc}")
        return None
    _last_started = channel_id
    if why == "routine":
        _next_routine_at = now + _ROUTINE_SPACING
    else:
        log(f"📡 [CHANNEL WATCH] Started the {why} check for {channel_id}.")
    return channel_id


# --------------------------------------------------------------------------
# Coordinator
# --------------------------------------------------------------------------

def tick(now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
    """One small step. Called often; does real work about once a minute."""
    global _next_tick_at
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    outcome: dict[str, Any] = {"announced": 0, "labelled": None, "started": None}
    if not CHANNEL_WATCH_ENABLED:
        return outcome
    if not force and _next_tick_at is not None and moment < _next_tick_at:
        return outcome
    _next_tick_at = moment + _TICK_SPACING
    outcome["announced"] = _announce(moment)
    outcome["labelled"] = _auto_label(moment)
    if _paused_until is None or moment >= _paused_until:
        outcome["started"] = _start_check(moment)
    return outcome


def summary() -> dict[str, Any]:
    """Counts for the top-bar badge."""
    with get_db() as conn:
        channels = _channels(conn)
    to_review = [
        channel for channel in channels
        if channel["designation"] == "none" and channel["eligibility"]["eligible"]
    ]
    back = [
        channel for channel in channels
        if channel["designation"] in availability.DESIGNATION_STATES
        and channel["state"] == "accessible"
    ]
    return {"channels_gone": len(to_review), "channels_back": len(back)}
