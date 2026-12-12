"""A read-only account of what TubeSorter sees for one channel.

Recovery decisions depend on four things that can disagree: the files in the
channel's download folder, TubeSorter's own records, what TubeArchivist still
lists, and the links already standing in the library. When they disagree the
workflow can only say "no", which is no help in working out why.

This module reads all four and reports them side by side. It changes nothing:
no file, link or database row is written.
"""
from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import scan_status, ta_api
from .config import HIDDEN_DIR, HOST_SOURCE_BASE, IMPORT_DIR, SOURCE_DIR, TARGET_DIR
from .db import get_db
from .logging_util import log_buffer, log_lock
from .utils import (
    extract_id_from_filename,
    is_valid_youtube_id,
    is_video,
    translate_host_path,
)


_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_DATED_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}( - |_-_).+")
_SAMPLES = 5
_LOG_LINES = 80
_RECORD_STATUS_WORDS = {
    "linked": "linked in the library",
    "adopted": "kept as a real file in the library",
    "recovered": "published by a recovered investigation",
    "error": "recorded with a link error",
}
# Left by "Check for orphaned links" when a link's file could not be found. It
# is a note, not an owner, and does not keep a file out of an investigation.
_NOTE_STATUS = "missing"


class ChannelReportError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _sample(bucket: list[str], value: str) -> None:
    if len(bucket) < _SAMPLES:
        bucket.append(value)


def describe_source(root: Path, records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Sort every entry of a channel's download folder by what Recovery does with it.

    ``records`` is TubeSorter's ``videos`` table keyed by video ID. A file is
    *usable* when it is a real, non-empty video file whose name carries a
    video ID; a usable file is *free* when no record claims its ID, and only
    free files can start a new investigation. A ``missing`` record is a note
    about a link that was once broken; it claims nothing.
    """
    result: dict[str, Any] = {
        "folder": str(root),
        "state": "ok",
        "video_files": 0,
        "usable": 0,
        "free": 0,
        "broken_link_notes": 0,
        "in_records": {},
        "skipped": {"empty": 0, "link": 0, "special": 0, "no_video_id": 0, "unreadable": 0},
        "repeated_ids": 0,
        "other_files": {},
        "folders": 0,
        "linked_folders": 0,
        "samples": {},
        "video_ids": [],
    }
    try:
        root_stat = os.lstat(root)
    except FileNotFoundError:
        result["state"] = "missing"
        return result
    except OSError as exc:
        result["state"] = "unreadable"
        result["error"] = str(exc)
        return result
    if stat.S_ISLNK(root_stat.st_mode):
        # Recovery refuses a linked channel folder outright, so say where it
        # leads instead of describing files the workflow will never read.
        result["state"] = "link"
        try:
            result["points_to"] = os.readlink(root)
        except OSError:
            pass
        return result
    if not stat.S_ISDIR(root_stat.st_mode):
        result["state"] = "not_a_folder"
        return result

    samples: dict[str, list[str]] = {
        key: [] for key in ("free", "in_records", "empty", "link", "special", "no_video_id")
    }
    in_records: Counter[str] = Counter()
    other_files: Counter[str] = Counter()
    seen_ids: Counter[str] = Counter()
    try:
        for current, dirs, names in os.walk(root, followlinks=False):
            current_path = Path(current)
            real_dirs: list[str] = []
            for name in dirs:
                try:
                    mode = os.lstat(current_path / name).st_mode
                except OSError:
                    continue
                if stat.S_ISLNK(mode):
                    result["linked_folders"] += 1
                elif stat.S_ISDIR(mode):
                    real_dirs.append(name)
                    result["folders"] += 1
            dirs[:] = real_dirs
            for name in names:
                path = current_path / name
                shown = str(path.relative_to(root))
                if not is_video(path):
                    other_files[path.suffix.lower() or "(no extension)"] += 1
                    continue
                result["video_files"] += 1
                try:
                    entry = os.lstat(path)
                except OSError:
                    result["skipped"]["unreadable"] += 1
                    continue
                if stat.S_ISLNK(entry.st_mode):
                    result["skipped"]["link"] += 1
                    _sample(samples["link"], shown)
                    continue
                if not stat.S_ISREG(entry.st_mode):
                    result["skipped"]["special"] += 1
                    _sample(samples["special"], shown)
                    continue
                if entry.st_size <= 0:
                    result["skipped"]["empty"] += 1
                    _sample(samples["empty"], shown)
                    continue
                video_id = extract_id_from_filename(path.name)
                if not video_id or not is_valid_youtube_id(video_id):
                    result["skipped"]["no_video_id"] += 1
                    _sample(samples["no_video_id"], shown)
                    continue
                result["usable"] += 1
                seen_ids[video_id] += 1
                record = records.get(video_id)
                if record is not None and record.get("status") == _NOTE_STATUS:
                    result["broken_link_notes"] += 1
                    record = None
                if record is None:
                    result["free"] += 1
                    _sample(samples["free"], shown)
                else:
                    in_records[str(record.get("status") or "unknown")] += 1
                    _sample(samples["in_records"], shown)
    except OSError as exc:
        result["state"] = "unreadable"
        result["error"] = str(exc)
    result["in_records"] = dict(sorted(in_records.items()))
    result["other_files"] = dict(sorted(other_files.items()))
    result["repeated_ids"] = sum(1 for total in seen_ids.values() if total > 1)
    result["samples"] = {key: value for key, value in samples.items() if value}
    result["video_ids"] = sorted(seen_ids)
    return result


def explain_nothing_free(source: dict[str, Any]) -> str:
    """Say in plain words why a channel folder offers no file to investigate."""
    state = source.get("state")
    if state == "missing":
        return "This channel has no folder in the downloads."
    if state == "link":
        return "This channel's download folder is a link to another place, which Recovery does not follow."
    if state != "ok":
        return "This channel's download folder could not be read."
    parts: list[str] = []
    for status, total in source.get("in_records", {}).items():
        words = _RECORD_STATUS_WORDS.get(status, f"recorded as {status}")
        parts.append(f"{_plural(total, 'video is', 'videos are')} already {words}")
    skipped = source.get("skipped", {})
    if skipped.get("no_video_id"):
        parts.append(f"{_plural(skipped['no_video_id'], 'video file has', 'video files have')} no video ID in the name")
    if skipped.get("link"):
        parts.append(f"{_plural(skipped['link'], 'video file is a link', 'video files are links')} to a file elsewhere")
    if skipped.get("empty"):
        parts.append(f"{_plural(skipped['empty'], 'video file is', 'video files are')} empty")
    if skipped.get("special") or skipped.get("unreadable"):
        total = skipped.get("special", 0) + skipped.get("unreadable", 0)
        parts.append(f"{_plural(total, 'entry', 'entries')} could not be read as a file")
    if not parts:
        return "This channel's download folder holds no video files."
    return (
        "No file in this channel's download folder is free for a new investigation: "
        + "; ".join(parts)
        + "."
    )


def _records(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {
        row["video_id"]: dict(row)
        for row in conn.execute(
            "SELECT video_id, title, channel, channel_id, published, symlink, status, "
            "adopted_real, last_updated FROM videos"
        )
        if isinstance(row["video_id"], str)
    }


def _managed_folder(path: str | None) -> tuple[str, str] | None:
    if not path:
        return None
    candidate = Path(path)
    for label, base in (("target", TARGET_DIR), ("hidden", HIDDEN_DIR)):
        try:
            relative = candidate.relative_to(base)
        except ValueError:
            continue
        if relative.parts:
            return label, relative.parts[0]
    return None


def _describe_records(
    channel_id: str, records: dict[str, dict[str, Any]], source_ids: set[str]
) -> dict[str, Any]:
    notes = [
        row for video_id, row in records.items()
        if row.get("status") == _NOTE_STATUS and video_id in source_ids
    ]
    records = {
        video_id: row for video_id, row in records.items() if row.get("status") != _NOTE_STATUS
    }
    own = [row for row in records.values() if row.get("channel_id") == channel_id]
    statuses = Counter(str(row.get("status") or "unknown") for row in own)
    folders: Counter[tuple[str, str]] = Counter()
    link_missing = 0
    for row in own:
        folder = _managed_folder(row.get("symlink"))
        if folder:
            folders[folder] += 1
        if row.get("symlink") and not os.path.lexists(str(row["symlink"])):
            link_missing += 1
    elsewhere = Counter(
        str(records[video_id].get("channel_id") or "no channel ID")
        for video_id in source_ids
        if video_id in records and records[video_id].get("channel_id") != channel_id
    )
    updated = sorted(str(row["last_updated"]) for row in own if row.get("last_updated"))
    return {
        "videos": len(own),
        "by_status": dict(sorted(statuses.items())),
        "channel_names": sorted({str(row["channel"]) for row in own if row.get("channel")}),
        "folders": [
            {"root": root, "name": name, "videos": total}
            for (root, name), total in sorted(folders.items(), key=lambda item: (-item[1], item[0]))
        ],
        "recorded_links_missing_on_disk": link_missing,
        "without_a_file_in_this_folder": sum(
            1 for row in own if row["video_id"] not in source_ids
        ),
        "source_files_recorded_under_another_channel": dict(elsewhere),
        "broken_link_notes_for_files_here": len(notes),
        "broken_link_note_samples": [
            {key: row.get(key) for key in ("video_id", "title", "symlink", "last_updated")}
            for row in notes[:_SAMPLES]
        ],
        "first_updated": updated[0] if updated else None,
        "last_updated": updated[-1] if updated else None,
        "samples": [
            {
                key: row.get(key)
                for key in ("video_id", "title", "published", "status", "symlink")
            }
            for row in sorted(own, key=lambda item: str(item.get("published") or ""))[:_SAMPLES]
        ],
    }


def _describe_tubearchivist(channel_id: str, source_ids: set[str]) -> dict[str, Any]:
    result: dict[str, Any] = {"state": "ok"}
    try:
        video_map = ta_api.fetch_all_metadata()
    except Exception as exc:  # noqa: BLE001 — a report must survive an outage
        return {"state": "unreachable", "error": str(exc)}
    own = {
        video_id: meta
        for video_id, meta in video_map.items()
        if isinstance(meta, dict) and meta.get("channel_id") == channel_id
    }
    known_here = source_ids & set(video_map)
    result.update({
        "videos_in_tubearchivist": len(video_map),
        "videos_of_this_channel": len(own),
        "channel_names": sorted({str(meta.get("channel_name")) for meta in own.values()}),
        "source_files_known": len(known_here),
        "source_files_unknown": len(source_ids - known_here),
        "source_files_known_under_another_channel": sum(
            1 for video_id in known_here if video_map[video_id].get("channel_id") != channel_id
        ),
        "known_without_a_file_in_this_folder": len(set(own) - source_ids),
        "samples_known": [
            {"video_id": video_id, "title": meta.get("title"), "published": meta.get("published")}
            for video_id, meta in sorted(own.items())[:_SAMPLES]
        ],
        "samples_unknown": sorted(source_ids - known_here)[:_SAMPLES],
    })
    try:
        status, body = ta_api._call("get", f"/channel/{channel_id}/")
    except Exception as exc:  # noqa: BLE001
        result["channel_record"] = {"state": "unreadable", "error": str(exc)}
    else:
        if status == 404 or not isinstance(body, dict):
            result["channel_record"] = {"state": "missing"}
        else:
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            result["channel_record"] = {
                "state": "present",
                **{
                    key: data.get(key)
                    for key in ("channel_name", "channel_active", "channel_last_refresh", "channel_subscribed")
                    if key in data
                },
            }
    return result


def _describe_library(
    channel_id: str,
    source_root: Path,
    source_ids: set[str],
    records: dict[str, dict[str, Any]],
    named_folders: set[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Find every library folder holding links to this channel's downloads."""
    recorded_links = {
        str(row["symlink"]): row["video_id"] for row in records.values() if row.get("symlink")
    }
    found: dict[tuple[str, str], dict[str, Any]] = {}

    def folder(label: str, name: str) -> dict[str, Any]:
        return found.setdefault((label, name), {
            "root": label,
            "name": name,
            "exists": True,
            "links_to_this_channel": 0,
            "links_with_a_name": 0,
            "links_named_by_id_only": 0,
            "links_whose_file_is_gone": 0,
            "links_pointing_at_an_old_path": 0,
            "links_in_tubesorter_records": 0,
            "links_left_over": 0,
            "links_to_other_channels": 0,
            "real_video_files": 0,
            "samples": [],
            "samples_left_over": [],
        })

    for label, base in (("target", TARGET_DIR), ("hidden", HIDDEN_DIR)):
        try:
            tops = sorted(entry.name for entry in os.scandir(base) if entry.is_dir(follow_symlinks=False))
        except OSError:
            continue
        for top in tops:
            top_path = base / top
            other_links = 0
            real_videos = 0
            for current, dirs, names in os.walk(top_path, followlinks=False):
                current_path = Path(current)
                dirs[:] = [name for name in dirs if not os.path.islink(current_path / name)]
                for name in names:
                    path = current_path / name
                    try:
                        mode = os.lstat(path).st_mode
                    except OSError:
                        continue
                    if stat.S_ISREG(mode):
                        if is_video(path):
                            real_videos += 1
                        continue
                    if not stat.S_ISLNK(mode):
                        continue
                    try:
                        raw_target = Path(os.readlink(path))
                    except OSError:
                        continue
                    if not raw_target.is_absolute():
                        raw_target = path.parent / raw_target
                    translated = translate_host_path(raw_target) or raw_target
                    try:
                        inside = bool(translated.relative_to(source_root).parts)
                    except ValueError:
                        inside = False
                    video_id = extract_id_from_filename(translated.name)
                    if not inside and video_id not in source_ids:
                        other_links += 1
                        continue
                    entry = folder(label, top)
                    entry["links_to_this_channel"] += 1
                    named = bool(
                        _DATED_NAME_RE.match(path.parent.name) or _DATED_NAME_RE.match(path.stem)
                    )
                    entry["links_with_a_name" if named else "links_named_by_id_only"] += 1
                    if not inside:
                        entry["links_pointing_at_an_old_path"] += 1
                    elif not translated.is_file():
                        entry["links_whose_file_is_gone"] += 1
                    tracked = str(path) in recorded_links
                    entry["links_in_tubesorter_records" if tracked else "links_left_over"] += 1
                    # Left-over links are the ones a recovery would draw names
                    # from, so they get their own samples.
                    bucket = entry["samples" if tracked else "samples_left_over"]
                    if len(bucket) < _SAMPLES:
                        bucket.append({
                            "link": str(path.relative_to(top_path)),
                            "points_to": str(raw_target),
                            "video_id": video_id,
                            "in_tubesorter_records": tracked,
                        })
            if (label, top) in found:
                found[(label, top)]["links_to_other_channels"] = other_links
                found[(label, top)]["real_video_files"] = real_videos
    for label, name in named_folders:
        if (label, name) not in found:
            base = TARGET_DIR if label == "target" else HIDDEN_DIR
            entry = folder(label, name)
            entry["exists"] = os.path.isdir(base / name)
    return sorted(found.values(), key=lambda item: (-item["links_to_this_channel"], item["root"], item["name"]))


def _describe_identity(conn: sqlite3.Connection, channel_id: str) -> dict[str, Any]:
    identity = conn.execute(
        "SELECT * FROM channel_identities WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    names = conn.execute(
        "SELECT name, first_seen_at, last_seen_at FROM channel_name_history "
        "WHERE channel_id = ? ORDER BY last_seen_at DESC",
        (channel_id,),
    ).fetchall()
    hidden = conn.execute(
        "SELECT channel_name FROM hidden_channel_ids WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    return {
        "registered": dict(identity) if identity is not None else None,
        "names_seen": [dict(row) for row in names],
        "hidden_as": hidden["channel_name"] if hidden is not None else None,
    }


def _describe_investigation(conn: sqlite3.Connection, channel_id: str) -> dict[str, Any] | None:
    case = conn.execute(
        "SELECT * FROM recovered_channel_cases WHERE source_channel_id = ?", (channel_id,)
    ).fetchone()
    if case is None:
        return None
    items = conn.execute(
        "SELECT inspection_status, health_tier, decision, organized_path, manual_title "
        "FROM recovered_channel_items WHERE case_id = ?",
        (case["case_id"],),
    ).fetchall()
    return {
        **dict(case),
        "videos": len(items),
        "by_inspection": dict(Counter(str(row["inspection_status"]) for row in items)),
        "by_health": dict(Counter(str(row["health_tier"] or "not inspected") for row in items)),
        "by_decision": dict(Counter(str(row["decision"]) for row in items)),
        "published": sum(1 for row in items if row["organized_path"]),
        "named": sum(1 for row in items if row["manual_title"]),
    }


def _summary(report: dict[str, Any]) -> list[str]:
    """The same findings as short sentences, most important first."""
    source = report["source"]
    lines: list[str] = []
    if source["state"] != "ok":
        return [explain_nothing_free(source)]
    lines.append(
        f"The download folder holds {_plural(source['usable'], 'usable video file')}"
        + (
            f" and {_plural(sum(source['skipped'].values()), 'video file')} Recovery cannot use"
            if sum(source["skipped"].values())
            else ""
        )
        + "."
    )
    if source["usable"] and not source["free"]:
        lines.append(explain_nothing_free(source))
    elif source["free"]:
        lines.append(
            f"{_plural(source['free'], 'file is', 'files are')} free for a new investigation."
        )
    if source["broken_link_notes"]:
        lines.append(
            f"{_plural(source['broken_link_notes'], 'file here carries', 'files here carry')} an old "
            "\"broken link\" note from a link check. The files are present, so the notes are out "
            "of date. They do not block Recovery, and the next finished scan removes them."
        )
    ta = report["tubearchivist"]
    if ta["state"] != "ok":
        lines.append("TubeArchivist could not be asked, so its side is missing from this report.")
    else:
        lines.append(
            f"TubeArchivist lists {_plural(ta['videos_of_this_channel'], 'video')} for this channel "
            f"and knows {ta['source_files_known']} of the {source['usable']} files here."
        )
        stale = sum(
            total for status, total in source["in_records"].items() if status in ("linked", "error")
        ) - ta["source_files_known"]
        if stale > 0:
            lines.append(
                f"TubeSorter's records are out of date: {_plural(stale, 'video')} recorded as in the "
                "library that TubeArchivist no longer lists. A scan that runs to the end "
                "replaces the records."
            )
            scan = report["last_scan"]
            if scan["state"] == "stopped_early":
                lines.append(f"The last scan stopped early: {scan['error']}")
            elif scan["state"] == "finished":
                lines.append(
                    "The last scan finished, so TubeArchivist lost these videos after it. "
                    "Run a scan and read this again."
                )
            else:
                lines.append("No scan has ended since the server started. Run one and read this again.")
    library = [entry for entry in report["library"] if entry["links_to_this_channel"]]
    for entry in library[:3]:
        lines.append(
            f"The library folder \"{entry['name']}\" has "
            f"{_plural(entry['links_to_this_channel'], 'link')} to this channel's files, "
            f"{entry['links_with_a_name']} of them with a date and title, and "
            f"{entry['links_left_over']} that no record accounts for."
        )
    if not library:
        lines.append("No library folder has links to this channel's files.")
    if report["investigation"]:
        lines.append(
            f"A recovered investigation exists: \"{report['investigation']['target_channel_name']}\" "
            f"with {_plural(report['investigation']['videos'], 'video')}."
        )
    return lines


def build(channel_id: object) -> dict[str, Any]:
    if not isinstance(channel_id, str) or _CHANNEL_ID_RE.fullmatch(channel_id) is None:
        raise ChannelReportError("That is not a channel ID", 400)
    source_root = SOURCE_DIR / channel_id
    # Taken first: asking TubeArchivist below writes a line per page and would
    # push what happened before this report out of the tail.
    with log_lock:
        recent_log = list(log_buffer[-_LOG_LINES:])
    with get_db() as conn:
        records = _records(conn)
        identity = _describe_identity(conn, channel_id)
        investigation = _describe_investigation(conn, channel_id)
    source = describe_source(source_root, records)
    source_ids = set(source.pop("video_ids"))
    record_view = _describe_records(channel_id, records, source_ids)
    named_folders = {(entry["root"], entry["name"]) for entry in record_view["folders"]}
    registered = identity["registered"]
    if registered and registered.get("storage_component"):
        named_folders.add(("target", str(registered["storage_component"])))
    if investigation:
        named_folders.add(("target", str(investigation["target_component"])))
    report: dict[str, Any] = {
        "report": "TubeSorter channel report",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "channel_id": channel_id,
        "folders": {
            "downloads": str(SOURCE_DIR),
            "downloads_as_links_name_it": str(HOST_SOURCE_BASE),
            "library": str(TARGET_DIR),
            "hidden": str(HIDDEN_DIR),
            "import": str(IMPORT_DIR),
        },
        "last_scan": scan_status.last(),
        "source": source,
        "records": record_view,
        "tubearchivist": _describe_tubearchivist(channel_id, source_ids),
        "library": _describe_library(channel_id, source_root, source_ids, records, named_folders),
        "identity": identity,
        "investigation": investigation,
    }
    report["summary"] = _summary(report)
    report["recent_log"] = recent_log
    return report
