"""Static page serving with extension whitelist + SPA-style page handlers."""
from __future__ import annotations

import re
from urllib.parse import urlencode

from flask import (
    Blueprint,
    abort,
    current_app,
    redirect,
    request,
    send_from_directory,
    session,
)

from ..auth import admin_exists, requires_auth


bp = Blueprint("pages", __name__)


_ALLOWED_STATIC_EXTENSIONS = {
    ".js", ".css", ".map", ".json",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".avif",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".txt", ".xml", ".webmanifest",
}


def _send(static_relative: str):
    return send_from_directory(
        current_app.config["STATIC_BUILD_FOLDER"],
        static_relative,
    )


# Every signed-in page: its address and the built file that serves it.
_PAGES = {
    "/health": "health/index.html",
    "/health/links": "health/links/index.html",
    "/health/availability": "health/availability/index.html",
    "/recovery": "recovery/index.html",
    "/recovery/salvage": "recovery/salvage/index.html",
    "/maintenance": "maintenance/index.html",
    "/maintenance/channels": "maintenance/channels/index.html",
    "/maintenance/hidden": "maintenance/hidden/index.html",
    "/maintenance/transcode": "maintenance/transcode/index.html",
    "/maintenance/log": "maintenance/log/index.html",
}

# Addresses from before the pages were grouped into areas. Bookmarks and
# links in old alerts keep working; the query string travels with them.
_MOVED = {
    "/reconciliation": "/health/links",
    "/availability": "/health/availability",
    "/salvage": "/recovery/salvage",
    "/transcode": "/maintenance/transcode",
}

_RECOVERY_TAB_RE = re.compile(r"^[a-z]{1,20}$")


@bp.route("/")
def index():
    # Auth-gate manually so we can also short-circuit to /setup when no admin exists.
    if not admin_exists():
        return redirect("/setup")
    if not session.get("logged_in"):
        return redirect("/login")
    # Recovery used to open over the library page as /?recovery=<tab>.
    old_tab = request.args.get("recovery")
    if old_tab is not None:
        if _RECOVERY_TAB_RE.fullmatch(old_tab):
            return redirect("/recovery?" + urlencode({"tab": old_tab}))
        return redirect("/recovery")
    return _send("index.html")


@bp.route("/login")
def login_page():
    if not admin_exists():
        return redirect("/setup")
    return _send("login/index.html")


@bp.route("/setup")
def setup_page():
    if admin_exists():
        return redirect("/login")
    return _send("setup/index.html")


def _page_view(static_relative: str):
    @requires_auth
    def view():
        return _send(static_relative)

    return view


def _moved_view(new_path: str):
    def view():
        query = request.query_string.decode("utf-8", "replace")
        return redirect(f"{new_path}?{query}" if query else new_path)

    return view


for _path, _file in _PAGES.items():
    bp.add_url_rule(_path, endpoint="page:" + _path, view_func=_page_view(_file))

for _old, _new in _MOVED.items():
    bp.add_url_rule(_old, endpoint="moved:" + _old, view_func=_moved_view(_new))


@bp.route("/<path:path>")
def static_assets(path):
    """Catch-all for built static files. Whitelist by extension."""
    suffix = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path else ""
    if suffix not in _ALLOWED_STATIC_EXTENSIONS:
        abort(404)
    return _send(path)
