"""Channel folder identity keyed by the exact channel ID.

A channel's display name is not an identity: two different channels can use
the same name, and one channel can change its name at any time.  This module
gives every ``UC...`` channel ID its own persisted folder component so that

* two channels with the same name never share a folder; the incumbent keeps
  the plain name and each later channel gets ``Name [UC...]``;
* an upstream rename does not silently move a library folder.  The folder
  stays where it is (``CHANNEL_RENAME_POLICY=pin``) until an administrator
  applies the new name, or follows automatically with ``follow``;
* a hidden channel stays hidden when its name changes, because the hidden
  list is bound to channel IDs the first time a hidden name is seen.

Nothing here touches the filesystem.  The scanner consumes the persisted
components and re-links through its existing create-then-retire path.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import availability, channel_designation
from . import db as db_module
from .config import CHANNEL_RENAME_POLICY, HIDDEN_DIR, TARGET_DIR
from .db import get_db
from .logging_util import log
from .utils import channel_component, sanitize


_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


class ChannelLayoutError(RuntimeError):
    """Operator-facing layout failure with an HTTP-compatible status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class ChannelLayout:
    """The identity decisions one scan must honor."""

    names: dict[str, str] = field(default_factory=dict)
    hidden_ids: set[str] = field(default_factory=set)
    hidden_names: set[str] = field(default_factory=set)
    legacy_hidden_names: set[str] = field(default_factory=set)
    hidden_components: set[str] = field(default_factory=set)
    renamed: list[dict[str, Any]] = field(default_factory=list)
    disambiguated: list[dict[str, Any]] = field(default_factory=list)


def disambiguated_component(component: str, channel_id: str) -> str:
    """Folder name for a channel whose plain name belongs to another ID."""
    return f"{component} [{channel_id}]"


def seen_channels(video_map: dict[str, dict]) -> dict[str, str]:
    """Return ``{channel_id: current name}`` from TubeArchivist metadata."""
    names: dict[str, Counter[str]] = {}
    for metadata in video_map.values():
        if not isinstance(metadata, dict):
            continue
        channel_id = metadata.get("channel_id")
        if not isinstance(channel_id, str) or _CHANNEL_ID_RE.fullmatch(channel_id) is None:
            continue
        name = str(metadata.get("channel_name") or channel_id)
        names.setdefault(channel_id, Counter())[name] += 1
    return {
        channel_id: sorted(counter.items(), key=lambda item: (-item[1], item[0]))[0][0]
        for channel_id, counter in names.items()
    }


def _final_component(row: sqlite3.Row) -> str | None:
    stored = row["storage_component"]
    if not isinstance(stored, str) or not stored:
        return None
    designation = row["designation"] if row["designation_confirmed_at"] else None
    try:
        return channel_designation.resolve_channel_component(
            row["display_name"] or row["channel_id"],
            provenance=row["provenance"],
            designation=designation,
            persisted_component=stored,
        )
    except channel_designation.ChannelDesignationError:
        return stored


def _claims(conn: sqlite3.Connection) -> dict[str, str]:
    """Map every folder component already promised to a channel ID."""
    claims: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT channel_id, display_name, provenance, storage_component,
               designation, designation_confirmed_at
        FROM channel_identities WHERE storage_component IS NOT NULL
        ORDER BY created_at, channel_id
        """
    ):
        for component in (row["storage_component"], _final_component(row)):
            if isinstance(component, str) and component:
                claims.setdefault(component, row["channel_id"])
    for row in conn.execute(
        "SELECT source_channel_id, target_component FROM recovered_channel_cases"
    ):
        claims.setdefault(row["target_component"], row["source_channel_id"])
    return claims


def _top_component(path: object, roots: Iterable[Path]) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    candidate = Path(os.path.abspath(path))
    for root in roots:
        try:
            relative = candidate.relative_to(Path(os.path.abspath(root)))
        except ValueError:
            continue
        if relative.parts:
            return relative.parts[0]
    return None


def _linked_components(
    conn: sqlite3.Connection,
    channel_ids: Iterable[str],
    roots: Iterable[Path],
) -> dict[str, Counter[str]]:
    """Count the folders that currently hold each channel's database-owned links."""
    wanted = sorted(set(channel_ids))
    result: dict[str, Counter[str]] = {}
    roots = tuple(roots)
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""
            SELECT channel_id, symlink FROM videos
            WHERE symlink IS NOT NULL AND channel_id IN ({placeholders})
            """,
            chunk,
        ):
            component = _top_component(row["symlink"], roots)
            if component is not None:
                result.setdefault(row["channel_id"], Counter())[component] += 1
    return result


def _assign_component(
    channel_id: str,
    name: str,
    claims: dict[str, str],
) -> tuple[str, bool]:
    """Pick a folder for ``channel_id`` without taking another ID's folder."""
    default = channel_component(name)
    holder = claims.get(default)
    if holder is None or holder == channel_id:
        claims[default] = channel_id
        return default, False
    component = disambiguated_component(default, channel_id)
    claims[component] = channel_id
    return component, True


def _pin(
    conn: sqlite3.Connection,
    channel_id: str,
    name: str,
    component: str,
    *,
    bump_revision: bool = False,
) -> None:
    conn.execute(
        f"""
        UPDATE channel_identities
        SET storage_component = ?, storage_name = ?,
            {"revision = revision + 1," if bump_revision else ""}
            updated_at = CURRENT_TIMESTAMP
        WHERE channel_id = ?
        """,
        (component, name, channel_id),
    )


def _record_event(
    conn: sqlite3.Connection,
    channel_id: str,
    actor: str,
    event: str,
    details: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO availability_designation_events
            (channel_id, actor, event, details_json)
        VALUES (?, ?, ?, ?)
        """,
        (
            channel_id,
            actor,
            event,
            json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        ),
    )


def _can_follow_rename(row: sqlite3.Row) -> bool:
    return (
        row["provenance"] != "recovered"
        and row["designation"] == "none"
        and not row["designation_confirmed_at"]
    )


def _sync_hidden(
    conn: sqlite3.Connection,
    names: dict[str, str],
) -> tuple[set[str], set[str], set[str]]:
    """Bind hidden names to channel IDs and carry them across renames."""
    hidden_names = {
        row["channel_name"]
        for row in conn.execute("SELECT channel_name FROM hidden_channels")
    }
    bound = {
        row["channel_id"]: row["channel_name"]
        for row in conn.execute(
            "SELECT channel_id, channel_name FROM hidden_channel_ids"
        )
    }
    vacated: set[str] = set()
    for channel_id, bound_name in sorted(bound.items()):
        if bound_name not in hidden_names:
            # The name was unhidden by an older build that did not know about
            # bindings. Honor that decision instead of resurrecting it.
            conn.execute(
                "DELETE FROM hidden_channel_ids WHERE channel_id = ?", (channel_id,)
            )
            del bound[channel_id]
            continue
        current = names.get(channel_id)
        if current is None or current == bound_name:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO hidden_channels (channel_name) VALUES (?)",
            (current,),
        )
        conn.execute(
            "UPDATE hidden_channel_ids SET channel_name = ? WHERE channel_id = ?",
            (current, channel_id),
        )
        hidden_names.add(current)
        bound[channel_id] = current
        vacated.add(bound_name)
        log(
            f"🙈 Hidden channel {channel_id} was renamed "
            f"{bound_name!r} -> {current!r}; it stays hidden."
        )
    for old_name in sorted(vacated):
        if old_name in bound.values():
            continue
        conn.execute("DELETE FROM hidden_channels WHERE channel_name = ?", (old_name,))
        hidden_names.discard(old_name)

    # A hidden name without any binding is still only a name. Bind it to every
    # channel that carries it right now; once bound, a later channel reusing
    # the name is a different channel and is not hidden implicitly.
    unbound_names = hidden_names - set(bound.values())
    for channel_id, name in sorted(names.items()):
        if name in unbound_names and channel_id not in bound:
            conn.execute(
                "INSERT OR IGNORE INTO hidden_channel_ids (channel_id, channel_name) "
                "VALUES (?, ?)",
                (channel_id, name),
            )
            bound[channel_id] = name
    legacy = hidden_names - set(bound.values())
    return set(bound), hidden_names, legacy


def plan_channel_layout(
    video_map: dict[str, dict],
    *,
    managed_roots: Iterable[Path] | None = None,
    rename_policy: str | None = None,
) -> ChannelLayout:
    """Persist per-ID folder decisions for one scan and report what changed."""
    roots = tuple(managed_roots) if managed_roots is not None else (TARGET_DIR, HIDDEN_DIR)
    policy = rename_policy or CHANNEL_RENAME_POLICY
    names = seen_channels(video_map)
    layout = ChannelLayout(names=names)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        availability.upsert_metadata_identities(conn, video_map)
        for channel_id, name in names.items():
            conn.execute(
                """
                INSERT INTO channel_name_history (channel_id, name) VALUES (?, ?)
                ON CONFLICT(channel_id, name)
                DO UPDATE SET last_seen_at = CURRENT_TIMESTAMP
                """,
                (channel_id, name),
            )
        registry = {
            row["channel_id"]: row
            for row in conn.execute("SELECT * FROM channel_identities")
        }
        claims = _claims(conn)

        # Channels that already own a folder keep it. A changed upstream name
        # is reported, and only re-links when the policy says to follow.
        for channel_id in sorted(names):
            row = registry.get(channel_id)
            if row is None or not row["storage_component"]:
                continue
            if row["provenance"] == "recovered":
                continue
            name = names[channel_id]
            if row["storage_name"] is None:
                conn.execute(
                    "UPDATE channel_identities SET storage_name = ? WHERE channel_id = ?",
                    (name, channel_id),
                )
                continue
            if row["storage_name"] == name:
                continue
            if policy == "follow" and _can_follow_rename(row):
                component, was_disambiguated = _assign_component(channel_id, name, claims)
                _pin(conn, channel_id, name, component, bump_revision=True)
                _record_event(conn, channel_id, "scan", "channel_upstream_name_applied", {
                    "previous_name": row["storage_name"],
                    "current_name": name,
                    "previous_component": row["storage_component"],
                    "component": component,
                    "policy": "follow",
                })
                log(
                    f"🔁 Channel {channel_id} was renamed {row['storage_name']!r} -> "
                    f"{name!r}; re-linking under {component!r}."
                )
                if was_disambiguated:
                    layout.disambiguated.append({
                        "channel_id": channel_id, "name": name, "component": component,
                    })
                continue
            layout.renamed.append({
                "channel_id": channel_id,
                "previous_name": row["storage_name"],
                "current_name": name,
                "component": row["storage_component"],
            })
            log(
                f"📌 Channel {channel_id} was renamed {row['storage_name']!r} -> "
                f"{name!r}; its folder stays {row['storage_component']!r} until "
                "the new name is applied."
            )

        # Channels without a folder yet. When several want the same plain
        # name, the one whose links already live there keeps it.
        unpinned = [
            channel_id
            for channel_id in names
            if registry.get(channel_id) is None
            or not registry[channel_id]["storage_component"]
        ]
        linked = _linked_components(conn, unpinned, roots)

        def incumbent_order(channel_id: str) -> tuple[int, str, str]:
            default = channel_component(names[channel_id])
            row = registry.get(channel_id)
            created = str(row["created_at"] or "") if row is not None else ""
            return (
                -linked.get(channel_id, Counter()).get(default, 0),
                created or "9999",
                channel_id,
            )

        for channel_id in sorted(unpinned, key=incumbent_order):
            name = names[channel_id]
            component, was_disambiguated = _assign_component(channel_id, name, claims)
            _pin(conn, channel_id, name, component)
            if was_disambiguated:
                layout.disambiguated.append({
                    "channel_id": channel_id, "name": name, "component": component,
                })
                log(
                    f"👥 Channel {channel_id} shares the name {name!r} with another "
                    f"channel; it is stored as {component!r}."
                )

        hidden_ids, hidden_names, legacy = _sync_hidden(conn, names)
        layout.hidden_ids = hidden_ids
        layout.hidden_names = hidden_names
        layout.legacy_hidden_names = legacy

        # Every folder that must stay out of the public root: the pinned
        # folder of each hidden ID, plus any folder still holding its links
        # (for example the old folder between a rename and its re-link).
        if hidden_ids:
            pinned_hidden: set[str] = set()
            for row in conn.execute("SELECT * FROM channel_identities"):
                if row["channel_id"] not in hidden_ids:
                    continue
                for component in (row["storage_component"], _final_component(row)):
                    if isinstance(component, str) and component:
                        layout.hidden_components.add(component)
                        pinned_hidden.add(row["channel_id"])
            for counter in _linked_components(conn, hidden_ids, roots).values():
                layout.hidden_components.update(counter)
            for row in conn.execute(
                "SELECT channel_id, channel_name FROM hidden_channel_ids"
            ):
                if row["channel_id"] in pinned_hidden:
                    continue
                # Never scanned since binding: fall back to the name layout.
                layout.hidden_components.add(channel_component(row["channel_name"]))
                layout.hidden_components.add(sanitize(row["channel_name"]))
        conn.commit()
    return layout


def _identity_row(
    row: sqlite3.Row,
    history: dict[str, list[str]],
    hidden_ids: set[str],
) -> dict[str, Any]:
    channel_id = row["channel_id"]
    display_name = row["display_name"] or channel_id
    component = _final_component(row)
    storage_name = row["storage_name"]
    renamed = bool(
        component
        and storage_name is not None
        and row["provenance"] != "recovered"
        and storage_name != display_name
    )
    can_apply = bool(renamed and _can_follow_rename(row))
    blocked_reason = None
    if renamed and not can_apply:
        blocked_reason = (
            "A designated channel keeps its designated folder."
        )
    return {
        "channel_id": channel_id,
        "display_name": display_name,
        "provenance": row["provenance"],
        "designation": row["designation"],
        "folder": component,
        "folder_name": storage_name,
        "renamed": renamed,
        "can_apply_name": can_apply,
        "apply_blocked_reason": blocked_reason,
        "disambiguated": bool(component and f"[{channel_id}]" in component),
        "hidden": channel_id in hidden_ids,
        "previous_names": [
            name for name in history.get(channel_id, []) if name != display_name
        ],
    }


def list_channel_identities() -> list[dict[str, Any]]:
    """Describe every channel ID's folder, name history, and pending rename."""
    with get_db() as conn:
        history: dict[str, list[str]] = {}
        for row in conn.execute(
            "SELECT channel_id, name FROM channel_name_history "
            "ORDER BY channel_id, first_seen_at, name"
        ):
            history.setdefault(row["channel_id"], []).append(row["name"])
        hidden_ids = {
            row["channel_id"]
            for row in conn.execute("SELECT channel_id FROM hidden_channel_ids")
        }
        rows = conn.execute(
            "SELECT * FROM channel_identities ORDER BY display_name COLLATE NOCASE, channel_id"
        ).fetchall()
    result = [_identity_row(row, history, hidden_ids) for row in rows]
    name_counts = Counter(item["display_name"] for item in result)
    for item in result:
        item["shares_name"] = name_counts[item["display_name"]] > 1
    return result


def apply_upstream_name(channel_id: str, actor: str | None = None) -> dict[str, Any]:
    """Re-pin a renamed channel to the folder its current name maps to.

    Only the registry changes here. The next scan creates the links under the
    new folder and then retires the database-owned links in the old one,
    exactly as it does for any other layout change.
    """
    if not isinstance(channel_id, str) or _CHANNEL_ID_RE.fullmatch(channel_id) is None:
        raise ChannelLayoutError("channel_id must be an exact 24-character UC channel ID")
    try:
        with channel_designation.designation_mutation_guard(
            journal_dir=db_module.DB_PATH.parent / "channel-designation-journals"
        ):
            with get_db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM channel_identities WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                if row is None:
                    raise ChannelLayoutError("Channel identity not found", 404)
                name = row["display_name"]
                if not row["storage_component"] or row["storage_name"] is None:
                    raise ChannelLayoutError(
                        "This channel has no pinned folder yet; run a scan first", 409
                    )
                if row["provenance"] == "recovered":
                    raise ChannelLayoutError(
                        "Rename a recovered channel from its recovery case", 409
                    )
                if not _can_follow_rename(row):
                    raise ChannelLayoutError(
                        "A designated channel keeps its designated folder", 409
                    )
                if not isinstance(name, str) or not name or name == row["storage_name"]:
                    raise ChannelLayoutError(
                        "The folder already matches the current channel name", 409
                    )
                claims = _claims(conn)
                component, was_disambiguated = _assign_component(channel_id, name, claims)
                if component == row["storage_component"]:
                    conn.execute(
                        "UPDATE channel_identities SET storage_name = ? WHERE channel_id = ?",
                        (name, channel_id),
                    )
                else:
                    _pin(conn, channel_id, name, component, bump_revision=True)
                _record_event(
                    conn,
                    channel_id,
                    str(actor or "unknown")[:120],
                    "channel_upstream_name_applied",
                    {
                        "previous_name": row["storage_name"],
                        "current_name": name,
                        "previous_component": row["storage_component"],
                        "component": component,
                        "policy": "manual",
                    },
                )
                conn.commit()
    except channel_designation.ChannelDesignationError as exc:
        raise ChannelLayoutError(str(exc), exc.status) from exc
    log(
        f"🔁 Channel {channel_id} will be re-linked as {component!r} "
        f"(was {row['storage_component']!r}) on the next scan."
    )
    return {
        "channel_id": channel_id,
        "previous_component": row["storage_component"],
        "component": component,
        "disambiguated": was_disambiguated,
        "applies_on_next_scan": component != row["storage_component"],
    }
