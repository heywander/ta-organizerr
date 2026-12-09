from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from ta_organizerr import channel_layout, db, media_reservations, symlinks
from ta_organizerr.routes import channels as channel_routes
from ta_organizerr.routes import hidden as hidden_routes


FIRST = "UC" + "a" * 22
SECOND = "UC" + "b" * 22
THIRD = "UC" + "c" * 22
VIDEO_A = "AAAAAAAAAAA"
VIDEO_B = "BBBBBBBBBBB"
VIDEO_C = "CCCCCCCCCCC"
VIDEO_D = "DDDDDDDDDDD"


class ChannelLayoutTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.target = self.base / "target"
        self.hidden = self.base / "hidden"
        self.source = self.base / "source"
        for path in (self.data, self.target, self.hidden, self.source):
            path.mkdir()
        self.patchers = (
            patch.object(db, "DB_PATH", self.data / "videos.db"),
            patch.object(symlinks, "SOURCE_DIR", self.source),
            patch.object(symlinks, "TARGET_DIR", self.target),
            patch.object(symlinks, "HIDDEN_DIR", self.hidden),
            patch.object(symlinks, "HOST_SOURCE_BASE", self.source),
        )
        for patcher in self.patchers:
            patcher.start()
        db.init_db()
        media_reservations._reset_reservations_for_tests()
        self.metadata: dict[str, dict] = {}

    def tearDown(self) -> None:
        media_reservations._reset_reservations_for_tests()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temporary.cleanup()

    def add_video(self, video_id: str, channel_id: str, channel_name: str) -> None:
        folder = self.source / channel_id
        folder.mkdir(exist_ok=True)
        (folder / f"{video_id}.mp4").write_bytes(b"media-" + video_id.encode())
        self.metadata[video_id] = {
            "title": f"Title {video_id[0]}",
            "channel_name": channel_name,
            "channel_id": channel_id,
            "published": "2026-01-01",
            "is_live": False,
        }

    def rename(self, channel_id: str, channel_name: str) -> None:
        for metadata in self.metadata.values():
            if metadata["channel_id"] == channel_id:
                metadata["channel_name"] = channel_name

    def scan(self, policy: str | None = None) -> None:
        patches = [patch.object(symlinks, "fetch_all_metadata", return_value=self.metadata)]
        if policy is not None:
            patches.append(patch.object(channel_layout, "CHANNEL_RENAME_POLICY", policy))
        for item in patches:
            item.start()
        try:
            self.assertIsNone(symlinks.process_videos())
        finally:
            for item in reversed(patches):
                item.stop()

    def link(self, root: Path, component: str, video_id: str) -> Path:
        return root / component / f"2026-01-01 - Title {video_id[0]}" / "video.mp4"

    def folder_of(self, channel_id: str) -> str | None:
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT storage_component FROM channel_identities WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return row["storage_component"] if row else None

    def hide(self, name: str) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO hidden_channels (channel_name) VALUES (?)", (name,)
            )
            conn.commit()

    def identity(self, channel_id: str) -> dict:
        return next(
            item
            for item in channel_layout.list_channel_identities()
            if item["channel_id"] == channel_id
        )


class SameNameChannelTests(ChannelLayoutTestCase):
    def test_two_channels_with_one_name_get_separate_stable_folders(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Same Name")
        self.add_video(VIDEO_B, SECOND, "Same Name")

        self.scan()

        plain = self.folder_of(FIRST)
        other = self.folder_of(SECOND)
        self.assertEqual({plain, other}, {"Same Name", f"Same Name [{SECOND}]"})
        self.assertTrue(self.link(self.target, plain, VIDEO_A).is_symlink())
        self.assertTrue(self.link(self.target, other, VIDEO_B).is_symlink())
        self.assertFalse(self.link(self.target, plain, VIDEO_B).exists())

        self.scan()
        self.assertEqual(self.folder_of(FIRST), plain)
        self.assertEqual(self.folder_of(SECOND), other)
        self.assertEqual(
            sorted(path.name for path in self.target.iterdir()),
            sorted([plain, other]),
        )

    def test_existing_channel_keeps_its_folder_when_a_namesake_appears(self) -> None:
        self.add_video(VIDEO_B, SECOND, "Same Name")
        self.scan()
        self.assertEqual(self.folder_of(SECOND), "Same Name")

        self.add_video(VIDEO_A, FIRST, "Same Name")
        self.scan()

        self.assertEqual(self.folder_of(SECOND), "Same Name")
        self.assertEqual(self.folder_of(FIRST), f"Same Name [{FIRST}]")
        self.assertTrue(self.link(self.target, "Same Name", VIDEO_B).is_symlink())
        self.assertTrue(
            self.link(self.target, f"Same Name [{FIRST}]", VIDEO_A).is_symlink()
        )
        self.assertTrue(self.identity(FIRST)["disambiguated"])
        self.assertTrue(self.identity(FIRST)["shares_name"])
        self.assertFalse(self.identity(SECOND)["disambiguated"])

    def test_previously_merged_folder_is_split_and_larger_channel_keeps_the_name(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Same Name")
        self.add_video(VIDEO_B, SECOND, "Same Name")
        self.add_video(VIDEO_C, SECOND, "Same Name")
        # Reproduce a library organized before folders were keyed by ID:
        # both channels are linked inside the one name-derived folder.
        with db.get_db() as conn:
            for video_id, channel_id in ((VIDEO_A, FIRST), (VIDEO_B, SECOND), (VIDEO_C, SECOND)):
                link = self.link(self.target, "Same Name", video_id)
                link.parent.mkdir(parents=True)
                link.symlink_to(self.source / channel_id / f"{video_id}.mp4")
                conn.execute(
                    """
                    INSERT INTO videos
                        (video_id, title, channel, channel_id, published, symlink, status)
                    VALUES (?, ?, 'Same Name', ?, '2026-01-01', ?, 'linked')
                    """,
                    (video_id, f"Title {video_id[0]}", channel_id, str(link)),
                )
            conn.commit()

        self.scan()

        self.assertEqual(self.folder_of(SECOND), "Same Name")
        self.assertEqual(self.folder_of(FIRST), f"Same Name [{FIRST}]")
        self.assertTrue(self.link(self.target, "Same Name", VIDEO_B).is_symlink())
        self.assertTrue(self.link(self.target, "Same Name", VIDEO_C).is_symlink())
        self.assertFalse(self.link(self.target, "Same Name", VIDEO_A).parent.exists())
        self.assertTrue(
            self.link(self.target, f"Same Name [{FIRST}]", VIDEO_A).is_symlink()
        )


class RenameProtectionTests(ChannelLayoutTestCase):
    def test_upstream_rename_keeps_the_folder_until_the_name_is_applied(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Old Name")
        self.scan()
        self.rename(FIRST, "New Name")

        self.scan()

        self.assertEqual(self.folder_of(FIRST), "Old Name")
        self.assertTrue(self.link(self.target, "Old Name", VIDEO_A).is_symlink())
        self.assertFalse((self.target / "New Name").exists())
        identity = self.identity(FIRST)
        self.assertTrue(identity["renamed"])
        self.assertTrue(identity["can_apply_name"])
        self.assertEqual(identity["display_name"], "New Name")
        self.assertEqual(identity["folder_name"], "Old Name")
        self.assertEqual(identity["previous_names"], ["Old Name"])

        result = channel_layout.apply_upstream_name(FIRST, actor="tester")
        self.assertEqual(result["component"], "New Name")
        self.assertTrue(result["applies_on_next_scan"])
        self.scan()

        self.assertTrue(self.link(self.target, "New Name", VIDEO_A).is_symlink())
        self.assertFalse((self.target / "Old Name").exists())
        self.assertFalse(self.identity(FIRST)["renamed"])
        with self.assertRaises(channel_layout.ChannelLayoutError) as caught:
            channel_layout.apply_upstream_name(FIRST, actor="tester")
        self.assertEqual(caught.exception.status, 409)

    def test_rename_onto_another_channels_name_never_merges_the_folders(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Alpha")
        self.add_video(VIDEO_B, SECOND, "Beta")
        self.scan()
        self.rename(SECOND, "Alpha")
        self.scan()
        self.assertEqual(self.folder_of(SECOND), "Beta")

        result = channel_layout.apply_upstream_name(SECOND, actor="tester")
        self.assertTrue(result["disambiguated"])
        self.scan()

        self.assertEqual(self.folder_of(FIRST), "Alpha")
        self.assertEqual(self.folder_of(SECOND), f"Alpha [{SECOND}]")
        self.assertTrue(self.link(self.target, "Alpha", VIDEO_A).is_symlink())
        self.assertFalse(self.link(self.target, "Alpha", VIDEO_B).exists())
        self.assertTrue(
            self.link(self.target, f"Alpha [{SECOND}]", VIDEO_B).is_symlink()
        )

    def test_vacated_name_taken_by_a_new_channel_does_not_reuse_the_pinned_folder(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Alpha")
        self.scan()
        self.rename(FIRST, "Renamed")
        self.add_video(VIDEO_B, SECOND, "Alpha")

        self.scan()

        self.assertEqual(self.folder_of(FIRST), "Alpha")
        self.assertEqual(self.folder_of(SECOND), f"Alpha [{SECOND}]")
        self.assertFalse(self.link(self.target, "Alpha", VIDEO_B).exists())

    def test_follow_policy_relinks_under_the_new_name_automatically(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Old Name")
        self.scan(policy="follow")
        self.rename(FIRST, "New Name")

        self.scan(policy="follow")

        self.assertEqual(self.folder_of(FIRST), "New Name")
        self.assertTrue(self.link(self.target, "New Name", VIDEO_A).is_symlink())
        self.assertFalse((self.target / "Old Name").exists())
        self.assertFalse(self.identity(FIRST)["renamed"])

    def test_designated_channel_keeps_its_folder_and_cannot_apply_a_new_name(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Old Name")
        self.scan()
        with db.get_db() as conn:
            conn.execute(
                """
                UPDATE channel_identities
                SET storage_component = 'Old Name [Terminated]', designation = 'terminated',
                    designation_confirmed_at = CURRENT_TIMESTAMP,
                    designation_confirmed_by = 'tester'
                WHERE channel_id = ?
                """,
                (FIRST,),
            )
            conn.commit()
        self.rename(FIRST, "New Name")

        self.scan(policy="follow")

        self.assertEqual(self.folder_of(FIRST), "Old Name [Terminated]")
        self.assertTrue(
            self.link(self.target, "Old Name [Terminated]", VIDEO_A).is_symlink()
        )
        identity = self.identity(FIRST)
        self.assertTrue(identity["renamed"])
        self.assertFalse(identity["can_apply_name"])
        with self.assertRaises(channel_layout.ChannelLayoutError):
            channel_layout.apply_upstream_name(FIRST, actor="tester")


class HiddenIdentityTests(ChannelLayoutTestCase):
    def hidden_names(self) -> list[str]:
        with db.get_db() as conn:
            return [
                row["channel_name"]
                for row in conn.execute(
                    "SELECT channel_name FROM hidden_channels ORDER BY channel_name"
                )
            ]

    def test_hidden_channel_stays_hidden_after_an_upstream_rename(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.hide("Private")
        self.scan()
        self.assertTrue(self.link(self.hidden, "Private", VIDEO_A).is_symlink())
        self.rename(FIRST, "Private Renamed")

        self.scan()

        self.assertTrue(self.link(self.hidden, "Private", VIDEO_A).is_symlink())
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(self.hidden_names(), ["Private Renamed"])
        self.assertTrue(self.identity(FIRST)["hidden"])

    def test_applying_a_new_name_to_a_hidden_channel_never_exposes_it(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.hide("Private")
        self.scan()
        self.rename(FIRST, "Private Renamed")
        self.scan()
        channel_layout.apply_upstream_name(FIRST, actor="tester")
        seen_public: list[str] = []
        original = symlinks._ensure_symlink

        def watching(*args, **kwargs):
            seen_public.extend(path.name for path in self.target.iterdir())
            return original(*args, **kwargs)

        with patch.object(symlinks, "_ensure_symlink", side_effect=watching):
            self.scan()

        self.assertEqual(seen_public, [])
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertTrue(self.link(self.hidden, "Private Renamed", VIDEO_A).is_symlink())
        self.assertFalse((self.hidden / "Private").exists())

    def test_later_namesake_of_a_hidden_channel_is_a_different_public_channel(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.hide("Private")
        self.scan()
        self.add_video(VIDEO_B, SECOND, "Private")

        self.scan()
        self.scan()

        self.assertTrue(self.link(self.hidden, "Private", VIDEO_A).is_symlink())
        self.assertTrue(
            self.link(self.target, f"Private [{SECOND}]", VIDEO_B).is_symlink()
        )
        self.assertFalse((self.hidden / f"Private [{SECOND}]").exists())
        self.assertFalse(self.identity(SECOND)["hidden"])

    def test_hiding_a_shared_name_hides_every_channel_that_has_it(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.add_video(VIDEO_B, SECOND, "Private")
        self.scan()
        self.hide("Private")

        self.scan()
        self.scan()

        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(
            sorted(path.name for path in self.hidden.iterdir()),
            sorted([self.folder_of(FIRST), self.folder_of(SECOND)]),
        )

    def test_hidden_name_without_a_channel_id_still_uses_the_name_layout(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.metadata[VIDEO_A]["channel_id"] = None
        self.hide("Private")

        self.scan()
        self.scan()

        self.assertTrue(self.link(self.hidden, "Private", VIDEO_A).is_symlink())
        self.assertEqual(list(self.target.iterdir()), [])


class ChannelIdentityRouteTests(ChannelLayoutTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = Flask(__name__, static_folder=None)
        self.app.secret_key = "channel-identity-route-test-secret"
        self.app.register_blueprint(channel_routes.bp)
        self.app.register_blueprint(hidden_routes.bp)
        self.client = self.app.test_client()

    def login(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "route-tester"

    def test_identity_routes_require_login(self) -> None:
        self.assertEqual(self.client.get("/api/channels/identities").status_code, 401)
        self.assertEqual(
            self.client.post(f"/api/channels/identities/{FIRST}/apply-name").status_code,
            401,
        )

    def test_renamed_channel_is_reported_and_applied_through_the_api(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Old Name")
        self.add_video(VIDEO_B, SECOND, "Twin")
        self.add_video(VIDEO_C, THIRD, "Twin")
        self.scan()
        self.rename(FIRST, "New Name")
        self.scan()
        self.login()

        listing = self.client.get("/api/channels/identities").json
        self.assertEqual(listing["renamed_count"], 1)
        self.assertEqual(listing["shared_name_count"], 2)
        self.assertEqual(listing["rename_policy"], "pin")
        renamed = next(item for item in listing["channels"] if item["renamed"])
        self.assertEqual(renamed["channel_id"], FIRST)
        self.assertEqual(renamed["folder"], "Old Name")

        self.assertEqual(
            self.client.post("/api/channels/identities/not-a-channel/apply-name").status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/api/channels/identities/{SECOND}/apply-name").status_code,
            409,
        )
        applied = self.client.post(f"/api/channels/identities/{FIRST}/apply-name")
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.json["component"], "New Name")
        with db.get_db() as conn:
            event = conn.execute(
                "SELECT actor, event FROM availability_designation_events WHERE channel_id = ?",
                (FIRST,),
            ).fetchone()
        self.assertEqual(
            (event["actor"], event["event"]),
            ("route-tester", "channel_upstream_name_applied"),
        )

    def test_hidden_api_binds_and_releases_channel_ids(self) -> None:
        self.add_video(VIDEO_A, FIRST, "Private")
        self.scan()
        self.login()

        self.assertEqual(
            self.client.post("/api/hidden", json={"channel": "Private"}).status_code, 200
        )
        listing = self.client.get("/api/hidden").json
        self.assertEqual(listing["channels"], ["Private"])
        self.assertEqual(
            listing["bindings"],
            [{"channel_id": FIRST, "channel_name": "Private", "folder": "Private"}],
        )
        self.scan()
        self.assertTrue(self.link(self.hidden, "Private", VIDEO_A).is_symlink())

        # A namesake that appears later is hidden only when the name is added again.
        self.add_video(VIDEO_B, SECOND, "Private")
        self.scan()
        self.assertTrue(
            self.link(self.target, f"Private [{SECOND}]", VIDEO_B).is_symlink()
        )
        self.client.post("/api/hidden", json={"channel": "Private"})
        self.scan()
        self.assertEqual(list(self.target.iterdir()), [])

        self.assertEqual(
            self.client.delete("/api/hidden", json={"channel": "Private"}).status_code, 200
        )
        self.assertEqual(self.client.get("/api/hidden").json["bindings"], [])
        self.scan()
        self.assertEqual(list(self.hidden.iterdir()), [])
        self.assertTrue(self.link(self.target, "Private", VIDEO_A).is_symlink())


if __name__ == "__main__":
    unittest.main()
