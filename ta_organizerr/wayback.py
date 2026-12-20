"""Look up lost channel and video names in the Internet Archive's Wayback Machine.

When TubeArchivist's metadata is gone, a recovered channel's videos are known
only by their IDs. Archived copies of the channel's YouTube page still list
video IDs next to their titles and ages, archived copies of single video
pages give a title and an exact date, and the channel pages show the names
the channel had over the years.

A lookup runs in the background because Wayback is slow and at times offline:

1. Ask Wayback's index which copies of the channel's pages exist.
2. Read a handful of them (the stored copy, not the slow viewer) and collect
   video IDs, titles, ages and channel names.
3. For files in the channel's download folder that still have no name, or no
   exact date, look for an archived copy of the video's own page.

Everything found is stored as a **suggestion**. Nothing is renamed here; an
administrator accepts a suggestion in the channel investigation, which goes
through the ordinary "name this video" path.

Only ``web.archive.org`` and ``archive.org`` are ever contacted, with nothing
but a public channel or video ID in the request.
"""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from .config import (
    WAYBACK_CHANNEL_CAPTURES,
    WAYBACK_REQUEST_PAUSE_SECONDS,
    WAYBACK_VIDEO_LOOKUP_LIMIT,
)
from .db import get_db
from .logging_util import log
from .utils import NAME_FROM_FOLDER_NOTE as _FOLDER_NAME_NOTE, is_valid_youtube_id


_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_ALLOWED_HOSTS = {"web.archive.org", "archive.org"}
_USER_AGENT = "TubeSorter archive lookup"
_CONNECT_TIMEOUT = 15
_READ_TIMEOUT = 90
_MAX_PAGE_BYTES = 16 * 1024 * 1024
_INDEX_ATTEMPTS = 5
_INDEX_BACKOFF_SECONDS = (5, 10, 20, 30)
_MAX_TITLE_LENGTH = 200
_MAX_CHANNEL_NAME_LENGTH = 120
_ACTIVE = ("queued", "running")
# The channel-ID address plus the "@name" addresses a channel has used.
_MAX_ADDRESSES = 6

_lock = threading.RLock()
_threads: dict[str, threading.Thread] = {}
_cancel: set[str] = set()


class WaybackError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def validate_channel_id(value: object) -> str:
    if not isinstance(value, str) or _CHANNEL_ID_RE.fullmatch(value) is None:
        raise WaybackError("channel_id must be an exact 24-character UC channel ID")
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def _fetch(url: str) -> tuple[int, bytes]:
    """GET one Wayback URL. Returns (status, body); never follows off-site."""
    if urlsplit(url).hostname not in _ALLOWED_HOSTS:
        raise WaybackError("Refusing to contact a host other than the Internet Archive")
    try:
        with requests.get(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "gzip"},
            timeout=(_CONNECT_TIMEOUT, _READ_TIMEOUT),
            stream=True,
            allow_redirects=True,
        ) as response:
            if urlsplit(response.url).hostname not in _ALLOWED_HOSTS:
                return 0, b""
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > _MAX_PAGE_BYTES:
                    return 0, b""
                chunks.append(chunk)
            body = b"".join(chunks)
            # A stored copy is sometimes handed over still compressed.
            if body[:2] == b"\x1f\x8b":
                try:
                    body = gzip.decompress(body)
                except (OSError, EOFError):
                    return 0, b""
                if len(body) > _MAX_PAGE_BYTES:
                    return 0, b""
            return response.status_code, body
    except requests.RequestException:
        return 0, b""


def _pause() -> None:
    if WAYBACK_REQUEST_PAUSE_SECONDS > 0:
        time.sleep(WAYBACK_REQUEST_PAUSE_SECONDS)


def stored_copy_url(timestamp: str, original: str) -> str:
    """The archived bytes as stored, without Wayback's viewer around them."""
    return f"https://web.archive.org/web/{timestamp}id_/{original}"


def viewer_url(timestamp: str, original: str) -> str:
    """The address a person opens to see the same copy."""
    return f"https://web.archive.org/web/{timestamp}/{original}"


def channel_address(channel_id: str) -> str:
    return f"youtube.com/channel/{channel_id}"


def list_captures(address: str, *, cancelled=lambda: False) -> list[dict[str, str]]:
    """Every archived copy of the pages under one address, oldest first.

    ``address`` is ``youtube.com/channel/<ID>`` or ``youtube.com/@handle``;
    copies of its tabs (``/videos``, ``/featured``) are included. The index
    is the slow and unreliable part of Wayback, so it is asked a few times
    before giving up.
    """
    marker = address.split("youtube.com/", 1)[-1].casefold()
    url = (
        "https://web.archive.org/cdx/search/cdx"
        f"?url={quote(address, safe='')}"
        "&matchType=prefix&output=json&fl=timestamp,original,statuscode,mimetype"
        "&collapse=digest&limit=1000"
    )
    for attempt in range(_INDEX_ATTEMPTS):
        if cancelled():
            return []
        status, body = _fetch(url)
        if status == 200:
            try:
                rows = json.loads(body.decode("utf-8", "replace") or "[]")
            except ValueError:
                rows = None
            if isinstance(rows, list):
                captures = []
                for row in rows[1:]:
                    if (
                        isinstance(row, list)
                        and len(row) >= 4
                        and row[2] == "200"
                        and str(row[3]).startswith("text/html")
                        and re.fullmatch(r"\d{14}", str(row[0]))
                        and _under_address(str(row[1]), marker)
                    ):
                        captures.append({"timestamp": row[0], "original": str(row[1])})
                return sorted(captures, key=lambda item: item["timestamp"])
        if attempt < _INDEX_ATTEMPTS - 1:
            delay = _INDEX_BACKOFF_SECONDS[min(attempt, len(_INDEX_BACKOFF_SECONDS) - 1)]
            if WAYBACK_REQUEST_PAUSE_SECONDS > 0:
                time.sleep(delay)
    raise WaybackError(
        "Wayback's index did not answer. It is often offline for a while; try again later.",
        503,
    )


def _under_address(original: str, marker: str) -> bool:
    """The copy is of this address itself or of one of its tabs.

    A prefix search for ``@name`` also returns ``@name2``; those are someone
    else's pages.
    """
    path = original.split("youtube.com/", 1)[-1].split("?", 1)[0].split("#", 1)[0]
    path = path.rstrip("/").casefold()
    return path == marker or path.startswith(marker + "/")


def list_channel_captures(channel_id: str, *, cancelled=lambda: False) -> list[dict[str, str]]:
    return list_captures(channel_address(channel_id), cancelled=cancelled)


def pick_captures(captures: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """Which copies to read: the Videos tab first, then an even spread in time.

    One copy per day is enough. A home page lists only the newest dozen
    videos of its day, so copies from different times name different videos,
    and the newest copies of a channel that is gone are often empty. The
    oldest and the newest are always kept.
    """
    by_day: dict[tuple[str, bool], dict[str, str]] = {}
    for capture in captures:
        videos_tab = "/videos" in capture["original"].split("?", 1)[0]
        by_day[(capture["timestamp"][:8], videos_tab)] = capture
    ordered = sorted(
        by_day.values(),
        key=lambda item: (
            "/videos" in item["original"].split("?", 1)[0],
            item["timestamp"],
        ),
        reverse=True,
    )
    if len(ordered) <= limit:
        return sorted(ordered, key=lambda item: item["timestamp"], reverse=True)
    tabs = [item for item in ordered if "/videos" in item["original"].split("?", 1)[0]][:limit]
    rest = sorted(
        (item for item in ordered if item not in tabs), key=lambda item: item["timestamp"]
    )
    wanted = limit - len(tabs)
    if wanted <= 0 or not rest:
        return tabs
    if wanted == 1:
        return tabs + [rest[-1]]
    step = (len(rest) - 1) / (wanted - 1)
    spread = [rest[round(index * step)] for index in range(wanted)]
    return tabs + sorted(spread, key=lambda item: item["timestamp"], reverse=True)


def find_video_capture(video_id: str) -> str | None:
    """Timestamp of an archived copy of the video's own page, if there is one."""
    url = (
        "https://archive.org/wayback/available?url="
        + quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
    )
    status, body = _fetch(url)
    if status != 200:
        return None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None
    closest = (data.get("archived_snapshots") or {}).get("closest") if isinstance(data, dict) else None
    if not isinstance(closest, dict) or closest.get("status") != "200":
        return None
    timestamp = str(closest.get("timestamp") or "")
    return timestamp if re.fullmatch(r"\d{14}", timestamp) else None


# --------------------------------------------------------------------------
# Reading archived pages
# --------------------------------------------------------------------------

def _clean(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(unicodedata.normalize("NFC", value).split())
    text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
    return text[:limit].strip() or None


def _text(node: object) -> str | None:
    """YouTube writes text as {"simpleText": ..} or {"runs": [{"text": ..}]}."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if isinstance(node.get("simpleText"), str):
            return node["simpleText"]
        if isinstance(node.get("content"), str):
            return node["content"]
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(str(run.get("text", "")) for run in runs if isinstance(run, dict))
    return None


def _embedded_json(html: str, name: str) -> dict[str, Any] | None:
    """A JSON object a YouTube page assigns to ``name`` in a script.

    Seen as ``var name = {...};`` and ``window["name"] = {...};``. The object
    is decoded where it starts, so nothing depends on how the script ends.
    """
    pattern = rf'(?:var\s+{re.escape(name)}|window\["{re.escape(name)}"\]|\b{re.escape(name)})\s*=\s*'
    decoder = json.JSONDecoder()
    for match in re.finditer(pattern, html):
        start = match.end()
        if html[start:start + 1] != "{":
            continue
        try:
            value, _end = decoder.raw_decode(html, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _walk(node: object):
    """Every object in the tree, in the order the page lists them."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(reversed(list(current.values())))
        elif isinstance(current, list):
            stack.extend(reversed(current))


def parse_channel_page(html: str, channel_id: str) -> dict[str, Any]:
    """Video IDs with titles and ages, and the channel's name, from one copy.

    Returns ``{"channel_name", "videos": [{"video_id", "title", "age"}],
    "other_channel"}``. ``other_channel`` is true when the page says it
    belongs to a different channel ID, in which case nothing in it is used.
    """
    result: dict[str, Any] = {
        "channel_name": None, "videos": [], "other_channel": False,
        # The page itself states it belongs to this channel ID.
        "confirmed": False,
        # "@name" addresses the page gives for this channel.
        "handles": [],
    }
    data = _embedded_json(html, "ytInitialData")
    seen: set[str] = set()
    if data is not None:
        meta = (data.get("metadata") or {}).get("channelMetadataRenderer")
        if isinstance(meta, dict):
            external = meta.get("externalId")
            if isinstance(external, str) and external and external != channel_id:
                result["other_channel"] = True
                return result
            result["confirmed"] = external == channel_id
            result["channel_name"] = _clean(meta.get("title"), _MAX_CHANNEL_NAME_LENGTH)
            if result["confirmed"]:
                addresses = [meta.get("vanityChannelUrl"), *(meta.get("ownerUrls") or [])]
                for address in addresses:
                    match = _HANDLE_RE.search(address) if isinstance(address, str) else None
                    if match and match.group(1) not in result["handles"]:
                        result["handles"].append(match.group(1))
        for node in _walk(data):
            video_id = node.get("videoId")
            if not isinstance(video_id, str) or not is_valid_youtube_id(video_id):
                continue
            title = _clean(_text(node.get("title")) or _text(node.get("headline")), _MAX_TITLE_LENGTH)
            if not title or video_id in seen:
                continue
            seen.add(video_id)
            result["videos"].append({
                "video_id": video_id,
                "title": title,
                "age": _clean(_text(node.get("publishedTimeText")), 60),
            })
    if not result["videos"]:
        # Pages from before the embedded data block: plain links with titles.
        for match in re.finditer(
            r'<a\b[^>]*\btitle="([^"]{1,400})"[^>]*\bhref="[^"]*?/watch\?v=([A-Za-z0-9_-]{11})',
            html,
        ):
            video_id = match.group(2)
            title = _clean(_unescape(match.group(1)), _MAX_TITLE_LENGTH)
            if title and video_id not in seen:
                seen.add(video_id)
                result["videos"].append({"video_id": video_id, "title": title, "age": None})
    if result["channel_name"] is None:
        match = re.search(r"<title>\s*(.*?)\s*-\s*YouTube\s*</title>", html, re.S)
        if match:
            result["channel_name"] = _clean(_unescape(match.group(1)), _MAX_CHANNEL_NAME_LENGTH)
    return result


_HANDLE_RE = re.compile(r"youtube\.com/(@[A-Za-z0-9_.\-]{3,40})(?:[/?#]|$)")


def _unescape(value: str) -> str:
    import html as html_module

    return html_module.unescape(value)


_AGE_RE = re.compile(
    r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago", re.IGNORECASE
)
# How sure the date is, best first. Only "exact" and "day" are offered as a
# date; the others are shown as a hint.
PRECISIONS = ("exact", "day", "week", "month", "year")


def estimate_published(capture_timestamp: str, age: str | None) -> tuple[str | None, str | None]:
    """Turn "3 days ago" on a copy taken on a known day into a date.

    Returns (YYYY-MM-DD, precision). "2 weeks ago" can be up to a week off
    and "3 months ago" up to a month, so the precision travels with it.
    """
    if not age:
        return None, None
    match = _AGE_RE.search(age)
    if match is None:
        return None, None
    try:
        captured = datetime.strptime(capture_timestamp[:8], "%Y%m%d")
    except ValueError:
        return None, None
    count = int(match.group(1))
    unit = match.group(2).lower()
    if unit in {"second", "minute", "hour"}:
        return captured.strftime("%Y-%m-%d"), "day"
    days = {"day": 1, "week": 7, "month": 30, "year": 365}[unit] * count
    if days > 365 * 40:
        return None, None
    return (captured - timedelta(days=days)).strftime("%Y-%m-%d"), unit


_DATE_FORMATS = ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d")


def _parse_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    iso = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    if iso:
        candidate = iso.group(1)
    else:
        # "Premiered Jun 17, 2025", "Streamed live on Jun 17, 2025"
        tail = re.search(r"([A-Za-z]{3,9}\.? \d{1,2}, \d{4}|\d{1,2} [A-Za-z]{3,9}\.? \d{4})\s*$", text)
        if tail is None:
            return None
        candidate = tail.group(1).replace(".", "")
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(candidate, fmt)
        except ValueError:
            continue
        if 2005 <= parsed.year <= datetime.now(timezone.utc).year + 1:
            return parsed.strftime("%Y-%m-%d")
    return None


def parse_watch_page(html: str, video_id: str) -> dict[str, Any]:
    """Title, exact date and owning channel from an archived video page."""
    result: dict[str, Any] = {"title": None, "published": None, "channel_id": None}
    player = _embedded_json(html, "ytInitialPlayerResponse")
    if player is not None:
        details = player.get("videoDetails")
        if isinstance(details, dict) and details.get("videoId") == video_id:
            result["title"] = _clean(details.get("title"), _MAX_TITLE_LENGTH)
            if isinstance(details.get("channelId"), str):
                result["channel_id"] = details["channelId"]
        micro = (player.get("microformat") or {}).get("playerMicroformatRenderer")
        if isinstance(micro, dict):
            result["published"] = _parse_date(micro.get("publishDate")) or _parse_date(
                micro.get("uploadDate")
            )
            if result["channel_id"] is None and isinstance(micro.get("externalChannelId"), str):
                result["channel_id"] = micro["externalChannelId"]
    data = _embedded_json(html, "ytInitialData")
    if data is not None:
        for node in _walk(data):
            primary = node.get("videoPrimaryInfoRenderer")
            if isinstance(primary, dict):
                if result["title"] is None:
                    result["title"] = _clean(_text(primary.get("title")), _MAX_TITLE_LENGTH)
                if result["published"] is None:
                    result["published"] = _parse_date(_text(primary.get("dateText")))
            owner = node.get("videoOwnerRenderer")
            if isinstance(owner, dict) and result["channel_id"] is None:
                browse = (
                    ((owner.get("navigationEndpoint") or {}).get("browseEndpoint") or {})
                    .get("browseId")
                )
                if isinstance(browse, str) and _CHANNEL_ID_RE.fullmatch(browse):
                    result["channel_id"] = browse
    if result["title"] is None:
        match = re.search(
            r'<meta\s+(?:property="og:title"|name="title")\s+content="([^"]+)"', html
        )
        if match:
            result["title"] = _clean(_unescape(match.group(1)), _MAX_TITLE_LENGTH)
    if result["published"] is None:
        match = re.search(r'itemprop="datePublished"\s+content="([^"]+)"', html)
        if match:
            result["published"] = _parse_date(match.group(1))
    return result


# --------------------------------------------------------------------------
# Stored suggestions
# --------------------------------------------------------------------------

def _better(new_precision: str | None, old_precision: str | None) -> bool:
    def rank(value: str | None) -> int:
        return PRECISIONS.index(value) if value in PRECISIONS else len(PRECISIONS)

    return rank(new_precision) < rank(old_precision)


def source_rank(kind: object) -> int:
    """How far a name's source is trusted; a higher rank is never overwritten by a lower one.

    YouTube itself and TubeArchivist's own records hold the real title. An
    archived page is the real title as it was captured. A name read back from
    a library folder lost whatever a folder name cannot hold, and the old
    underscored folders lost their punctuation as well.
    """
    return {
        "youtube": 40,
        "tubearchivist": 30,
        "snapshot": 10,
        "snapshot_lossy": 5,
    }.get(str(kind), 20)


def _store_video(
    conn: sqlite3.Connection,
    channel_id: str,
    video_id: str,
    *,
    title: str | None,
    published: str | None,
    precision: str | None,
    timestamp: str,
    original: str,
    kind: str,
) -> None:
    row = conn.execute(
        "SELECT * FROM wayback_video_names WHERE channel_id = ? AND video_id = ?",
        (channel_id, video_id),
    ).fetchone()
    source = viewer_url(timestamp, original)
    if row is not None and source_rank(row["kind"]) > source_rank(kind):
        return  # a better source already named this video
    if row is not None and source_rank(row["kind"]) < source_rank(kind) and title is not None:
        # An archived page replaces a name read from a folder outright.
        conn.execute(
            "UPDATE wayback_video_names SET title = ?, title_capture = ?, title_source_url = ?, "
            "kind = ?, source_label = NULL WHERE channel_id = ? AND video_id = ?",
            (title, timestamp, source, kind, channel_id, video_id),
        )
        row = conn.execute(
            "SELECT * FROM wayback_video_names WHERE channel_id = ? AND video_id = ?",
            (channel_id, video_id),
        ).fetchone()
    if row is None:
        if title is None:
            return
        conn.execute(
            "INSERT INTO wayback_video_names (channel_id, video_id, title, published, "
            "published_precision, title_capture, title_source_url, date_source_url, kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                channel_id, video_id, title, published, precision, timestamp, source,
                source if published else None, kind,
            ),
        )
        return
    # The newest copy's wording wins for the title; the surest date wins.
    if title is not None and timestamp >= (row["title_capture"] or ""):
        conn.execute(
            "UPDATE wayback_video_names SET title = ?, title_capture = ?, "
            "title_source_url = ?, kind = ? WHERE channel_id = ? AND video_id = ?",
            (title, timestamp, source, kind, channel_id, video_id),
        )
    if published and (
        row["published"] is None or _better(precision, row["published_precision"])
    ):
        conn.execute(
            "UPDATE wayback_video_names SET published = ?, published_precision = ?, "
            "date_source_url = ? WHERE channel_id = ? AND video_id = ?",
            (published, precision, source, channel_id, video_id),
        )


def _store_channel_name(
    conn: sqlite3.Connection, channel_id: str, name: str, timestamp: str, original: str
) -> None:
    row = conn.execute(
        "SELECT first_seen, last_seen FROM wayback_channel_names "
        "WHERE channel_id = ? AND name = ?",
        (channel_id, name),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO wayback_channel_names (channel_id, name, first_seen, last_seen, "
            "source_url) VALUES (?, ?, ?, ?, ?)",
            (channel_id, name, timestamp, timestamp, viewer_url(timestamp, original)),
        )
        return
    conn.execute(
        "UPDATE wayback_channel_names SET first_seen = ?, last_seen = ? "
        "WHERE channel_id = ? AND name = ?",
        (min(row["first_seen"], timestamp), max(row["last_seen"], timestamp), channel_id, name),
    )


def _set_status(channel_id: str, **fields: Any) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO wayback_lookups (channel_id, status) VALUES (?, 'queued')",
            (channel_id,),
        )
        assignments = ", ".join(f"{name} = ?" for name in fields)
        conn.execute(
            f"UPDATE wayback_lookups SET {assignments} WHERE channel_id = ?",
            (*fields.values(), channel_id),
        )
        conn.commit()


def _held_video_ids(channel_id: str) -> list[str]:
    """IDs of the files in this channel's download folder that need a name."""
    from . import recovered_channels

    try:
        found = recovered_channels._discover_channel(channel_id)
    except Exception:  # noqa: BLE001 — a missing folder just means no second pass
        return []
    return sorted({item["video_id"] for item in found if is_valid_youtube_id(item.get("video_id"))})


# --------------------------------------------------------------------------
# The lookup
# --------------------------------------------------------------------------

def run_lookup(channel_id: str) -> None:
    """Do one whole lookup. Runs in its own thread; safe to call directly in tests."""
    channel_id = validate_channel_id(channel_id)
    cancelled = lambda: channel_id in _cancel  # noqa: E731
    _set_status(
        channel_id, status="running", phase="index", current=0, total=0, error=None,
        message="Asking Wayback which copies of this channel exist",
        started_at=_now(), completed_at=None,
    )
    try:
        # The channel is archived under its ID address and under each "@name"
        # it has used; the pages themselves say which names those are.
        addresses = [channel_address(channel_id)]
        done: set[str] = set()
        copies_found = 0
        unread = 0
        with get_db() as conn:
            already_read = {
                (row["timestamp"], row["original"])
                for row in conn.execute(
                    "SELECT timestamp, original FROM wayback_pages_read WHERE channel_id = ?",
                    (channel_id,),
                )
            }
        while addresses and len(done) < _MAX_ADDRESSES and not cancelled():
            address = addresses.pop(0)
            done.add(address.casefold())
            by_handle = "/@" in address
            label = address.split("youtube.com/", 1)[-1] if by_handle else "the channel"
            _set_status(
                channel_id, phase="index", current=0, total=0,
                message=f"Asking Wayback which copies of {label} exist",
            )
            try:
                captures = list_captures(address, cancelled=cancelled)
            except WaybackError:
                if not by_handle:
                    raise
                # The ID address already gave results; a handle is a bonus.
                continue
            copies_found += len(captures)
            # Copies read on an earlier run are not fetched again, so running
            # the lookup again works through the ones that are left.
            chosen = pick_captures(
                [
                    capture for capture in captures
                    if (capture["timestamp"], capture["original"]) not in already_read
                ],
                WAYBACK_CHANNEL_CAPTURES,
            )
            _set_status(
                channel_id, phase="channel_pages", current=0, total=len(chosen),
                captures_found=copies_found,
                message=f"Reading {len(chosen)} of {len(captures)} archived pages of {label}",
            )
            for index, capture in enumerate(chosen, start=1):
                if cancelled():
                    break
                copy_url = stored_copy_url(capture["timestamp"], capture["original"])
                status, body = _fetch(copy_url)
                if status != 200 and status != 404:
                    # Wayback often fails once and answers the second time.
                    _pause()
                    _pause()
                    status, body = _fetch(copy_url)
                if status != 200 or not body:
                    unread += 1
                else:
                    page = parse_channel_page(body.decode("utf-8", "replace"), channel_id)
                    with get_db() as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO wayback_pages_read "
                            "(channel_id, timestamp, original, read_at) VALUES (?, ?, ?, ?)",
                            (channel_id, capture["timestamp"], capture["original"], _now()),
                        )
                        conn.commit()
                    already_read.add((capture["timestamp"], capture["original"]))
                    # A handle can pass to another channel later, so a page
                    # found by handle must state this channel's ID itself.
                    usable = not page["other_channel"] and (page["confirmed"] or not by_handle)
                    if usable:
                        with get_db() as conn:
                            if page["channel_name"]:
                                _store_channel_name(
                                    conn, channel_id, page["channel_name"],
                                    capture["timestamp"], capture["original"],
                                )
                            for video in page["videos"]:
                                published, precision = estimate_published(
                                    capture["timestamp"], video["age"]
                                )
                                _store_video(
                                    conn, channel_id, video["video_id"], title=video["title"],
                                    published=published, precision=precision,
                                    timestamp=capture["timestamp"],
                                    original=capture["original"], kind="channel_page",
                                )
                            conn.commit()
                        for handle in page["handles"]:
                            found = f"youtube.com/{handle}"
                            if found.casefold() not in done and found not in addresses:
                                addresses.append(found)
                _set_status(channel_id, current=index)
                _pause()

        # Second pass: the files we actually hold that still lack a name or
        # a sure date. Unnamed ones first.
        held = _held_video_ids(channel_id)
        with get_db() as conn:
            known = {
                row["video_id"]: row
                for row in conn.execute(
                    "SELECT video_id, published_precision "
                    "FROM wayback_video_names WHERE channel_id = ?",
                    (channel_id,),
                )
            }
            checked = {
                row["video_id"]
                for row in conn.execute(
                    "SELECT video_id FROM wayback_video_checks WHERE channel_id = ?",
                    (channel_id,),
                )
            }
        unnamed = [vid for vid in held if vid not in known and vid not in checked]
        undated = [
            vid for vid in held
            if vid in known and vid not in checked
            and known[vid]["published_precision"] not in {"exact", "day"}
        ]
        todo = (unnamed + undated)[: max(0, WAYBACK_VIDEO_LOOKUP_LIMIT)]
        remaining = len(unnamed) + len(undated) - len(todo)
        _set_status(
            channel_id, phase="video_pages", current=0, total=len(todo),
            message=f"Looking for archived pages of {len(todo)} videos",
        )
        for index, video_id in enumerate(todo, start=1):
            if cancelled():
                break
            timestamp = find_video_capture(video_id)
            original = f"https://www.youtube.com/watch?v={video_id}"
            if timestamp:
                _pause()
                status, body = _fetch(stored_copy_url(timestamp, original))
                if status == 200 and body:
                    page = parse_watch_page(body.decode("utf-8", "replace"), video_id)
                    # A page that names another channel is not this video's.
                    if page["channel_id"] in (None, channel_id):
                        with get_db() as conn:
                            _store_video(
                                conn, channel_id, video_id, title=page["title"],
                                published=page["published"],
                                precision="exact" if page["published"] else None,
                                timestamp=timestamp, original=original, kind="video_page",
                            )
                            conn.commit()
            with get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO wayback_video_checks (channel_id, video_id, "
                    "checked_at, found) VALUES (?, ?, ?, ?)",
                    (channel_id, video_id, _now(), 1 if timestamp else 0),
                )
                conn.commit()
            _set_status(channel_id, current=index)
            _pause()

        if cancelled():
            _set_status(
                channel_id, status="cancelled", completed_at=_now(),
                message="Stopped. What was found so far is kept.",
            )
            return
        with get_db() as conn:
            named = {
                row["video_id"]
                for row in conn.execute(
                    "SELECT video_id FROM wayback_video_names WHERE channel_id = ?",
                    (channel_id,),
                )
            }
        # What matters is the files actually held. An archived page can also
        # list videos that are not in this folder; those never match anything.
        matched = len(named.intersection(held))
        parts = [
            f"Names found for {matched} of your {len(held)} files"
            if held else f"{len(named)} video names found",
            f"({copies_found} archived copies exist).",
        ]
        if unread:
            parts.append(
                f"{unread} {'copy' if unread == 1 else 'copies'} could not be read; "
                "look again to retry."
            )
        if remaining > 0:
            parts.append(f"{remaining} more videos can be looked up by running it again.")
        _set_status(
            channel_id, status="completed", completed_at=_now(), message=" ".join(parts),
        )
        log(
            f"🕰️ [WAYBACK] {channel_id}: names for {matched} of {len(held)} held files, "
            f"{len(named)} names seen in {copies_found} archived copies, {unread} unread."
        )
    except WaybackError as exc:
        _set_status(channel_id, status="failed", completed_at=_now(), error=str(exc))
        log(f"⚠️ [WAYBACK] Lookup for {channel_id} failed: {exc}")
    except Exception as exc:  # noqa: BLE001 — the thread must record its end
        _set_status(
            channel_id, status="failed", completed_at=_now(),
            error=f"The lookup stopped unexpectedly ({exc.__class__.__name__}).",
        )
        log(f"⚠️ [WAYBACK] Lookup for {channel_id} crashed: {exc}")
    finally:
        with _lock:
            _cancel.discard(channel_id)
            _threads.pop(channel_id, None)


def start_lookup(channel_id: str, actor: str | None = None, *, background: bool = True) -> dict[str, Any]:
    channel_id = validate_channel_id(channel_id)
    with _lock:
        running = [name for name, thread in _threads.items() if thread.is_alive()]
        if channel_id in running:
            raise WaybackError("A Wayback lookup for this channel is already running", 409)
        if running:
            # Wayback is slow and shared; one channel at a time is plenty.
            raise WaybackError(
                "Another Wayback lookup is running. Start this one when it has finished.", 409
            )
        _cancel.discard(channel_id)
        _set_status(
            channel_id, status="queued", phase="index", current=0, total=0, error=None,
            message="Starting", requested_by=str(actor or "")[:120] or None,
            started_at=_now(), completed_at=None,
        )
        if background:
            thread = threading.Thread(
                target=run_lookup, args=(channel_id,), daemon=True, name=f"wayback-{channel_id}"
            )
            _threads[channel_id] = thread
            thread.start()
    if not background:
        run_lookup(channel_id)
    return get_lookup(channel_id)


def cancel_lookup(channel_id: str) -> dict[str, Any]:
    channel_id = validate_channel_id(channel_id)
    with _lock:
        thread = _threads.get(channel_id)
        if thread is None or not thread.is_alive():
            raise WaybackError("No Wayback lookup is running for this channel", 409)
        _cancel.add(channel_id)
    _set_status(channel_id, message="Stopping after the current page")
    return get_lookup(channel_id)


def recover_interrupted() -> int:
    """A lookup cannot outlive the process; say so instead of showing 'running'."""
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE wayback_lookups SET status = 'interrupted', completed_at = ?, "
            "message = 'The app restarted during this lookup. What was found is kept; "
            "run it again to continue.' WHERE status IN ('queued', 'running')",
            (_now(),),
        )
        conn.commit()
        return cursor.rowcount


def _date_hint(published: str | None, precision: str | None) -> str | None:
    if not published or precision in (None, "exact", "day"):
        return None
    year, month = published[:4], published[5:7]
    if precision == "year":
        return f"around {year}"
    names = ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"]
    return f"around {names[int(month) - 1]} {year}"


def _video_payload(row: sqlite3.Row) -> dict[str, Any]:
    sure = row["published_precision"] in {"exact", "day"}
    return {
        "video_id": row["video_id"],
        "title": row["title"],
        # Only a date known to the day is offered for the link name.
        "published": row["published"] if sure else None,
        "published_hint": _date_hint(row["published"], row["published_precision"]),
        "published_precision": row["published_precision"],
        "source_url": row["title_source_url"],
        "kind": row["kind"],
        # Where a name that is not from the Wayback Machine came from, as the
        # person named it: the file a folder listing was imported from.
        "source_label": row["source_label"] if "source_label" in row.keys() else None,
    }


def get_lookup(channel_id: str, case_id: str | None = None) -> dict[str, Any]:
    """Lookup state and everything found for a channel.

    With a case, also how many of its videos have a suggestion to take: those
    still unnamed, and those named only from an old library folder.
    """
    channel_id = validate_channel_id(channel_id)
    with get_db() as conn:
        ready = 0
        if case_id:
            ready = conn.execute(
                """
                SELECT COUNT(*) FROM recovered_channel_items AS i
                JOIN recovered_channel_cases AS c ON c.case_id = i.case_id
                JOIN wayback_video_names AS w
                  ON w.channel_id = c.source_channel_id AND w.video_id = i.video_id
                WHERE i.case_id = ? AND c.source_channel_id = ?
                  AND (i.manual_title IS NULL OR i.manual_title = '' OR i.metadata_notes = ?)
                  AND w.title IS NOT i.manual_title
                """,
                (case_id, channel_id, _FOLDER_NAME_NOTE),
            ).fetchone()[0]
        status = conn.execute(
            "SELECT * FROM wayback_lookups WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        names = conn.execute(
            "SELECT name, first_seen, last_seen, source_url FROM wayback_channel_names "
            "WHERE channel_id = ? ORDER BY last_seen DESC, name",
            (channel_id,),
        ).fetchall()
        videos = conn.execute(
            "SELECT * FROM wayback_video_names WHERE channel_id = ? ORDER BY video_id",
            (channel_id,),
        ).fetchall()
    with _lock:
        thread = _threads.get(channel_id)
        alive = bool(thread is not None and thread.is_alive())
    state = dict(status) if status is not None else {"status": "never", "channel_id": channel_id}
    if state.get("status") in _ACTIVE and not alive and status is not None:
        # Recorded as running by a process that is gone.
        state["status"] = "interrupted"
    return {
        "channel_id": channel_id,
        "status": state.get("status", "never"),
        "active": alive,
        "phase": state.get("phase"),
        "current": state.get("current") or 0,
        "total": state.get("total") or 0,
        "captures_found": state.get("captures_found"),
        "message": state.get("message"),
        "error": state.get("error"),
        "started_at": state.get("started_at"),
        "completed_at": state.get("completed_at"),
        "ready_for_case": int(ready),
        "channel_names": [
            {
                "name": row["name"],
                "first_seen": row["first_seen"][:4],
                "last_seen": row["last_seen"][:4],
                "source_url": row["source_url"],
            }
            for row in names
        ],
        "videos": {row["video_id"]: _video_payload(row) for row in videos},
    }


def apply_suggestions(
    case_id: str, actor: str | None = None, item_ids: list[str] | None = None
) -> dict[str, Any]:
    """Accept the suggested name for videos of a case that have none yet.

    Each one goes through the ordinary "name this video" path, so a published
    link is renamed exactly as if the name had been typed in. A name a person
    gave is never overwritten. A name that was only read back from an old
    library folder is: it lost its punctuation there, and the archived page
    has the real title.
    """
    from . import recovered_channels

    with get_db() as conn:
        case = conn.execute(
            "SELECT source_channel_id FROM recovered_channel_cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        if case is None:
            raise WaybackError("Recovered channel case not found", 404)
        channel_id = case["source_channel_id"]
        rows = conn.execute(
            """
            SELECT i.item_id, i.video_id, i.manual_published, i.metadata_notes,
                   w.title, w.published, w.published_precision, w.title_source_url, w.kind
            FROM recovered_channel_items AS i
            JOIN wayback_video_names AS w
              ON w.channel_id = ? AND w.video_id = i.video_id
            WHERE i.case_id = ? AND (i.manual_title IS NULL OR i.manual_title = '' OR i.metadata_notes = ?)
              AND w.title IS NOT i.manual_title
            ORDER BY i.video_id
            """,
            (channel_id, case_id, _FOLDER_NAME_NOTE),
        ).fetchall()
    if item_ids is not None:
        wanted = {str(item) for item in item_ids}
        rows = [row for row in rows if row["item_id"] in wanted]
    applied: list[str] = []
    failed: list[dict[str, str]] = []
    for row in rows:
        change: dict[str, Any] = {
            "manual_title": row["title"],
            "metadata_source_url": row["title_source_url"],
        }
        if str(row["kind"] or "").startswith("snapshot"):
            # Still only what a folder name could hold: a better source may
            # replace it later, exactly like a name taken while consolidating.
            change["metadata_notes"] = _FOLDER_NAME_NOTE
        elif row["metadata_notes"] == _FOLDER_NAME_NOTE:
            change["metadata_notes"] = None
        if not row["manual_published"] and row["published_precision"] in {"exact", "day"}:
            change["manual_published"] = row["published"]
        try:
            recovered_channels.update_item_metadata(case_id, row["item_id"], change, actor=actor)
            applied.append(row["item_id"])
        except Exception as exc:  # noqa: BLE001 — one bad name must not stop the rest
            failed.append({"item_id": row["item_id"], "video_id": row["video_id"], "error": str(exc)})
    return {"applied": len(applied), "applied_item_ids": applied, "failed": failed}


def reset_runtime_for_tests() -> None:
    with _lock:
        threads = list(_threads.values())
        _cancel.update(_threads)
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=5)
    with _lock:
        _threads.clear()
        _cancel.clear()
