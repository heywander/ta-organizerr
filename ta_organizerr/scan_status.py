"""How the last library scan ended, kept in memory for diagnostics.

A scan that stops early leaves TubeSorter's records as the previous scan wrote
them. Nothing else remembers that it happened once the log has scrolled on.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

_lock = threading.Lock()
_last: dict[str, Any] | None = None
_last_finished: str | None = None


def record(error: str | None) -> None:
    """Note a scan's outcome; ``error`` is ``None`` when it ran to the end."""
    global _last, _last_finished
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _lock:
        _last = {"ended_at": now, "finished": error is None, "error": error}
        if error is None:
            _last_finished = now


def last() -> dict[str, Any]:
    """The last outcome since this server started, and the last full scan."""
    with _lock:
        if _last is None:
            return {"state": "none_since_start", "last_finished_at": None}
        return {
            "state": "finished" if _last["finished"] else "stopped_early",
            **_last,
            "last_finished_at": _last_finished,
        }


def reset_for_tests() -> None:
    global _last, _last_finished
    with _lock:
        _last = None
        _last_finished = None
