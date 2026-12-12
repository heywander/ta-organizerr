"""A channel TubeArchivist lost while its named library folder survived.

Modelled on a real report: 50 files in the download folder, TubeArchivist
knowing one of them, an older library folder with a named link for every
video, and 49 "missing" rows left by a link check run while the storage was
away. Those rows locked the channel out of Recovery.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

from ta_organizerr import channel_report, db, recovered_channels, symlinks, ta_api, utils, wayback

from tests.test_recovered_channels import (
    SECOND_VIDEO_ID,
    SOURCE_CHANNEL_ID,
    VIDEO_ID,
    RecoveredChannelTestCase,
)

KNOWN_ID = "9HQ90iSGpJM"
FOLDER = "Colttaine"


class LostChannelCase(RecoveredChannelTestCase):
    """The fixture only; the tests are in the classes below."""

    def setUp(self) -> None:
        super().setUp()
        extra = (
            patch.object(utils, "SOURCE_DIR", self.source_dir),
            patch.object(utils, "HOST_SOURCE_BASE", self.host_source_dir),
            patch.object(channel_report, "SOURCE_DIR", self.source_dir),
            patch.object(channel_report, "TARGET_DIR", self.target_dir),
            patch.object(channel_report, "HIDDEN_DIR", self.hidden_dir),
        )
        for patcher in extra:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.old_links: dict[str, Path] = {}
        for video_id, folder in (
            (VIDEO_ID, "2020-10-14_-_Wolves_In_Sheeps_Clothing"),
            (SECOND_VIDEO_ID, "2017-04-14_-_Renegotiation"),
            (KNOWN_ID, "2016-09-07_-_Individuals_Groups_And_The_Alt_Right."),
        ):
            media = self.make_media(video_id)
            # The host path does not exist inside the app; links resolve by translation.
            link = self.target_dir / FOLDER / folder / "video.mp4"
            link.parent.mkdir(parents=True)
            link.symlink_to(self.host_source_dir / SOURCE_CHANNEL_ID / media.name)
            self.old_links[video_id] = link
        new_link = self.target_dir / FOLDER / "2016-09-07 - Individuals, Groups, And The Alt Right." / "video.mp4"
        new_link.parent.mkdir()
        new_link.symlink_to(self.host_source_dir / SOURCE_CHANNEL_ID / f"{KNOWN_ID}.mp4")
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title, channel, channel_id, published, symlink, status) "
                "VALUES (?, 'Individuals, Groups, And The Alt Right.', ?, ?, '2016-09-07', ?, 'linked')",
                (KNOWN_ID, FOLDER, SOURCE_CHANNEL_ID, str(new_link)),
            )
            for video_id in (VIDEO_ID, SECOND_VIDEO_ID):
                link = self.old_links[video_id]
                conn.execute(
                    "INSERT INTO videos (video_id, title, channel, published, symlink, status) "
                    "VALUES (?, ?, ?, ?, ?, 'missing')",
                    (video_id, link.parent.name, FOLDER, link.parent.name, str(link)),
                )
            conn.commit()

    def tree(self) -> dict:
        return {
            str(path.relative_to(self.root)): os.readlink(path) if path.is_symlink() else None
            for root in (self.source_dir, self.target_dir)
            for path in root.rglob("*")
        }

    def statuses(self) -> dict[str, str]:
        with db.get_db() as conn:
            return {row["video_id"]: row["status"] for row in conn.execute("SELECT * FROM videos")}



class LostChannelWithNamedFolder(LostChannelCase):
    def test_old_broken_link_notes_do_not_lock_the_channel_out(self) -> None:
        case = recovered_channels.create_case(
            SOURCE_CHANNEL_ID, "Colttaine", actor="tester", move_library_folder=True
        )

        self.assertEqual(
            sorted(item["video_id"] for item in self.items(self.case_id(case))),
            sorted([VIDEO_ID, SECOND_VIDEO_ID]),
        )

    def test_consolidating_keeps_the_folder_and_takes_its_names(self) -> None:
        before = self.tree()

        plan = recovered_channels.build_attach_plan(SOURCE_CHANNEL_ID, actor="tester")

        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["target_component"], FOLDER)
        self.assertTrue(plan["take_names"])
        self.assertEqual(plan["counts"]["source_total"], 3)
        self.assertEqual(plan["counts"]["exact_unique_links"], 2)
        self.assertEqual(plan["counts"]["names_found"], 2)
        self.assertEqual(plan["counts"]["already_tracked"], 1)
        names = {item["video_id"]: item["name"] for item in plan["attachable"]}
        self.assertEqual(
            names[VIDEO_ID], {"published": "2020-10-14", "title": "Wolves In Sheeps Clothing"}
        )

        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )

        self.assertEqual(result["adopted_links"], 2)
        self.assertEqual(result["names_taken"], 2)
        self.assertEqual(result["filesystem_changes"], 0)
        self.assertEqual(self.tree(), before)
        self.assertEqual(result["case"]["target_component"], FOLDER)
        items = {item["video_id"]: item for item in self.items(self.case_id(result["case"]))}
        self.assertEqual(set(items), {VIDEO_ID, SECOND_VIDEO_ID})
        renegotiation = items[SECOND_VIDEO_ID]
        self.assertEqual(renegotiation["manual_title"], "Renegotiation")
        self.assertEqual(renegotiation["manual_published"], "2017-04-14")
        self.assertIn("existing library folder", renegotiation["metadata_notes"])
        self.assertEqual(renegotiation["organized_path"], str(self.old_links[SECOND_VIDEO_ID]))
        self.assertEqual(renegotiation["link_status"], "healthy")
        # The notes are gone; real owners took their place. The video
        # TubeArchivist still knows is left exactly as it was.
        self.assertEqual(
            self.statuses(),
            {VIDEO_ID: "recovered", SECOND_VIDEO_ID: "recovered", KNOWN_ID: "linked"},
        )
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM videos WHERE video_id = ?", (VIDEO_ID,)).fetchone()
        self.assertEqual(row["title"], "Wolves In Sheeps Clothing")
        self.assertEqual(row["published"], "2020-10-14")
        self.assertEqual(row["channel_id"], SOURCE_CHANNEL_ID)

    def test_names_are_left_alone_when_not_asked_for(self) -> None:
        plan = recovered_channels.build_attach_plan(
            SOURCE_CHANNEL_ID, FOLDER, actor="tester", take_names=False
        )
        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )

        self.assertEqual(result["adopted_links"], 2)
        self.assertEqual(result["names_taken"], 0)
        for item in self.items(self.case_id(result["case"])):
            self.assertIsNone(item["manual_title"])
            self.assertIsNone(item["manual_published"])

    def test_a_finished_scan_retires_notes_whose_links_work_again(self) -> None:
        gone = self.target_dir / FOLDER / "2015-01-01_-_Really_Gone" / "video.mp4"
        gone.parent.mkdir()
        gone.symlink_to(self.host_source_dir / SOURCE_CHANNEL_ID / "zzzzzzzzzzz.mp4")
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title, channel, symlink, status) "
                "VALUES ('zzzzzzzzzzz', 'Really gone', ?, ?, 'missing')",
                (FOLDER, str(gone)),
            )
            conn.execute(
                "INSERT INTO videos (video_id, title, channel, symlink, status) "
                "VALUES ('yyyyyyyyyyy', 'Link removed', ?, ?, 'missing')",
                (FOLDER, str(self.target_dir / FOLDER / "no-such-folder" / "video.mp4")),
            )
            conn.commit()

        self.assertEqual(symlinks.retire_resolved_broken_link_notes(), 3)

        self.assertEqual(self.statuses(), {KNOWN_ID: "linked", "zzzzzzzzzzz": "missing"})

    def test_the_report_calls_the_notes_what_they_are(self) -> None:
        with (
            patch.object(ta_api, "fetch_all_metadata", return_value={
                KNOWN_ID: {"title": "Known", "channel_name": FOLDER,
                           "channel_id": SOURCE_CHANNEL_ID, "published": "2016-09-07"},
            }),
            patch.object(ta_api, "_call", return_value=(404, None)),
        ):
            report = channel_report.build(SOURCE_CHANNEL_ID)

        self.assertEqual(report["source"]["free"], 2)
        self.assertEqual(report["source"]["broken_link_notes"], 2)
        self.assertEqual(report["source"]["in_records"], {"linked": 1})
        self.assertEqual(report["records"]["broken_link_notes_for_files_here"], 2)
        self.assertEqual(report["records"]["source_files_recorded_under_another_channel"], {})
        (folder,) = report["library"]
        self.assertEqual(folder["links_to_this_channel"], 4)
        self.assertEqual(folder["links_with_a_name"], 4)
        summary = " ".join(report["summary"])
        self.assertIn("2 files are free for a new investigation", summary)
        self.assertIn('2 files here carry an old "broken link" note', summary)


class CheckingLinkedVideos(LostChannelCase):
    """Videos that came in with a link can still be decode-checked."""

    def setUp(self) -> None:
        super().setUp()
        plan = recovered_channels.build_attach_plan(SOURCE_CHANNEL_ID, actor="tester")
        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )
        self.case = self.case_id(result["case"])
        self.damaged_ids: set[str] = set()
        self.children: dict[str, dict] = {}
        for name, fake in (("start_job", self.fake_start), ("get_job", self.fake_get)):
            patcher = patch.object(recovered_channels.salvage, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_start(self, source_path, mode, **_kwargs):
        source = Path(source_path)
        clean = source.stem not in self.damaged_ids
        stream = {
            "type": "video", "index": 0, "clean": clean,
            "messages": [] if clean else ["corrupt frame"],
            "decoded_duration_seconds": 60.0, "declared_duration_seconds": 60.0,
        }
        child_id = f"child-{len(self.children)}"
        self.children[child_id] = {
            "id": child_id,
            "status": "completed",
            "result": {"source": {
                "path": str(source),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "decode": {"streams": [stream]},
            }},
        }
        return {"id": child_id}, None, 202

    def fake_get(self, child_id):
        return self.children.get(child_id)

    def check(self, **kwargs) -> dict:
        return recovered_channels.start_inspection(
            self.case, actor="tester", background=False, scope="linked", **kwargs
        )

    def test_the_ordinary_inspection_has_nothing_to_do(self) -> None:
        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            recovered_channels.start_inspection(self.case, actor="tester", background=False)
        self.assertEqual(raised.exception.status, 409)

    def test_checks_every_linked_video_and_changes_nothing_else(self) -> None:
        self.damaged_ids = {SECOND_VIDEO_ID}
        before = self.tree()
        status_before = recovered_channels.get_case(self.case)["case"]["status"]

        job = self.check()

        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["scope"], "linked")
        self.assertEqual(job["total"], 2)
        items = {item["video_id"]: item for item in self.items(self.case)}
        self.assertEqual(items[VIDEO_ID]["health_tier"], "clear")
        self.assertEqual(items[SECOND_VIDEO_ID]["health_tier"], "serious")
        for item in items.values():
            self.assertEqual(item["inspection_status"], "completed")
            self.assertEqual(item["decision"], "pending")
            self.assertEqual(item["link_status"], "healthy")
            self.assertTrue(item["organized_path"])
        state = recovered_channels.get_case(self.case)
        self.assertEqual(state["case"]["status"], status_before)
        self.assertEqual(state["counts"]["linked_checked"], 2)
        self.assertEqual(state["counts"]["linked_playable"], 1)
        self.assertEqual(state["counts"]["linked_damaged"], 1)
        self.assertEqual(state["counts"]["remaining"], 0)
        self.assertEqual(self.tree(), before)
        self.assertEqual(
            self.statuses(),
            {VIDEO_ID: "recovered", SECOND_VIDEO_ID: "recovered", KNOWN_ID: "linked"},
        )

    def test_a_second_check_needs_asking_for(self) -> None:
        self.check()
        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            self.check()
        self.assertIn("already been checked", str(raised.exception))

        again = self.check(rescan=True)
        self.assertEqual(again["total"], 2)

    def test_a_published_videos_approval_survives_the_check(self) -> None:
        with db.get_db() as conn:
            conn.execute(
                "UPDATE recovered_channel_items SET decision = 'approved' WHERE case_id = ? AND video_id = ?",
                (self.case, VIDEO_ID),
            )
            conn.execute(
                "UPDATE recovered_channel_cases SET status = 'organized' WHERE case_id = ?",
                (self.case,),
            )
            conn.commit()

        self.check()

        items = {item["video_id"]: item for item in self.items(self.case)}
        self.assertEqual(items[VIDEO_ID]["decision"], "approved")
        self.assertEqual(recovered_channels.get_case(self.case)["case"]["status"], "organized")

    def test_rejects_an_unknown_scope(self) -> None:
        with self.assertRaises(recovered_channels.RecoveredChannelError):
            recovered_channels.start_inspection(self.case, scope="everything")


class BetterNamesReplaceFolderNames(LostChannelCase):
    """A name read from an old folder is a placeholder, and the link follows the name."""

    def setUp(self) -> None:
        super().setUp()
        plan = recovered_channels.build_attach_plan(SOURCE_CHANNEL_ID, actor="tester")
        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )
        self.case = self.case_id(result["case"])
        self.folder = self.target_dir / FOLDER

    def item(self, video_id: str) -> dict:
        return {item["video_id"]: item for item in self.items(self.case)}[video_id]

    def suggest(self, video_id: str, title: str) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO wayback_video_names (channel_id, video_id, title, published, "
                "published_precision, title_source_url) VALUES (?, ?, ?, '2020-10-14', 'day', ?)",
                (SOURCE_CHANNEL_ID, video_id, title, "https://web.archive.org/web/2021/x"),
            )
            conn.commit()

    def test_a_new_name_renames_the_link_and_removes_the_old_folder(self) -> None:
        old_link = self.old_links[VIDEO_ID]
        self.assertTrue(self.item(VIDEO_ID)["name_from_folder"])

        updated = recovered_channels.update_item_metadata(
            self.case, self.item(VIDEO_ID)["item_id"],
            {"manual_title": "Wolves In Sheep's Clothing"}, actor="tester",
        )

        new_link = self.folder / f"2020-10-14 - Wolves In Sheep's Clothing [{VIDEO_ID}].mp4"
        self.assertEqual(updated["organized_path"], str(new_link))
        self.assertEqual(updated["link_status"], "healthy")
        self.assertFalse(updated["name_from_folder"])
        self.assertIsNone(updated["metadata_notes"])
        self.assertTrue(new_link.is_symlink())
        self.assertEqual(
            os.readlink(new_link), str(self.host_source_dir / SOURCE_CHANNEL_ID / f"{VIDEO_ID}.mp4")
        )
        self.assertFalse(os.path.lexists(old_link))
        self.assertFalse(old_link.parent.exists())
        with db.get_db() as conn:
            row = conn.execute("SELECT * FROM videos WHERE video_id = ?", (VIDEO_ID,)).fetchone()
        self.assertEqual((row["symlink"], row["title"], row["status"]),
                         (str(new_link), "Wolves In Sheep's Clothing", "recovered"))
        # The other consolidated video was not touched.
        self.assertTrue(self.old_links[SECOND_VIDEO_ID].is_symlink())

    def test_the_old_folder_stays_when_it_holds_something_else(self) -> None:
        poster = self.old_links[VIDEO_ID].parent / "poster.jpg"
        poster.write_bytes(b"poster")

        recovered_channels.update_item_metadata(
            self.case, self.item(VIDEO_ID)["item_id"], {"manual_title": "A Better Title"},
        )

        self.assertFalse(os.path.lexists(self.old_links[VIDEO_ID]))
        self.assertEqual(poster.read_bytes(), b"poster")

    def test_notes_alone_do_not_move_the_link(self) -> None:
        recovered_channels.update_item_metadata(
            self.case, self.item(VIDEO_ID)["item_id"], {"metadata_notes": "checked by hand"},
        )

        self.assertTrue(self.old_links[VIDEO_ID].is_symlink())
        self.assertEqual(self.item(VIDEO_ID)["organized_path"], str(self.old_links[VIDEO_ID]))

    def test_a_wayback_name_replaces_a_folder_name_but_not_a_typed_one(self) -> None:
        self.suggest(VIDEO_ID, "Wolves In Sheep's Clothing")
        self.suggest(SECOND_VIDEO_ID, "Re: Negotiation")
        recovered_channels.update_item_metadata(
            self.case, self.item(SECOND_VIDEO_ID)["item_id"], {"manual_title": "My own title"},
        )
        self.assertEqual(wayback.get_lookup(SOURCE_CHANNEL_ID, self.case)["ready_for_case"], 1)

        result = wayback.apply_suggestions(self.case, "tester")

        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["failed"], [])
        self.assertEqual(self.item(VIDEO_ID)["manual_title"], "Wolves In Sheep's Clothing")
        self.assertEqual(self.item(VIDEO_ID)["manual_published"], "2020-10-14")
        self.assertEqual(self.item(SECOND_VIDEO_ID)["manual_title"], "My own title")
        self.assertTrue(
            (self.folder / f"2020-10-14 - Wolves In Sheep's Clothing [{VIDEO_ID}].mp4").is_symlink()
        )
        self.assertEqual(wayback.get_lookup(SOURCE_CHANNEL_ID, self.case)["ready_for_case"], 0)

    def test_a_suggestion_equal_to_the_folder_name_is_not_offered(self) -> None:
        self.suggest(VIDEO_ID, "Wolves In Sheeps Clothing")

        self.assertEqual(wayback.get_lookup(SOURCE_CHANNEL_ID, self.case)["ready_for_case"], 0)
        self.assertEqual(wayback.apply_suggestions(self.case, "tester")["applied"], 0)


class NamesFromLibraryEntries(RecoveredChannelTestCase):
    def test_reads_every_layout_the_library_has_used(self) -> None:
        read = recovered_channels.name_from_library_entry
        cases = {
            "2020-10-14 - Wolves In Sheep's Clothing/video.mp4":
                {"published": "2020-10-14", "title": "Wolves In Sheep's Clothing"},
            "2020-10-14_-_Wolves_In_Sheeps_Clothing/video.mp4":
                {"published": "2020-10-14", "title": "Wolves In Sheeps Clothing"},
            "#streams/2019-02-03 - A Live One/video.mkv":
                {"published": "2019-02-03", "title": "A Live One"},
            "2025-06-17 - A Recovered Title [g58pQud8er0].mp4":
                {"published": "2025-06-17", "title": "A Recovered Title"},
            "g58pQud8er0.mp4": None,
            "Some Folder/video.mp4": None,
            "2020-13-45 - Not A Date/video.mp4": None,
            "2020-10-14 - /video.mp4": None,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(read(path), expected)
