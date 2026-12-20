from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ta_organizerr import channel_report, db, recovered_channels, scan_status, ta_api, utils

try:
    from flask import Flask
    from ta_organizerr.routes import recovered_channels as recovered_channel_routes
except ModuleNotFoundError:  # The lightweight host interpreter lacks Flask.
    Flask = None  # type: ignore[assignment,misc]
    recovered_channel_routes = None  # type: ignore[assignment]


CHANNEL_ID = "UCtbyZ5js_2m1LLi4nrrnFfw"
OTHER_CHANNEL_ID = "UCaaaaaaaaaaaaaaaaaaaaaa"
KNOWN_ID = "g58pQud8er0"
LOST_IDS = ("abcdefghijk", "lmnopqrstuv")


class ChannelReportTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source_dir = self.root / "source"
        self.target_dir = self.root / "target"
        self.hidden_dir = self.root / "hidden"
        self.host_source_dir = self.root / "host-source"
        self.data_dir = self.root / "data"
        for directory in (
            self.source_dir, self.target_dir, self.hidden_dir,
            self.host_source_dir, self.data_dir,
        ):
            directory.mkdir()
        self.video_map: dict[str, dict] = {}
        self.channel_record: tuple[int, dict | None] = (404, None)
        self.patchers = [
            patch.object(db, "DB_PATH", self.data_dir / "videos.db"),
            patch.object(channel_report, "SOURCE_DIR", self.source_dir),
            patch.object(channel_report, "TARGET_DIR", self.target_dir),
            patch.object(channel_report, "HIDDEN_DIR", self.hidden_dir),
            patch.object(channel_report, "HOST_SOURCE_BASE", self.host_source_dir),
            patch.object(utils, "SOURCE_DIR", self.source_dir),
            patch.object(utils, "HOST_SOURCE_BASE", self.host_source_dir),
            patch.object(recovered_channels, "SOURCE_DIR", self.source_dir),
            patch.object(recovered_channels, "TARGET_DIR", self.target_dir),
            patch.object(recovered_channels, "HOST_SOURCE_BASE", self.host_source_dir),
            patch.object(ta_api, "fetch_all_metadata", side_effect=lambda: dict(self.video_map)),
            patch.object(ta_api, "_call", side_effect=lambda *a, **k: self.channel_record),
        ]
        for patcher in self.patchers:
            patcher.start()
        db.init_db()
        recovered_channels.reset_runtime_for_tests()
        scan_status.reset_for_tests()

    def tearDown(self) -> None:
        recovered_channels.reset_runtime_for_tests()
        scan_status.reset_for_tests()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temporary_directory.cleanup()

    def media(self, name: str, payload: bytes = b"video") -> Path:
        folder = self.source_dir / CHANNEL_ID
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(payload)
        return path

    def link(self, folder: str, title: str, video_id: str) -> Path:
        """A library link the way a scan writes it: named, pointing at the host path."""
        video_dir = self.target_dir / folder / f"2020-01-0{len(title) % 9 + 1} - {title}"
        video_dir.mkdir(parents=True)
        path = video_dir / "video.mp4"
        os.symlink(self.host_source_dir / CHANNEL_ID / f"{video_id}.mp4", path)
        return path

    def record(self, video_id: str, link: Path | None, *, status: str = "linked",
               channel_id: str = CHANNEL_ID) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title, channel, channel_id, published, symlink, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (video_id, f"Title {video_id}", "Lost Channel", channel_id, "2020-01-01",
                 str(link) if link else None, status),
            )
            conn.commit()

    def tree(self) -> list[tuple[str, bool]]:
        return sorted(
            (str(path.relative_to(self.root)), path.is_symlink())
            for path in self.root.rglob("*")
            if self.data_dir not in path.parents
        )


class DescribeSourceTests(ChannelReportTestCase):
    def test_sorts_every_entry_by_what_recovery_does_with_it(self) -> None:
        self.media(f"{KNOWN_ID}.mp4")
        self.media(f"{LOST_IDS[0]}.mp4")
        self.media(f"A title [{LOST_IDS[1]}].mkv")
        self.media("20200101_some_old_name.mp4")
        self.media("emptyfile01.mp4", b"")
        self.media(f"{KNOWN_ID}.info.json")
        self.media("poster.jpg")
        os.symlink(self.root / "elsewhere.mp4", self.source_dir / CHANNEL_ID / "linkedvideo.mp4")

        source = channel_report.describe_source(
            self.source_dir / CHANNEL_ID, {KNOWN_ID: {"status": "linked"}}
        )

        self.assertEqual(source["state"], "ok")
        self.assertEqual(source["video_files"], 6)
        self.assertEqual(source["usable"], 3)
        self.assertEqual(source["free"], 2)
        self.assertEqual(source["in_records"], {"linked": 1})
        self.assertEqual(
            source["skipped"],
            {"empty": 1, "link": 1, "special": 0, "no_video_id": 1, "unreadable": 0},
        )
        self.assertEqual(source["other_files"], {".jpg": 1, ".json": 1})
        self.assertEqual(source["samples"]["no_video_id"], ["20200101_some_old_name.mp4"])
        self.assertEqual(source["video_ids"], sorted([KNOWN_ID, *LOST_IDS]))

    def test_a_missing_or_linked_folder_is_named_not_walked(self) -> None:
        missing = channel_report.describe_source(self.source_dir / CHANNEL_ID, {})
        self.assertEqual(missing["state"], "missing")
        self.assertIn("no folder", channel_report.explain_nothing_free(missing))

        real = self.root / "moved-away"
        real.mkdir()
        os.symlink(real, self.source_dir / CHANNEL_ID)
        linked = channel_report.describe_source(self.source_dir / CHANNEL_ID, {})
        self.assertEqual(linked["state"], "link")
        self.assertEqual(linked["points_to"], str(real))
        self.assertIn("a link to another place", channel_report.explain_nothing_free(linked))

    def test_explains_why_nothing_is_free(self) -> None:
        for video_id in (KNOWN_ID, *LOST_IDS):
            self.media(f"{video_id}.mp4")
        self.media("no id here.mp4")
        records = {video_id: {"status": "linked"} for video_id in (KNOWN_ID, *LOST_IDS)}
        source = channel_report.describe_source(self.source_dir / CHANNEL_ID, records)

        self.assertEqual(
            channel_report.explain_nothing_free(source),
            "No file in this channel's download folder is free for a new investigation: "
            "3 videos are already linked in the library; "
            "1 video file has no video ID in the name.",
        )

    def test_refusing_an_investigation_says_why(self) -> None:
        self.media(f"{KNOWN_ID}.mp4")
        self.record(KNOWN_ID, None)

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            recovered_channels.create_case(CHANNEL_ID, "Lost Channel", actor="tester")

        self.assertEqual(raised.exception.status, 404)
        self.assertIn("1 video is already linked in the library", str(raised.exception))
        self.assertIn("What TubeSorter sees", str(raised.exception))


class BuildReportTests(ChannelReportTestCase):
    def stale_channel(self) -> None:
        """TubeArchivist lost two of three videos; TubeSorter's records still hold all three."""
        for video_id in (KNOWN_ID, *LOST_IDS):
            self.media(f"{video_id}.mp4")
            self.record(video_id, self.link("Lost Channel", f"Video {video_id}", video_id))
        self.video_map = {
            KNOWN_ID: {"title": "Known", "channel_name": "Lost Channel",
                       "channel_id": CHANNEL_ID, "published": "2020-01-01"},
            "zzzzzzzzzzz": {"title": "Other", "channel_name": "Other",
                            "channel_id": OTHER_CHANNEL_ID, "published": "2021-01-01"},
        }
        self.channel_record = (200, {"channel_name": "Lost Channel", "channel_active": False})

    def test_shows_records_that_tubearchivist_no_longer_backs(self) -> None:
        self.stale_channel()

        report = channel_report.build(CHANNEL_ID)

        self.assertEqual(report["source"]["usable"], 3)
        self.assertEqual(report["source"]["free"], 0)
        self.assertNotIn("video_ids", report["source"])
        self.assertEqual(report["records"]["videos"], 3)
        self.assertEqual(report["records"]["by_status"], {"linked": 3})
        self.assertEqual(
            report["records"]["folders"], [{"root": "target", "name": "Lost Channel", "videos": 3}]
        )
        archivist = report["tubearchivist"]
        self.assertEqual(archivist["videos_of_this_channel"], 1)
        self.assertEqual(archivist["source_files_known"], 1)
        self.assertEqual(archivist["source_files_unknown"], 2)
        self.assertEqual(archivist["samples_unknown"], sorted(LOST_IDS))
        self.assertEqual(
            archivist["channel_record"],
            {"state": "present", "channel_name": "Lost Channel", "channel_active": False},
        )
        (folder,) = report["library"]
        self.assertEqual(folder["name"], "Lost Channel")
        self.assertEqual(folder["links_to_this_channel"], 3)
        self.assertEqual(folder["links_with_a_name"], 3)
        self.assertEqual(folder["links_in_tubesorter_records"], 3)
        self.assertEqual(folder["links_left_over"], 0)
        self.assertEqual(folder["links_whose_file_is_gone"], 0)
        summary = " ".join(report["summary"])
        self.assertIn("3 videos are already linked in the library", summary)
        self.assertIn("TubeArchivist lists 1 video for this channel and knows 1 of the 3 files", summary)
        self.assertIn("out of date: 2 videos", summary)
        self.assertEqual(report["last_scan"], {"state": "none_since_start", "last_finished_at": None})
        self.assertIn("No scan has ended since the server started", summary)

    def test_names_the_scan_that_left_the_records_behind(self) -> None:
        self.stale_channel()
        scan_status.record(None)
        scan_status.record("Aborting scan because channel identities could not be resolved: clash")

        report = channel_report.build(CHANNEL_ID)

        self.assertEqual(report["last_scan"]["state"], "stopped_early")
        self.assertIsNotNone(report["last_scan"]["last_finished_at"])
        self.assertIn(
            "The last scan stopped early: Aborting scan because channel identities "
            "could not be resolved: clash",
            report["summary"],
        )

    def test_shows_links_left_behind_after_the_records_were_replaced(self) -> None:
        self.media(f"{KNOWN_ID}.mp4")
        self.record(KNOWN_ID, self.link("Lost Channel", "Known video", KNOWN_ID))
        for video_id in LOST_IDS:
            self.media(f"{video_id}.mp4")
            self.link("Lost Channel", f"Lost {video_id}", video_id)
        gone = self.link("Lost Channel", "File went away", "ooooooooooo")
        os.symlink(self.host_source_dir / OTHER_CHANNEL_ID / "zzzzzzzzzzz.mp4",
                   gone.parent / "other.mp4")
        self.video_map = {
            KNOWN_ID: {"title": "Known", "channel_name": "Lost Channel",
                       "channel_id": CHANNEL_ID, "published": "2020-01-01"},
        }

        report = channel_report.build(CHANNEL_ID)

        self.assertEqual(report["source"]["free"], 2)
        (folder,) = report["library"]
        self.assertEqual(folder["links_to_this_channel"], 4)
        self.assertEqual(folder["links_in_tubesorter_records"], 1)
        self.assertEqual(folder["links_left_over"], 3)
        self.assertEqual(folder["links_whose_file_is_gone"], 1)
        self.assertEqual(folder["links_to_other_channels"], 1)
        summary = " ".join(report["summary"])
        self.assertIn("2 files are free for a new investigation", summary)
        self.assertIn('"Lost Channel" has 4 links', summary)
        self.assertNotIn("out of date", summary)

    def test_survives_tubearchivist_being_down(self) -> None:
        self.media(f"{KNOWN_ID}.mp4")
        with patch.object(ta_api, "fetch_all_metadata", side_effect=ta_api.MetadataFetchError("down")):
            report = channel_report.build(CHANNEL_ID)

        self.assertEqual(report["tubearchivist"], {"state": "unreachable", "error": "down"})
        self.assertEqual(report["source"]["free"], 1)
        self.assertIn("TubeArchivist could not be asked", " ".join(report["summary"]))

    def test_includes_the_investigation_and_what_came_before_in_the_log(self) -> None:
        self.media(f"{LOST_IDS[0]}.mp4")
        recovered_channels.create_case(CHANNEL_ID, "Lost Channel", actor="tester")
        channel_report.log_buffer.append("a line from before the report")
        self.addCleanup(channel_report.log_buffer.clear)

        report = channel_report.build(CHANNEL_ID)

        self.assertEqual(report["investigation"]["target_channel_name"], "Lost Channel")
        self.assertEqual(report["investigation"]["videos"], 1)
        self.assertEqual(report["identity"]["registered"]["provenance"], "recovered")
        self.assertEqual(report["recent_log"][-1], "a line from before the report")

    def test_changes_nothing(self) -> None:
        self.stale_channel()
        before = self.tree()
        with db.get_db() as conn:
            rows_before = conn.execute("SELECT * FROM videos ORDER BY video_id").fetchall()

        channel_report.build(CHANNEL_ID)

        self.assertEqual(self.tree(), before)
        with db.get_db() as conn:
            rows_after = conn.execute("SELECT * FROM videos ORDER BY video_id").fetchall()
        self.assertEqual([tuple(row) for row in rows_after], [tuple(row) for row in rows_before])

    def test_refuses_anything_that_is_not_a_channel_id(self) -> None:
        for value in ("../etc", "UCshort", None, 7):
            with self.assertRaises(channel_report.ChannelReportError):
                channel_report.build(value)


@unittest.skipIf(Flask is None, "Flask is not installed")
class ChannelReportRouteTests(ChannelReportTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = Flask(__name__, static_folder=None)
        self.app.secret_key = "channel-report-test-secret"
        self.app.register_blueprint(recovered_channel_routes.bp)
        self.client = self.app.test_client()
        self.url = f"/api/recovery/channel-cases/source-channels/{CHANNEL_ID}/report"

    def test_needs_a_sign_in(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_returns_the_report(self) -> None:
        self.media(f"{KNOWN_ID}.mp4")
        with self.client.session_transaction() as session:
            session["logged_in"] = True
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["channel_id"], CHANNEL_ID)
        self.assertEqual(response.get_json()["source"]["free"], 1)

    def test_serves_a_saved_thumbnail_and_nothing_else(self) -> None:
        from ta_organizerr import thumbnails

        folder = self.data_dir / "thumbnails" / KNOWN_ID[0].lower()
        folder.mkdir(parents=True)
        (folder / f"{KNOWN_ID}.jpg").write_bytes(b"picture")
        base = "/api/recovery/channel-cases/thumbnails/"
        with patch.object(thumbnails, "THUMBNAILS_DIR", self.data_dir / "thumbnails"):
            self.assertEqual(self.client.get(base + KNOWN_ID).status_code, 401)
            with self.client.session_transaction() as session:
                session["logged_in"] = True
            found = self.client.get(base + KNOWN_ID)
            self.assertEqual((found.status_code, found.data, found.mimetype), (200, b"picture", "image/jpeg"))
            found.close()
            self.assertEqual(self.client.get(base + LOST_IDS[0]).status_code, 404)
            self.assertEqual(self.client.get(base + "not-an-id").status_code, 404)

    def test_rejects_a_bad_channel_id(self) -> None:
        with self.client.session_transaction() as session:
            session["logged_in"] = True
        response = self.client.get(
            "/api/recovery/channel-cases/source-channels/not-a-channel/report"
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
