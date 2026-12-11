"""Wayback name lookup for recovered channels: start, watch, accept."""
from __future__ import annotations

from flask import Blueprint, jsonify, request, session

from .. import wayback
from ..auth import requires_auth


bp = Blueprint("wayback", __name__, url_prefix="/api/recovery/wayback")


def _actor() -> str:
    return str(session.get("username") or "authenticated user")


@bp.errorhandler(wayback.WaybackError)
def _handle(exc: wayback.WaybackError):
    return jsonify({"error": str(exc)}), exc.status


@bp.get("/channels/<channel_id>")
@requires_auth
def api_wayback_lookup(channel_id: str):
    case_id = (request.args.get("case") or "").strip()
    if case_id and (not case_id.isalnum() or len(case_id) > 80):
        raise wayback.WaybackError("Not a case ID")
    return jsonify(wayback.get_lookup(channel_id, case_id or None))


@bp.post("/channels/<channel_id>/lookup")
@requires_auth
def api_wayback_start(channel_id: str):
    return jsonify(wayback.start_lookup(channel_id, _actor())), 202


@bp.post("/channels/<channel_id>/cancel")
@requires_auth
def api_wayback_cancel(channel_id: str):
    return jsonify(wayback.cancel_lookup(channel_id))


@bp.post("/cases/<case_id>/apply")
@requires_auth
def api_wayback_apply(case_id: str):
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict) or not set(data).issubset({"item_ids"}):
        raise wayback.WaybackError("Only item_ids may be sent")
    item_ids = data.get("item_ids")
    if item_ids is not None and (
        not isinstance(item_ids, list)
        or len(item_ids) > 5000
        or not all(isinstance(item, str) and 0 < len(item) <= 80 for item in item_ids)
    ):
        raise wayback.WaybackError("item_ids must be a list of item IDs")
    if not isinstance(case_id, str) or not case_id.isalnum() or len(case_id) > 80:
        raise wayback.WaybackError("Not a case ID")
    return jsonify(wayback.apply_suggestions(case_id, _actor(), item_ids))
