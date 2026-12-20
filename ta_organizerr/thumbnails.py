"""Original video pictures kept beside TubeSorter's data.

TubeArchivist stores each video's YouTube thumbnail as
``videos/<first character of the ID, lowercased>/<id>.jpg`` in its cache. A
backup of that cache outlives the video's record, so the pictures can be put
in ``DATA_DIR/thumbnails/`` in the same layout. They are shown next to a
video that has lost its name, which is often enough to recognise it, and go
back to TubeArchivist with the video instead of a frame taken from it.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from .config import DATA_DIR
from .utils import is_valid_youtube_id

THUMBNAILS_DIR = DATA_DIR / "thumbnails"


def saved_thumbnail(video_id: object) -> Path | None:
    """The saved picture for exactly this video ID, or ``None``.

    The ID is checked before it is used as a file name, and only a plain,
    non-empty file inside the folder is returned, never a link.
    """
    if not isinstance(video_id, str) or not is_valid_youtube_id(video_id):
        return None
    for candidate in (
        THUMBNAILS_DIR / video_id[0].lower() / f"{video_id}.jpg",
        THUMBNAILS_DIR / f"{video_id}.jpg",
    ):
        try:
            state = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(state.st_mode) and state.st_size > 0:
            return candidate
    return None
