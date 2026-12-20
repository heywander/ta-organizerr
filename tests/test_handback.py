"""Handing videos of an investigation back to TubeArchivist's import folder."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from ta_organizerr import db, handback, recovered_channels, symlinks, ta_api, thumbnails

from tests.test_recovered_channels import SECOND_VIDEO_ID, SOURCE_CHANNEL_ID, VIDEO_ID
from tests.test_recovered_consolidate import FOLDER, KNOWN_ID, LostChannelCase


class HandbackCase(LostChannelCase):
    """The consolidated lost channel, with both lost videos checked and playable."""

    def setUp(self) -> None:
        super().setUp()
        self.import_dir = self.root / "import"
        self.import_dir.mkdir()
        self.known_to_tubearchivist: set[str] = set()
        self.thumbnails = True
        self.import_running = False
        self.import_starts = 0
        self.thumbnails_dir = self.root / "data" / "thumbnails"
        for patcher in (
            patch.object(thumbnails, "THUMBNAILS_DIR", self.thumbnails_dir),
            patch.object(handback, "IMPORT_DIR", self.import_dir),
            patch.object(ta_api, "get_video", side_effect=self.fake_get_video),
            patch.object(ta_api, "get_version", return_value=((0, 5, 12), "v0.5.12")),
            patch.object(ta_api, "manual_import_running", side_effect=lambda: self.import_running),
            patch.object(ta_api, "start_manual_import", side_effect=self.fake_start_import),
            patch.object(handback, "_grab_thumbnail", side_effect=self.fake_thumbnail),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        plan = recovered_channels.build_attach_plan(SOURCE_CHANNEL_ID, actor="tester")
        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )
        self.case = self.case_id(result["case"])
        for item in self.items(self.case):
            self.seed_completed_inspection(item)

    def fake_get_video(self, video_id: str):
        return {"youtube_id": video_id} if video_id in self.known_to_tubearchivist else None

    def fake_start_import(self):
        self.import_starts += 1
        return "task-1"

    def fake_thumbnail(self, _source: Path):
        if not self.thumbnails:
            return None
        path = self.import_dir / f".thumb-{os.urandom(4).hex()}.tmp"
        path.write_bytes(b"jpeg")
        return path

    def item(self, video_id: str) -> dict:
        return {item["video_id"]: item for item in self.items(self.case)}[video_id]

    def staged(self) -> list[str]:
        return sorted(path.name for path in self.import_dir.iterdir())

    def send(self) -> dict:
        return handback.start(self.case, actor="tester", background=False)


class StatusTests(HandbackCase):
    def test_counts_what_is_ready_and_says_why_the_rest_is_not(self) -> None:
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_items SET health_tier = 'serious' WHERE case_id = ? AND video_id = ?",
                (self.case, SECOND_VIDEO_ID),
            )
            conn.commit()

        status = handback.status(self.case)

        self.assertEqual(status["ready"], 1)
        self.assertEqual(status["ready_bytes"], self.item(VIDEO_ID)["size_bytes"])
        self.assertEqual(status["prepared"], 0)
        self.assertEqual(status["returned"], 0)
        self.assertEqual([entry["reason"] for entry in status["held"]], ["damaged"])
        self.assertIn("import stops", status["held"][0]["message"])
        self.assertEqual(status["tubearchivist_version"], "v0.5.12")
        self.assertIsInstance(status["free_bytes"], int)

    def test_every_reason_a_video_is_held_back(self) -> None:
        changes = {
            "not_mp4": "suffix = '.mkv'",
            "no_name": "manual_title = NULL",
            "not_checked": "inspection_status = 'pending'",
            "damaged": "health_tier = 'inconclusive', inspection_status = 'inconclusive'",
            "changed": "size_bytes = size_bytes + 1",
        }
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                with db.get_db() as conn:
                    before = dict(conn.execute(
                        "SELECT * FROM recovered_channel_items WHERE case_id = ? AND video_id = ?",
                        (self.case, VIDEO_ID),
                    ).fetchone())
                    conn.execute(
                        f"UPDATE recovered_channel_items SET {change} WHERE item_id = ?",
                        (before["item_id"],),
                    )
                    conn.commit()
                held = handback.status(self.case)["held"]
                self.assertEqual([(entry["reason"], entry["videos"]) for entry in held], [(reason, 1)])
                with db.get_db() as conn:
                    conn.execute(
                        "UPDATE recovered_channel_items SET suffix = ?, manual_title = ?, "
                        "inspection_status = ?, health_tier = ?, size_bytes = ? WHERE item_id = ?",
                        (before["suffix"], before["manual_title"], before["inspection_status"],
                         before["health_tier"], before["size_bytes"], before["item_id"]),
                    )
                    conn.commit()
        self.assertEqual(handback.status(self.case)["ready"], 2)


class PreparingTests(HandbackCase):
    def test_puts_an_exact_copy_with_everything_tubearchivist_reads(self) -> None:
        library_before = self.tree()
        records_before = self.statuses()

        job = self.send()

        self.assertEqual((job["status"], job["kind"], job["total"]), ("completed", "handback", 2))
        self.assertEqual((job["success_count"], job["fail_count"]), (2, 0))
        self.assertEqual(self.staged(), sorted(
            f"{video_id}{ending}"
            for video_id in (VIDEO_ID, SECOND_VIDEO_ID)
            for ending in (".info.json", ".jpg", ".mp4")
        ))
        source = self.source_dir / SOURCE_CHANNEL_ID / f"{VIDEO_ID}.mp4"
        self.assertEqual((self.import_dir / f"{VIDEO_ID}.mp4").read_bytes(), source.read_bytes())
        metadata = json.loads((self.import_dir / f"{VIDEO_ID}.info.json").read_text())
        # The six keys TubeArchivist 0.5.x reads without a default.
        self.assertEqual(metadata["id"], VIDEO_ID)
        self.assertEqual(metadata["channel_id"], SOURCE_CHANNEL_ID)
        self.assertEqual(metadata["title"], "Wolves In Sheeps Clothing")
        self.assertEqual(metadata["upload_date"], "20201014")
        self.assertEqual(metadata["uploader"], FOLDER)
        self.assertIn("thumbnail", metadata)
        self.assertIsNone(metadata["thumbnail"])
        # Nothing the library depends on moved.
        self.assertEqual(self.tree(), library_before)
        self.assertEqual(self.statuses(), records_before)
        item = self.item(VIDEO_ID)
        self.assertEqual(item["handback_status"], "prepared")
        self.assertEqual(item["link_status"], "healthy")
        status = handback.status(self.case)
        self.assertEqual((status["ready"], status["prepared"], status["prepared_still_in_folder"]), (0, 2, 2))
        self.assertEqual(recovered_channels.get_case(self.case)["counts"]["handback_prepared"], 2)
        self.assertEqual(recovered_channels.get_case(self.case)["case"]["status"], "review")

    def test_one_video_can_go_first(self) -> None:
        job = handback.start(self.case, actor="tester", background=False, limit=1)

        self.assertEqual((job["total"], job["success_count"]), (1, 1))
        self.assertEqual(len([name for name in self.staged() if name.endswith(".mp4")]), 1)
        status = handback.status(self.case)
        self.assertEqual((status["ready"], status["prepared"]), (1, 1))
        for bad in (0, -1, "1", True):
            with self.assertRaises(recovered_channels.RecoveredChannelError):
                handback.start(self.case, background=False, limit=bad)

    def test_a_copy_that_differs_is_never_published(self) -> None:
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_items SET sha256 = ? WHERE case_id = ? AND video_id = ?",
                (hashlib.sha256(b"something else").hexdigest(), self.case, VIDEO_ID),
            )
            conn.commit()

        job = self.send()

        self.assertEqual((job["status"], job["success_count"], job["fail_count"]), ("partial", 1, 1))
        self.assertEqual(self.staged(), sorted(
            f"{SECOND_VIDEO_ID}{ending}" for ending in (".info.json", ".jpg", ".mp4")
        ))
        item = self.item(VIDEO_ID)
        self.assertIsNone(item["handback_status"])
        self.assertIn("does not match", item["handback_error"])

    def test_a_file_already_in_the_folder_is_left_alone(self) -> None:
        theirs = self.import_dir / f"{VIDEO_ID}.info.json"
        theirs.write_text("someone else's")

        job = self.send()

        self.assertEqual((job["success_count"], job["fail_count"]), (1, 1))
        self.assertEqual(theirs.read_text(), "someone else's")
        self.assertFalse((self.import_dir / f"{VIDEO_ID}.mp4").exists())
        self.assertFalse((self.import_dir / f"{VIDEO_ID}.jpg").exists())
        self.assertIn("already in the import folder", self.item(VIDEO_ID)["handback_error"])

    def test_the_original_picture_goes_back_when_one_was_saved(self) -> None:
        folder = self.thumbnails_dir / VIDEO_ID[0].lower()
        folder.mkdir(parents=True)
        (folder / f"{VIDEO_ID}.jpg").write_bytes(b"the original youtube picture")
        self.assertTrue(self.item(VIDEO_ID)["thumbnail_url"].endswith(f"/thumbnails/{VIDEO_ID}"))
        self.assertIsNone(self.item(SECOND_VIDEO_ID)["thumbnail_url"])

        self.send()

        self.assertEqual(
            (self.import_dir / f"{VIDEO_ID}.jpg").read_bytes(), b"the original youtube picture"
        )
        # The other video has no saved picture, so it got a frame from the video.
        self.assertEqual((self.import_dir / f"{SECOND_VIDEO_ID}.jpg").read_bytes(), b"jpeg")
        self.assertEqual(
            (folder / f"{VIDEO_ID}.jpg").read_bytes(), b"the original youtube picture"
        )

    def test_a_saved_picture_must_be_a_plain_file_for_an_exact_id(self) -> None:
        self.thumbnails_dir.mkdir(parents=True)
        outside = self.root / "secret.jpg"
        outside.write_bytes(b"not a thumbnail")
        (self.thumbnails_dir / f"{VIDEO_ID}.jpg").symlink_to(outside)
        (self.thumbnails_dir / f"{SECOND_VIDEO_ID}.jpg").write_bytes(b"")

        for bad in (VIDEO_ID, SECOND_VIDEO_ID, "../secret", "short", "", None, 7, "a/b/c/d/e/f"):
            with self.subTest(video_id=bad):
                self.assertIsNone(thumbnails.saved_thumbnail(bad))
        (self.thumbnails_dir / f"{SECOND_VIDEO_ID}.jpg").write_bytes(b"flat layout")
        self.assertEqual(
            thumbnails.saved_thumbnail(SECOND_VIDEO_ID), self.thumbnails_dir / f"{SECOND_VIDEO_ID}.jpg"
        )

    def test_works_without_a_thumbnail(self) -> None:
        self.thumbnails = False

        self.send()

        self.assertEqual(self.staged(), sorted(
            f"{video_id}{ending}"
            for video_id in (VIDEO_ID, SECOND_VIDEO_ID)
            for ending in (".info.json", ".mp4")
        ))

    def test_a_video_tubearchivist_already_has_is_not_copied(self) -> None:
        self.known_to_tubearchivist = {VIDEO_ID}

        job = self.send()

        self.assertEqual(job["success_count"], 2)
        self.assertFalse((self.import_dir / f"{VIDEO_ID}.mp4").exists())
        self.assertEqual(self.item(VIDEO_ID)["handback_status"], "prepared")

    def test_stops_when_tubearchivist_cannot_be_asked(self) -> None:
        with patch.object(ta_api, "get_video", side_effect=ta_api.TaApiError("down")):
            job = self.send()

        self.assertEqual(job["status"], "failed")
        self.assertIn("could not be asked", job["error"])
        self.assertEqual(self.staged(), [])
        self.assertEqual(handback.status(self.case)["ready"], 2)

    def test_refuses_without_room_or_without_anything_ready(self) -> None:
        with patch.object(handback, "_free_bytes", return_value=10):
            with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
                self.send()
        self.assertIn("room", str(raised.exception))
        self.send()
        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            self.send()
        self.assertIn("No video is ready", str(raised.exception))


class StartingTheImportTests(HandbackCase):
    def test_starts_tubearchivists_import_once_copies_wait(self) -> None:
        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            handback.start_import(self.case)
        self.assertIn("Nothing of this investigation is waiting", str(raised.exception))
        self.send()

        result = handback.start_import(self.case, actor="tester")

        self.assertEqual(result, {"started": True, "already_running": False, "task_id": "task-1"})
        self.assertEqual(self.import_starts, 1)
        self.assertFalse(handback.status(self.case)["tubearchivist_import_running"])

    def test_does_not_start_a_second_run(self) -> None:
        self.send()
        self.import_running = True

        result = handback.start_import(self.case)

        self.assertEqual((result["started"], result["already_running"]), (False, True))
        self.assertEqual(self.import_starts, 0)
        self.assertTrue(handback.status(self.case)["tubearchivist_import_running"])

    def test_refuses_while_copies_are_still_being_written(self) -> None:
        self.send()
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO recovered_channel_jobs (job_id, case_id, kind, status, total) "
                "VALUES ('copying', 'another-case', 'handback', 'running', 3)"
            )
            conn.commit()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            handback.start_import(self.case)

        self.assertIn("still being copied", str(raised.exception))
        self.assertEqual(self.import_starts, 0)

    def test_says_so_when_tubearchivist_refuses(self) -> None:
        self.send()
        with patch.object(ta_api, "start_manual_import", side_effect=ta_api.TaApiError("needs an admin token")):
            with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
                handback.start_import(self.case)

        self.assertEqual(raised.exception.status, 502)
        self.assertIn("needs an admin token", str(raised.exception))


class WhileTubeArchivistHasThemTests(HandbackCase):
    """Between TubeArchivist's import and the next scan."""

    def taken(self) -> None:
        self.send()
        for path in self.import_dir.iterdir():
            path.unlink()
        # The import wrote the file again where the original was.
        for video_id in (VIDEO_ID, SECOND_VIDEO_ID):
            source = self.source_dir / SOURCE_CHANNEL_ID / f"{video_id}.mp4"
            data = source.read_bytes()
            os.utime(source, ns=(1, 1))
            source.write_bytes(data)

    def test_status_says_how_many_tubearchivist_took(self) -> None:
        self.taken()

        status = handback.status(self.case)

        self.assertEqual(
            (status["prepared"], status["prepared_still_in_folder"], status["prepared_taken"]),
            (2, 0, 2),
        )

    def test_a_play_check_leaves_them_alone(self) -> None:
        self.taken()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            recovered_channels.start_inspection(
                self.case, rescan=True, background=False, scope="linked"
            )

        self.assertIn("already been checked", str(raised.exception))
        self.assertEqual(self.item(VIDEO_ID)["inspection_status"], "completed")
        self.assertEqual(recovered_channels.get_case(self.case)["counts"]["linked_checkable"], 0)

    def test_renaming_says_why_it_is_not_possible(self) -> None:
        self.taken()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            recovered_channels.update_item_metadata(
                self.case, self.item(VIDEO_ID)["item_id"], {"manual_title": "Another title"}
            )

        self.assertEqual(raised.exception.status, 409)
        self.assertIn("on its way to TubeArchivist", str(raised.exception))

    def test_the_scan_still_hands_them_over_whatever_a_check_said(self) -> None:
        self.taken()
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_items SET inspection_status = 'inconclusive', "
                "health_tier = 'inconclusive' WHERE case_id = ?",
                (self.case,),
            )
            conn.commit()
        titles = {VIDEO_ID: "Wolves In Sheep's Clothing", SECOND_VIDEO_ID: "Renegotiation"}

        released = handback.release_returned({
            video_id: {"title": title, "channel_name": FOLDER, "channel_id": SOURCE_CHANNEL_ID,
                       "published": "2020-10-14", "is_live": False}
            for video_id, title in titles.items()
        })

        self.assertEqual(released, 2)
        self.assertEqual(self.items(self.case), [])
        counts = recovered_channels.get_case(self.case)["counts"]
        self.assertEqual((counts["total"], counts["returned"]), (0, 2))


class ClosingTests(HandbackCase):
    def give_back(self, *video_ids: str) -> None:
        self.send()
        handback.release_returned({
            video_id: {"title": video_id, "channel_name": FOLDER, "channel_id": SOURCE_CHANNEL_ID,
                       "published": "2020-01-01", "is_live": False}
            for video_id in video_ids
        })

    def identity(self) -> str:
        with db.get_db() as conn:
            return conn.execute(
                "SELECT provenance FROM channel_identities WHERE channel_id = ?",
                (SOURCE_CHANNEL_ID,),
            ).fetchone()["provenance"]

    def test_an_emptied_investigation_closes_and_the_channel_is_ordinary_again(self) -> None:
        self.give_back(VIDEO_ID, SECOND_VIDEO_ID)
        self.assertEqual(self.identity(), "recovered")
        library = self.tree()

        result = handback.close_emptied_case(self.case, actor="tester")

        self.assertEqual(result["videos_returned"], 2)
        self.assertEqual(self.identity(), "normal")
        self.assertEqual(recovered_channels.list_cases(), [])
        with self.assertRaises(recovered_channels.RecoveredChannelError):
            recovered_channels.get_case(self.case)
        self.assertEqual(self.tree(), library)
        with db.get_db() as conn:
            folder = conn.execute(
                "SELECT storage_component FROM channel_identities WHERE channel_id = ?",
                (SOURCE_CHANNEL_ID,),
            ).fetchone()["storage_component"]
            closed = conn.execute(
                "SELECT COUNT(*) FROM recovered_channel_events WHERE case_id = ? AND event = 'case_closed'",
                (self.case,),
            ).fetchone()[0]
        self.assertEqual((folder, closed), (FOLDER, 1))

    def test_an_investigation_that_still_holds_a_video_stays(self) -> None:
        self.give_back(VIDEO_ID)

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            handback.close_emptied_case(self.case)

        self.assertIn("still holds 1 video", str(raised.exception))
        self.assertEqual(self.identity(), "recovered")

    def test_an_ordinary_investigation_cannot_be_closed_this_way(self) -> None:
        with db.get_db() as conn:
            conn.execute("DELETE FROM videos WHERE status = 'recovered'")
            conn.execute("DELETE FROM recovered_channel_items WHERE case_id = ?", (self.case,))
            conn.commit()

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            handback.close_emptied_case(self.case)

        self.assertIn("went back to TubeArchivist", str(raised.exception))


class WithdrawTests(HandbackCase):
    def test_takes_back_only_what_is_still_there(self) -> None:
        self.send()
        # TubeArchivist has taken one video already.
        for ending in (".mp4", ".info.json", ".jpg"):
            (self.import_dir / f"{SECOND_VIDEO_ID}{ending}").unlink()

        result = handback.withdraw(self.case, actor="tester")

        self.assertEqual(result, {"withdrawn": 1, "already_taken": 1})
        self.assertEqual(self.staged(), [])
        self.assertIsNone(self.item(VIDEO_ID)["handback_status"])
        self.assertEqual(self.item(SECOND_VIDEO_ID)["handback_status"], "prepared")
        self.assertEqual(handback.status(self.case)["ready"], 1)

    def test_never_removes_a_file_of_a_different_size(self) -> None:
        self.send()
        replaced = self.import_dir / f"{VIDEO_ID}.mp4"
        replaced.write_bytes(b"not what TubeSorter wrote")

        result = handback.withdraw(self.case)

        self.assertEqual(result["already_taken"], 1)
        self.assertEqual(replaced.read_bytes(), b"not what TubeSorter wrote")


class ReturnTests(HandbackCase):
    def metadata(self, *video_ids: str) -> dict[str, dict]:
        titles = {VIDEO_ID: "Wolves In Sheep's Clothing", SECOND_VIDEO_ID: "Renegotiation",
                  KNOWN_ID: "Individuals, Groups, And The Alt Right."}
        dates = {VIDEO_ID: "2020-10-14", SECOND_VIDEO_ID: "2017-04-14", KNOWN_ID: "2016-09-07"}
        return {
            video_id: {"title": titles[video_id], "channel_name": FOLDER,
                       "channel_id": SOURCE_CHANNEL_ID, "published": dates[video_id],
                       "is_live": False}
            for video_id in video_ids
        }

    def test_a_video_tubearchivist_lists_again_leaves_the_investigation(self) -> None:
        self.send()

        released = handback.release_returned(self.metadata(KNOWN_ID, VIDEO_ID))

        self.assertEqual(released, 1)
        self.assertEqual({item["video_id"] for item in self.items(self.case)}, {SECOND_VIDEO_ID})
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM videos WHERE video_id = ?", (VIDEO_ID,)).fetchone()
        # Still naming the old link, so the scan can retire it.
        self.assertEqual((row["status"], row["symlink"]), ("linked", str(self.old_links[VIDEO_ID])))
        counts = recovered_channels.get_case(self.case)["counts"]
        self.assertEqual((counts["returned"], counts["total"]), (1, 1))
        self.assertEqual(handback.status(self.case)["returned"], 1)

    def test_only_prepared_videos_are_released(self) -> None:
        released = handback.release_returned(self.metadata(KNOWN_ID, VIDEO_ID, SECOND_VIDEO_ID))

        self.assertEqual(released, 0)
        self.assertEqual(len(self.items(self.case)), 2)

    def test_the_next_scan_links_it_in_the_normal_layout_and_retires_the_old_link(self) -> None:
        self.send()
        video_map = self.metadata(KNOWN_ID, VIDEO_ID)

        with patch.object(symlinks, "fetch_all_metadata", return_value=video_map):
            self.assertIsNone(symlinks._process_videos_unlocked())

        new_link = self.target_dir / FOLDER / "2020-10-14 - Wolves In Sheep's Clothing" / "video.mp4"
        self.assertTrue(new_link.is_symlink())
        self.assertEqual(
            os.readlink(new_link), str(self.host_source_dir / SOURCE_CHANNEL_ID / f"{VIDEO_ID}.mp4")
        )
        self.assertFalse(os.path.lexists(self.old_links[VIDEO_ID]))
        self.assertFalse(self.old_links[VIDEO_ID].parent.exists())
        # The video still in the investigation keeps its link and record.
        self.assertTrue(self.old_links[SECOND_VIDEO_ID].is_symlink())
        self.assertEqual(
            self.statuses(),
            {VIDEO_ID: "linked", SECOND_VIDEO_ID: "recovered", KNOWN_ID: "linked"},
        )
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM videos WHERE video_id = ?", (VIDEO_ID,)).fetchone()
        self.assertEqual((row["symlink"], row["title"]), (str(new_link), "Wolves In Sheep's Clothing"))
        self.assertEqual({item["video_id"] for item in self.items(self.case)}, {SECOND_VIDEO_ID})
