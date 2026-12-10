"""Source health: damaged-download list, alerts, and re-download controls."""
from __future__ import annotations

import re

from flask import Blueprint, jsonify, request, session

from .. import source_health, ta_api
from ..auth import requires_auth
from ..utils import clamp_pagination, is_valid_youtube_id


bp = Blueprint("source_health", __name__, url_prefix="/api/source-health")


def _actor() -> str | None:
    return session.get("username")


def _error(exc: source_health.SourceHealthError):
    return jsonify({"error": str(exc)}), exc.status


def _valid_video(video_id: str):
    if not is_valid_youtube_id(video_id):
        return jsonify({"error": "Not a video ID"}), 400
    return None


# A channel is named by its folder: one plain path component, never a path.
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _valid_channel(channel_id: str):
    if not _CHANNEL_RE.fullmatch(channel_id):
        return jsonify({"error": "Not a channel ID"}), 400
    return None


@bp.route("/overview", methods=["GET"])
@requires_auth
def api_overview():
    return jsonify(source_health.overview())


@bp.route("/videos", methods=["GET"])
@requires_auth
def api_videos():
    page, per_page = clamp_pagination(
        request.args.get("page"), request.args.get("per_page"), default_per_page=100
    )
    channel = (request.args.get("channel") or "").strip() or None
    if channel is not None:
        invalid = _valid_channel(channel)
        if invalid:
            return invalid
    try:
        return jsonify(
            source_health.list_videos(
                (request.args.get("filter") or "attention").strip(), page, per_page, channel
            )
        )
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/channels", methods=["GET"])
@requires_auth
def api_channels():
    return jsonify({"channels": source_health.list_channels()})


@bp.route("/channels/<channel_id>/check", methods=["POST"])
@requires_auth
def api_channel_check(channel_id: str):
    invalid = _valid_channel(channel_id)
    if invalid:
        return invalid
    try:
        return jsonify(source_health.request_channel_check(channel_id, _actor())), 202
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/channels/<channel_id>/cancel-check", methods=["POST"])
@requires_auth
def api_channel_cancel_check(channel_id: str):
    invalid = _valid_channel(channel_id)
    if invalid:
        return invalid
    try:
        return jsonify(source_health.cancel_channel_check(channel_id, _actor()))
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/settings", methods=["GET"])
@requires_auth
def api_get_settings():
    return jsonify(source_health.get_settings())


@bp.route("/settings", methods=["PUT"])
@requires_auth
def api_put_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("auto_redownload"), bool):
        return jsonify({"error": "auto_redownload must be true or false"}), 400
    try:
        return jsonify(
            source_health.set_auto_redownload(data["auto_redownload"], _actor())
        )
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/sweep", methods=["POST"])
@requires_auth
def api_sweep():
    if not source_health.request_sweep(force=True):
        return jsonify({"error": "A check of the source folder is already running"}), 409
    return jsonify({"started": True}), 202


@bp.route("/webhook/test", methods=["POST"])
@requires_auth
def api_webhook_test():
    delivered, problem = source_health.send_test_notification()
    if not delivered:
        return jsonify({"error": f"The test alert was not delivered: {problem}"}), 502
    return jsonify({"delivered": True})


@bp.route("/videos/<video_id>/recheck", methods=["POST"])
@requires_auth
def api_recheck(video_id: str):
    invalid = _valid_video(video_id)
    if invalid:
        return invalid
    try:
        return jsonify({"video": source_health.request_recheck(video_id)})
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/videos/<video_id>/dismiss", methods=["POST"])
@requires_auth
def api_dismiss(video_id: str):
    invalid = _valid_video(video_id)
    if invalid:
        return invalid
    data = request.get_json(silent=True)
    dismissed = True
    if isinstance(data, dict) and "dismissed" in data:
        if not isinstance(data["dismissed"], bool):
            return jsonify({"error": "dismissed must be true or false"}), 400
        dismissed = data["dismissed"]
    try:
        return jsonify({"video": source_health.dismiss(video_id, dismissed)})
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/videos/<video_id>/redownload", methods=["POST"])
@requires_auth
def api_redownload(video_id: str):
    invalid = _valid_video(video_id)
    if invalid:
        return invalid
    supported, reason, _version = ta_api.redownload_support()
    if not supported:
        return jsonify({"error": reason or "TubeArchivist does not support re-download"}), 409
    try:
        attempt = source_health.request_redownload(
            video_id, trigger="manual", actor=_actor()
        )
    except source_health.SourceHealthError as exc:
        return _error(exc)
    return jsonify({"redownload": attempt}), 202


def _attempt_action(redownload_id: str, action):
    if not redownload_id.isalnum() or len(redownload_id) > 64:
        return jsonify({"error": "Not a re-download ID"}), 400
    try:
        return jsonify({"redownload": action(redownload_id, _actor())})
    except source_health.SourceHealthError as exc:
        return _error(exc)


@bp.route("/redownloads/<redownload_id>/cancel", methods=["POST"])
@requires_auth
def api_cancel(redownload_id: str):
    return _attempt_action(redownload_id, source_health.cancel_redownload)


@bp.route("/redownloads/<redownload_id>/accept", methods=["POST"])
@requires_auth
def api_accept(redownload_id: str):
    return _attempt_action(redownload_id, source_health.accept_replacement)


@bp.route("/redownloads/<redownload_id>/delete-backup", methods=["POST"])
@requires_auth
def api_delete_backup(redownload_id: str):
    return _attempt_action(redownload_id, source_health.delete_backup)
