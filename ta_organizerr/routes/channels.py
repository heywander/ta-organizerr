"""Channel listing and per-channel video lookup."""
from __future__ import annotations

from pathlib import Path

from flask import Blueprint, jsonify, request, session

from .. import channel_layout
from ..auth import requires_auth
from ..config import SOURCE_DIR
from ..db import get_db
from ..ta_api import MetadataFetchError, fetch_all_metadata
from ..utils import path_in_allowed_tree


bp = Blueprint("channels", __name__, url_prefix="/api/channels")


@bp.route("", methods=["GET"])
@requires_auth
def api_get_channels():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT channel FROM videos WHERE channel IS NOT NULL ORDER BY channel ASC"
        ).fetchall()
    channels = [row["channel"] for row in rows if row["channel"]]
    return jsonify(channels)


@bp.route("/identities", methods=["GET"])
@requires_auth
def api_get_channel_identities():
    """Every channel ID with its folder, name history, and pending rename."""
    identities = channel_layout.list_channel_identities()
    return jsonify({
        "channels": identities,
        "renamed_count": sum(1 for item in identities if item["renamed"]),
        "shared_name_count": sum(1 for item in identities if item["shares_name"]),
        "rename_policy": channel_layout.CHANNEL_RENAME_POLICY,
    })


@bp.route("/identities/<channel_id>/apply-name", methods=["POST"])
@requires_auth
def api_apply_channel_name(channel_id: str):
    try:
        result = channel_layout.apply_upstream_name(
            channel_id, actor=session.get("username")
        )
    except channel_layout.ChannelLayoutError as exc:
        return jsonify({"error": str(exc)}), exc.status
    return jsonify(result)


@bp.route("/videos", methods=["GET"])
@requires_auth
def api_get_channel_videos():
    channel_name = (request.args.get("channel") or "").strip()
    if not channel_name:
        return jsonify({"error": "No channel name provided"}), 400

    try:
        video_map = fetch_all_metadata()
    except MetadataFetchError as exc:
        return jsonify({"error": str(exc)}), 502
    with get_db() as conn:
        rows = conn.execute(
            "SELECT video_id, title, symlink, is_live FROM videos WHERE channel = ? ORDER BY published DESC",
            (channel_name,),
        ).fetchall()

    videos = []
    for row in rows:
        vid_id = row["video_id"]
        meta = video_map.get(vid_id, {})
        entry_path = Path(row["symlink"]) if row["symlink"] else None
        videos.append({
            "video_id": vid_id,
            "title": row["title"],
            "path": row["symlink"],
            "filename": Path(row["symlink"]).name if row["symlink"] else meta.get("title"),
            "source_path": meta.get("filesystem_path"),
            "ta_source": meta.get("channel_name", channel_name),
            "is_live": bool(row["is_live"]) if "is_live" in row.keys() else False,
            "requires_destruct": bool(
                entry_path and path_in_allowed_tree(entry_path, (SOURCE_DIR,))
            ),
        })
    return jsonify(videos)
