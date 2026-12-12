"""TubeArchivist API client."""
from __future__ import annotations

import re
import time

import requests

from .config import API_URL, HEADERS, MAX_METADATA_PAGES
from .logging_util import log


class MetadataFetchError(RuntimeError):
    """Raised when TubeArchivist metadata could not be fetched completely."""


_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


def fetch_all_metadata() -> dict[str, dict]:
    """Walk the TA paginated video endpoint and return ``{video_id: metadata}``."""
    log("📥 Fetching all video metadata...")
    video_map: dict[str, dict] = {}
    seen_page_signatures: set[tuple[str, ...]] = set()
    page = 1
    while True:
        if page > MAX_METADATA_PAGES:
            msg = f"TubeArchivist pagination exceeded {MAX_METADATA_PAGES} pages"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg)
        url = f"{API_URL}/video/?page={page}"
        try:
            response = requests.get(url, headers=HEADERS, timeout=30)
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            msg = f"Error fetching TubeArchivist metadata page {page}: {exc}"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg) from exc

        if not isinstance(data, dict) or "data" not in data:
            msg = f"Unexpected TubeArchivist response on page {page}"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg)

        page_items = data["data"]
        if not isinstance(page_items, list):
            msg = f"Unexpected TubeArchivist data type on page {page}"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg)
        paginate = data.get("paginate")
        is_last_page: bool | None = None
        if paginate is not None:
            if not isinstance(paginate, dict):
                msg = f"Unexpected TubeArchivist pagination data on page {page}"
                log(f"❌ {msg}")
                raise MetadataFetchError(msg)
            current = paginate.get("current_page")
            last = paginate.get("last_page")
            if current is not None and last is not None:
                try:
                    current_i = int(current)
                    last_i = int(last)
                    is_last_page = current_i >= last_i
                except (TypeError, ValueError) as exc:
                    msg = f"Invalid TubeArchivist pagination values on page {page}"
                    log(f"❌ {msg}")
                    raise MetadataFetchError(msg) from exc

        if not page_items:
            if is_last_page is False:
                msg = (
                    "TubeArchivist returned an empty page before pagination "
                    f"completed (page {page})"
                )
                log(f"❌ {msg}")
                raise MetadataFetchError(msg)
            break

        if not all(isinstance(video, dict) for video in page_items):
            msg = f"Unexpected TubeArchivist video entry on page {page}"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg)
        signature = tuple(
            str(video.get("youtube_id") or video.get("_id") or "")
            for video in page_items
        )
        if signature in seen_page_signatures:
            msg = f"TubeArchivist pagination made no progress on page {page}"
            log(f"❌ {msg}")
            raise MetadataFetchError(msg)
        seen_page_signatures.add(signature)

        for video in page_items:
            vid_id = video.get("youtube_id") or video.get("_id")
            if not isinstance(vid_id, str) or not vid_id:
                continue
            title = str(video.get("title") or "unknown_title")
            channel_info = video.get("channel")
            if not isinstance(channel_info, dict):
                channel_info = {}
            channel_name = (
                channel_info.get("channel_name")
                or channel_info.get("channel_title")
                or "Unknown Channel"
            )
            channel_name = str(channel_name)
            channel_id = channel_info.get("channel_id") or video.get("channel_id")
            if not isinstance(channel_id, str) or _CHANNEL_ID_RE.fullmatch(channel_id) is None:
                channel_id = None
            raw_date = str(video.get("published") or "unknown_date")
            published = raw_date[:10] if len(raw_date) >= 10 else raw_date.replace("/", "-")
            video_map[vid_id] = {
                "title": title,
                "channel_name": channel_name,
                "channel_id": channel_id,
                "published": published,
                "is_live": video.get("vid_type") == "streams",
                "filesystem_path": video.get("path") or video.get("filesystem_path"),
            }

        if is_last_page:
            break
        log(f"   - Page {page} fetched. Total videos so far: {len(video_map)}")
        page += 1

    log(f"✅ Metadata fetch complete. Found {len(video_map)} videos.")
    return video_map


# --------------------------------------------------------------------------
# Re-download support
#
# Everything above is read-only. The calls below are the only ones that ask
# TubeArchivist to do something, and only one thing: download a video it has
# already indexed again. TubeArchivist writes the new file over the old one at
# the same path, and only after the new download succeeded. Nothing here ever
# deletes a video from TubeArchivist.
# --------------------------------------------------------------------------

_REQUEST_TIMEOUT = (10, 30)
# ``force`` re-downloads exist from v0.5.6, but only v0.5.10 and later keep
# watched state and playlist links when they replace an indexed video.
MIN_REDOWNLOAD_VERSION = (0, 5, 10)
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SUPPORT_CACHE_SECONDS = 600.0
_OUTAGE_CACHE_SECONDS = 60.0
_support_cache: tuple[float, tuple[bool, str | None, str | None]] | None = None


class TaApiError(RuntimeError):
    """A TubeArchivist request failed or returned something unexpected."""


def _require_video_id(video_id: str) -> str:
    if not isinstance(video_id, str) or _VIDEO_ID_RE.fullmatch(video_id) is None:
        raise TaApiError("Not an exact 11-character video ID")
    return video_id


def _call(method: str, path: str, *, expect_json: bool = True, **kwargs):
    """Send one request; return ``(status_code, parsed_json_or_None)``."""
    url = f"{API_URL}{path}"
    sender = getattr(requests, method)
    try:
        response = sender(url, headers=HEADERS, timeout=_REQUEST_TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise TaApiError(f"TubeArchivist request failed: {exc.__class__.__name__}") from exc
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 404:
        return status, None
    if status in {401, 403}:
        raise TaApiError(
            "TubeArchivist rejected the API token; this needs an admin token"
        )
    if status >= 400 or status == 0:
        raise TaApiError(f"TubeArchivist answered with HTTP {status}")
    if not expect_json or status == 204:
        return status, None
    try:
        return status, response.json()
    except ValueError as exc:
        raise TaApiError("TubeArchivist returned a response that is not JSON") from exc


def parse_version(value: object) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.search(value)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def get_version() -> tuple[tuple[int, int, int] | None, str | None]:
    """Return TubeArchivist's parsed version and the raw string it reported."""
    _status, payload = _call("get", "/ping/")
    raw = payload.get("version") if isinstance(payload, dict) else None
    return parse_version(raw), raw if isinstance(raw, str) else None


def redownload_support(*, refresh: bool = False) -> tuple[bool, str | None, str | None]:
    """Return ``(supported, reason_when_not, version_text)``; cached briefly."""
    global _support_cache
    now = time.monotonic()
    if not refresh and _support_cache is not None:
        cached_at, cached = _support_cache
        if now - cached_at < _SUPPORT_CACHE_SECONDS:
            return cached
    if not HEADERS:
        result: tuple[bool, str | None, str | None] = (
            False, "API_TOKEN is not set, so TubeArchivist cannot be asked to re-download", None,
        )
    else:
        try:
            version, raw = get_version()
        except TaApiError as exc:
            # Remember an outage only briefly so callers neither hammer a
            # server that is down nor keep reporting it down once it is back.
            outage: tuple[bool, str | None, str | None] = (False, str(exc), None)
            _support_cache = (now - _SUPPORT_CACHE_SECONDS + _OUTAGE_CACHE_SECONDS, outage)
            return outage
        if version is None:
            result = (
                False,
                "TubeArchivist did not report a version, so re-download support is unknown",
                raw,
            )
        elif version < MIN_REDOWNLOAD_VERSION:
            needed = ".".join(str(part) for part in MIN_REDOWNLOAD_VERSION)
            result = (
                False,
                f"TubeArchivist {raw} is older than {needed}, which re-download needs",
                raw,
            )
        else:
            result = (True, None, raw)
    _support_cache = (now, result)
    return result


def reset_support_cache_for_tests() -> None:
    global _support_cache
    _support_cache = None


def get_video(video_id: str) -> dict | None:
    """Return TubeArchivist's record for one video, or ``None`` if unknown."""
    _status, payload = _call("get", f"/video/{_require_video_id(video_id)}/")
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    return payload if isinstance(payload, dict) else None


def request_redownload(video_id: str) -> str | None:
    """Ask TubeArchivist to download an indexed video again; return its task ID.

    ``force`` is what makes TubeArchivist accept an ID it already has.
    Without it the request is silently skipped.
    """
    status, payload = _call(
        "post",
        "/download/",
        params={"force": "true", "autostart": "true"},
        json={"data": [{"youtube_id": _require_video_id(video_id), "status": "pending"}]},
    )
    if status == 404:
        raise TaApiError("TubeArchivist has no download endpoint at this API_URL")
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    return task_id if isinstance(task_id, str) and task_id else None


# TubeArchivist's "Manual media files import" got its own endpoint in v0.5.9;
# before that it was started like any other task.
_IMPORT_ENDPOINT_VERSION = (0, 5, 9)
_RUNNING_TASK_STATES = {"PENDING", "STARTED", "RETRY"}


def start_manual_import() -> str | None:
    """Ask TubeArchivist to run its manual import once; return the task ID.

    The import reads everything in TubeArchivist's import folder. It is the
    only way a video YouTube no longer has can enter TubeArchivist: the API
    has no call that creates a video or sets its title.
    """
    version, _raw = get_version()
    if version is not None and version < _IMPORT_ENDPOINT_VERSION:
        status, payload = _call("post", "/task/by-name/manual_import/")
    else:
        # ``prefer_local`` off: use YouTube when it still has the video, the
        # file beside it otherwise. ``ignore_error`` off: a run that hits a
        # problem stops and says so instead of skipping videos silently.
        status, payload = _call(
            "post",
            "/appsettings/manual-import/",
            json={"ignore_error": False, "prefer_local": False},
        )
    if status == 404:
        raise TaApiError(
            "This TubeArchivist has no call to start its import. Start it in "
            "TubeArchivist under Settings → Actions."
        )
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    return task_id if isinstance(task_id, str) else None


def manual_import_running() -> bool:
    """Whether a manual import is queued or running in TubeArchivist right now."""
    _status, payload = _call("get", "/task/by-name/manual_import/")
    results = payload if isinstance(payload, list) else []
    return any(
        isinstance(result, dict) and result.get("status") in _RUNNING_TASK_STATES
        for result in results
    )


def get_download_item(video_id: str) -> dict | None:
    """Return the download-queue entry for a video, or ``None`` once it is gone."""
    _status, payload = _call("get", f"/download/{_require_video_id(video_id)}/")
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    return payload if isinstance(payload, dict) else None


def get_task(task_id: str) -> dict | None:
    if not isinstance(task_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id) is None:
        return None
    _status, payload = _call("get", f"/task/by-id/{task_id}/")
    return payload if isinstance(payload, dict) else None


def delete_download_item(video_id: str) -> bool:
    """Remove this one video's entry from TubeArchivist's download queue."""
    status, _payload = _call(
        "delete", f"/download/{_require_video_id(video_id)}/", expect_json=False
    )
    return status != 404
