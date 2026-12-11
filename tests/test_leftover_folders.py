from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from ta_organizerr import db, leftover_folders
from ta_organizerr.routes import maintenance as maintenance_routes


class LeftoverFolderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.target = root / "target"
        self.hidden = root / "hidden"
        self.data = root / "data"
        for path in (self.target, self.hidden, self.data):
            path.mkdir()
        self.patchers = [
            patch.object(db, "DB_PATH", self.data / "videos.db"),
            patch.object(leftover_folders, "TARGET_DIR", self.target),
            patch.object(leftover_folders, "HIDDEN_DIR", self.hidden),
            patch.object(leftover_folders, "log", lambda *args, **kwargs: None),
        ]
        for patcher in self.patchers:
            patcher.start()
        db.init_db()

    def tearDown(self) -> None:
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    def shell(self, root: Path, name: str = "Old Channel") -> Path:
        """What a scan leaves when a channel's links moved but a poster stayed."""
        video_dir = root / name / "#streams" / "2025-02-02 - A stream"
        video_dir.mkdir(parents=True)
        (video_dir / "poster.jpg").write_bytes(b"12345")
        (root / name / "tvshow.nfo").write_bytes(b"<x/>")
        return root / name

    def names(self) -> list[tuple[str, str]]:
        return [(item["root"], item["name"]) for item in leftover_folders.find_leftover_folders()]

    def test_a_folder_with_only_stray_files_is_a_leftover(self) -> None:
        self.shell(self.target)
        self.shell(self.hidden, "Hidden Old")
        found = leftover_folders.find_leftover_folders()
        self.assertEqual(self.names(), [("target", "Old Channel"), ("hidden", "Hidden Old")])
        first = found[0]
        self.assertEqual((first["files"], first["size_bytes"], first["directories"]), (2, 9, 2))
        self.assertIn("tvshow.nfo", first["sample"])

    def test_folders_that_still_hold_library_content_are_never_listed(self) -> None:
        with_link = self.shell(self.target, "Has a link")
        (with_link / "video.mp4").symlink_to("/archive/x.mp4")
        with_media = self.shell(self.target, "Has media")
        (with_media / "real.mkv").write_bytes(b"media")
        with_audio = self.shell(self.target, "Has sound")
        (with_audio / "track.m4a").write_bytes(b"audio")
        linked_dir = self.shell(self.target, "Has a linked folder")
        (linked_dir / "jump").symlink_to(self.hidden, target_is_directory=True)
        (self.target / "Empty").mkdir()
        (self.target / "Empty" / "nested").mkdir()
        self.shell(self.target, "Registered [Recovered]")
        self.shell(self.target, "Case Folder")
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO channel_identities (channel_id, display_name, provenance, "
                "storage_component) VALUES ('UCtbyZ5js_2m1LLi4nrrnFfw', 'R', 'recovered', "
                "'Registered [Recovered]')"
            )
            conn.execute(
                "INSERT INTO recovered_channel_cases (case_id, source_channel_id, "
                "target_channel_name, target_component) VALUES ('c', 'UCaaaaaaaaaaaaaaaaaaaaaa', "
                "'Case', 'Case Folder')"
            )
            conn.commit()
        self.assertEqual(self.names(), [])

    def test_removing_a_leftover_deletes_only_that_folder(self) -> None:
        folder = self.shell(self.target)
        keep = self.shell(self.target, "Another")
        result = leftover_folders.remove_leftover_folder("target", "Old Channel", "tester")
        self.assertEqual(result["files"], 2)
        self.assertFalse(folder.exists())
        self.assertTrue(keep.exists())

    def test_removal_checks_again_and_refuses_anything_that_is_not_a_leftover(self) -> None:
        folder = self.shell(self.target)
        (folder / "#streams" / "2025-02-02 - A stream" / "video.mp4").symlink_to("/archive/x.mp4")
        with self.assertRaisesRegex(leftover_folders.LeftoverFolderError, "left alone"):
            leftover_folders.remove_leftover_folder("target", "Old Channel")
        self.assertTrue((folder / "tvshow.nfo").exists())

        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_bytes(b"keep")
        (self.target / "Linked").symlink_to(outside, target_is_directory=True)
        for root, name, message in (
            ("target", "Linked", "real folder"),
            ("target", "Missing", "no longer exists"),
            ("target", "../outside", "Not a folder name"),
            ("target", "", "Not a folder name"),
            ("source", "Old Channel", "target or hidden"),
        ):
            with self.subTest(name=name):
                with self.assertRaisesRegex(leftover_folders.LeftoverFolderError, message):
                    leftover_folders.remove_leftover_folder(root, name)
        self.assertTrue((outside / "keep.txt").exists())

    def test_routes_need_a_session_and_forward(self) -> None:
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(maintenance_routes.bp)
        client = app.test_client()
        self.assertEqual(client.get("/api/maintenance/leftover-folders").status_code, 401)
        self.assertEqual(
            client.post("/api/maintenance/leftover-folders/remove", json={}).status_code, 401
        )
        with client.session_transaction() as session:
            session["logged_in"] = True
            session["username"] = "admin"
        self.shell(self.target)
        listed = client.get("/api/maintenance/leftover-folders").get_json()
        self.assertEqual([item["name"] for item in listed["folders"]], ["Old Channel"])
        self.assertEqual(
            client.post("/api/maintenance/leftover-folders/remove", json={"name": "x"}).status_code,
            400,
        )
        removed = client.post(
            "/api/maintenance/leftover-folders/remove",
            json={"root": "target", "name": "Old Channel"},
        )
        self.assertEqual(removed.status_code, 200)
        self.assertFalse((self.target / "Old Channel").exists())
        gone = client.post(
            "/api/maintenance/leftover-folders/remove",
            json={"root": "target", "name": "Old Channel"},
        )
        self.assertEqual(gone.status_code, 404)


if __name__ == "__main__":
    unittest.main()
