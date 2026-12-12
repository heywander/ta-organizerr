"""Runtime configuration loaded from environment variables."""
from __future__ import annotations

import math
import os
from pathlib import Path


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _positive_int(name: str, default: int) -> int:
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw_value!r}") from exc
    if value < 1:
        raise ValueError(f"{name} must be at least 1, got {value}")
    return value


def _nonnegative_int(name: str, default: int) -> int:
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw_value!r}") from exc
    if value < 0:
        raise ValueError(f"{name} must be zero or greater, got {value}")
    return value


def _nonnegative_float(name: str, default: float) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw_value!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite nonnegative number, got {value}")
    return value


def _host_source_base() -> tuple[bool, Path]:
    """Return a configured absolute host path or the legacy absolute fallback."""
    raw_value = os.getenv("HOST_SOURCE_BASE")
    if raw_value is None or not raw_value.strip():
        return False, Path("/mnt/user/tubearchives/bp")
    value = Path(raw_value.strip())
    if not value.is_absolute():
        raise ValueError(
            f"HOST_SOURCE_BASE must be an absolute host path, got {raw_value!r}"
        )
    return True, value


API_URL = os.getenv("API_URL", "http://localhost:8457/api")
API_TOKEN = os.getenv("API_TOKEN", "")
SCAN_INTERVAL = _positive_int("SCAN_INTERVAL", 60)
ALLOWED_IPS = _split_csv(os.getenv("ALLOWED_IPS", "127.0.0.1"))

SOURCE_DIR = Path(os.getenv("SOURCE_DIR", "/app/source"))
TARGET_DIR = Path(os.getenv("TARGET_DIR", "/app/target"))
HIDDEN_DIR = Path(os.getenv("HIDDEN_DIR", "/app/hidden"))
IMPORT_DIR = Path(os.getenv("IMPORT_DIR", "/app/import"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
# Salvage outputs are intentionally separate from originals and live under the
# persisted data mount by default.  They are never published over a source
# file, even when FFmpeg reports a completely clean result.
SALVAGE_DIR = Path(os.getenv("SALVAGE_DIR", str(DATA_DIR / "media-salvage")))
# Preserve the historical fallback for bare-Docker/local upgrades. Compose
# requires an explicit value, and app startup logs a warning when this fallback
# is active so it can be removed in a future breaking release.
HOST_SOURCE_BASE_CONFIGURED, HOST_SOURCE_BASE = _host_source_base()

# Number of reverse proxies in front of the app. When > 0, X-Forwarded-* is
# trusted for that many hops so ALLOWED_IPS and login logging see the real
# client address instead of the proxy's.
TRUSTED_PROXY_COUNT = _nonnegative_int("TRUSTED_PROXY_COUNT", 0)

DB_PATH = DATA_DIR / "videos.db"


def _channel_rename_policy() -> str:
    raw_value = os.getenv("CHANNEL_RENAME_POLICY", "pin").strip().lower() or "pin"
    if raw_value not in {"pin", "follow"}:
        raise ValueError(
            f"CHANNEL_RENAME_POLICY must be pin or follow, got {raw_value!r}"
        )
    return raw_value


# What a scan does when TubeArchivist reports a new name for a known channel
# ID. ``pin`` keeps the existing folder until an administrator applies the new
# name; ``follow`` re-links the channel under the new name automatically.
CHANNEL_RENAME_POLICY = _channel_rename_policy()

FLASK_SECRET_KEY_ENV = os.getenv("FLASK_SECRET_KEY")
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
SESSION_LIFETIME_SECONDS = _positive_int("SESSION_LIFETIME_SECONDS", 8 * 3600)
# How long a sign-in made with "Keep me signed in" lasts without being used.
# Zero removes the option from the sign-in page.
REMEMBER_LIFETIME_DAYS = _nonnegative_int("REMEMBER_LIFETIME_DAYS", 30)

# Pagination caps applied to API endpoints to prevent unbounded queries.
MAX_PER_PAGE = _positive_int("MAX_PER_PAGE", 500)
MAX_METADATA_PAGES = _positive_int("MAX_METADATA_PAGES", 10_000)
MAX_CONCURRENT_TRANSCODES = _positive_int("MAX_CONCURRENT_TRANSCODES", 1)
MAX_CONCURRENT_SALVAGE_JOBS = _positive_int("MAX_CONCURRENT_SALVAGE_JOBS", 1)
SALVAGE_JOB_TIMEOUT_SECONDS = _positive_int(
    "SALVAGE_JOB_TIMEOUT_SECONDS", 24 * 3600
)
SALVAGE_MAX_OUTPUT_BYTES = _positive_int(
    "SALVAGE_MAX_OUTPUT_BYTES", 100 * 1024 * 1024 * 1024
)
UNTRUNC_BINARY = os.getenv("UNTRUNC_BINARY", "untrunc").strip() or "untrunc"
UNTRUNC_JOB_TIMEOUT_SECONDS = _positive_int(
    "UNTRUNC_JOB_TIMEOUT_SECONDS", 24 * 3600
)
UNTRUNC_INSPECTION_TIMEOUT_SECONDS = _positive_int(
    "UNTRUNC_INSPECTION_TIMEOUT_SECONDS", 24 * 3600
)
UNTRUNC_MAX_OUTPUT_BYTES = _positive_int(
    "UNTRUNC_MAX_OUTPUT_BYTES", 100 * 1024 * 1024 * 1024
)

# Public-resource probes without account cookies. The application endpoints
# remain administrator-authenticated. The API key is optional corroboration;
# it is never passed to yt-dlp or stored.
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
YTDLP_BINARY = os.getenv("YTDLP_BINARY", "yt-dlp").strip() or "yt-dlp"
AVAILABILITY_PROBE_TIMEOUT_SECONDS = _positive_int(
    "AVAILABILITY_PROBE_TIMEOUT_SECONDS", 45
)
AVAILABILITY_MAX_CONCURRENT_JOBS = _positive_int(
    "AVAILABILITY_MAX_CONCURRENT_JOBS", 1
)
AVAILABILITY_PROBE_RETRIES = _positive_int("AVAILABILITY_PROBE_RETRIES", 2)
AVAILABILITY_PROBE_DELAY_SECONDS = _nonnegative_float(
    "AVAILABILITY_PROBE_DELAY_SECONDS", 6.0
)
AVAILABILITY_RETRY_BACKOFF_SECONDS = _nonnegative_float(
    "AVAILABILITY_RETRY_BACKOFF_SECONDS", 1.0
)
AVAILABILITY_VIDEO_WORKERS = min(
    8, _positive_int("AVAILABILITY_VIDEO_WORKERS", 3)
)
AVAILABILITY_VIDEO_START_INTERVAL_SECONDS = _nonnegative_float(
    "AVAILABILITY_VIDEO_START_INTERVAL_SECONDS", 1.0
)

def _bool_env(name: str, default: bool) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    value = raw_value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, got {raw_value!r}")


def _daily_window(name: str) -> tuple[int, int] | None:
    """Parse ``HH:MM-HH:MM`` into start/end minutes of the local day."""
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return None
    try:
        start_text, end_text = raw_value.split("-", 1)
        minutes: list[int] = []
        for text in (start_text, end_text):
            hours_text, minutes_text = text.strip().split(":", 1)
            hours, mins = int(hours_text), int(minutes_text)
            if not (0 <= hours <= 23 and 0 <= mins <= 59):
                raise ValueError
            minutes.append(hours * 60 + mins)
    except ValueError:
        raise ValueError(
            f"{name} must look like 01:00-07:00, got {raw_value!r}"
        ) from None
    if minutes[0] == minutes[1]:
        return None
    return minutes[0], minutes[1]


def _webhook_format() -> str:
    raw_value = os.getenv("SOURCE_HEALTH_WEBHOOK_FORMAT", "json").strip().lower() or "json"
    if raw_value not in {"json", "ntfy"}:
        raise ValueError(
            f"SOURCE_HEALTH_WEBHOOK_FORMAT must be json or ntfy, got {raw_value!r}"
        )
    return raw_value


# Source health: find TubeArchivist downloads that no longer play, alert, and
# (optionally) ask TubeArchivist to download them again. Detection never
# writes to the source folder; a re-download keeps a verified copy of the
# damaged file until its replacement has passed a full decode.
SOURCE_HEALTH_ENABLED = _bool_env("SOURCE_HEALTH_ENABLED", True)
SOURCE_HEALTH_QUICK_INTERVAL_HOURS = _positive_int("SOURCE_HEALTH_QUICK_INTERVAL_HOURS", 24)
SOURCE_HEALTH_QUICK_RECHECK_DAYS = _nonnegative_int("SOURCE_HEALTH_QUICK_RECHECK_DAYS", 7)
SOURCE_HEALTH_PROBE_WORKERS = min(8, _positive_int("SOURCE_HEALTH_PROBE_WORKERS", 2))
SOURCE_HEALTH_PROBE_TIMEOUT_SECONDS = min(
    60, _positive_int("SOURCE_HEALTH_PROBE_TIMEOUT_SECONDS", 30)
)
SOURCE_HEALTH_SETTLE_MINUTES = _nonnegative_int("SOURCE_HEALTH_SETTLE_MINUTES", 60)
SOURCE_HEALTH_CONFIRM_MINUTES = _nonnegative_int("SOURCE_HEALTH_CONFIRM_MINUTES", 60)
SOURCE_HEALTH_OUTAGE_PERCENT = min(
    100, _positive_int("SOURCE_HEALTH_OUTAGE_PERCENT", 10)
)
SOURCE_HEALTH_DEEP_PER_HOUR = _nonnegative_int("SOURCE_HEALTH_DEEP_PER_HOUR", 4)
SOURCE_HEALTH_DEEP_WINDOW = _daily_window("SOURCE_HEALTH_DEEP_WINDOW")
SOURCE_HEALTH_DEEP_RECHECK_DAYS = _positive_int("SOURCE_HEALTH_DEEP_RECHECK_DAYS", 180)
SOURCE_HEALTH_AUTO_REDOWNLOAD = _bool_env("SOURCE_HEALTH_AUTO_REDOWNLOAD", False)
SOURCE_HEALTH_AUTO_DAILY_LIMIT = _nonnegative_int("SOURCE_HEALTH_AUTO_DAILY_LIMIT", 5)
SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS = _positive_int(
    "SOURCE_HEALTH_UNAVAILABLE_RETRY_DAYS", 7
)
SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS = _positive_int(
    "SOURCE_HEALTH_REDOWNLOAD_TIMEOUT_HOURS", 12
)
# Channel watch: run the second availability check 24 hours after a channel
# reads terminated or deleted, slowly recheck every channel, and alert when a
# channel is confirmed gone. Automatic folder labelling is a separate opt-in.
CHANNEL_WATCH_ENABLED = _bool_env("CHANNEL_WATCH_ENABLED", True)
CHANNEL_WATCH_RECHECK_DAYS = _nonnegative_int("CHANNEL_WATCH_RECHECK_DAYS", 7)
CHANNEL_WATCH_AUTO_LABEL = _bool_env("CHANNEL_WATCH_AUTO_LABEL", False)
CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT = _nonnegative_int(
    "CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT", 5
)
# Wayback name lookup for recovered channels. How many archived channel pages
# to read per lookup, how many single video pages to look for per run, and
# how long to wait between requests to the Internet Archive.
WAYBACK_CHANNEL_CAPTURES = min(40, _positive_int("WAYBACK_CHANNEL_CAPTURES", 12))
WAYBACK_VIDEO_LOOKUP_LIMIT = min(2000, _nonnegative_int("WAYBACK_VIDEO_LOOKUP_LIMIT", 200))
WAYBACK_REQUEST_PAUSE_SECONDS = _nonnegative_float("WAYBACK_REQUEST_PAUSE_SECONDS", 1.5)
# Optional outbound alert. The URL often carries a secret token, so it is
# never logged and never returned by the API.
SOURCE_HEALTH_WEBHOOK_URL = os.getenv("SOURCE_HEALTH_WEBHOOK_URL", "").strip()
SOURCE_HEALTH_WEBHOOK_FORMAT = _webhook_format()

HEADERS = {"Authorization": f"Token {API_TOKEN}"} if API_TOKEN else {}

# Static folder shipped by the Astro build — resolved relative to repo root,
# not the cwd, so the entry script can be invoked from anywhere.
_PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = _PACKAGE_DIR.parent
STATIC_FOLDER = str(REPO_ROOT / "ui" / "dist")
