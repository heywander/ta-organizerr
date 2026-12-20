"""Names from saved folder listings: see what is waiting, import a listing."""
from __future__ import annotations

from flask import Blueprint, jsonify, request, session

from .. import saved_names
from ..auth import requires_auth


bp = Blueprint("saved_names", __name__, url_prefix="/api/recovery/saved-names")


@bp.errorhandler(saved_names.SavedNamesError)
def _handle(exc: saved_names.SavedNamesError):
    return jsonify({"error": str(exc)}), exc.status


@bp.get("")
@requires_auth
def api_saved_names():
    return jsonify(saved_names.overview())


@bp.post("/import")
@requires_auth
def api_saved_names_import():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"file"}:
        raise saved_names.SavedNamesError("Send the name of one listing file as \"file\"")
    actor = str(session.get("username") or "authenticated user")
    return jsonify(saved_names.import_listing(data["file"], actor=actor))
