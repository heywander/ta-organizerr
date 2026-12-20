"""Names read from a saved folder listing.

The sample lines are real ``tar -tv`` output from the archives this was built
for, including the awkward ones.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ta_organizerr import db, recovered_channels, saved_names, wayback
from ta_organizerr.saved_names import Name, parse_line
from ta_organizerr.utils import NAME_FROM_FOLDER_NOTE

CHANNEL = "UC_drCPPlI3jaO9S4B8deejA"
COLT = "UCX1GkAJdz_WF5Vyc2xUxZZw"
LINK = (
    "lrwxrwxrwx wander/wander     0 2026-04-01 15:57 ./DaVoid/2025-03-12 - Life shouldn't be hard, "
    "it's made more difficult than needs to be/video.mp4 -> "
    "/mnt/user/tubearchives/bp/UC_drCPPlI3jaO9S4B8deejA/9qFiYu3Ls9M.mp4"
)
SMALL_SPACED = (
    "lrwxrwxrwx wander/wander     0 2026-04-01 15:57 ./2016-09-07 - Individuals, Groups, And The Alt Right./"
    "video.mp4 -> /mnt/user/tubearchives/bp/UCX1GkAJdz_WF5Vyc2xUxZZw/9HQ90iSGpJM.mp4"
)
SMALL_UNDERSCORED = (
    "lrwxrwxrwx wander/wander     0 2025-04-11 14:11 ./2016-01-10_-_Biology_Culture_Ideology/video.mp4 -> "
    "/mnt/user/tubearchives/bp/UCX1GkAJdz_WF5Vyc2xUxZZw/4wpca1ZDIRQ.mp4"
)
NO_DOT_SLASH = (
    "lrwxrwxrwx wander/wander     0 2026-04-01 15:57 2021-12-18 - The right doesn't think/video.mp4 -> "
    "/mnt/user/tubearchives/bp/UCc_8DrKRZLOEbbxQBP39eXg/HpUK7npkniw.mp4"
)
REAL = (
    "-rwxrwxrwx nobody/users 154665398 2023-11-01 22:20 ./Millenial Blackpill/2023-11-02 ＂Femcels＂ Are the "
    "Biggest Trolls in the Universe/＂Femcels＂ Are the Biggest Trolls in the Universe [JYU_SbiGV1M].mp4"
)
REAL_FORMAT_SUFFIX = (
    "-rwxrwxrwx nobody/users 1080 2023-11-30 13:09 ./Millenial Blackpill/2023-11-01 Jews Are Not The Problem/"
    "Jews Are Not The Problem. The Problem Is Women's Rights! [nB3UIf92C6A].f135.mp4"
)
HLSFORM = (
    "-rw-r--r-- root/root  24472226 2025-11-19 15:10 ./Animosity/2021-03-17_Being_Alpha_is_a_look_not_an_act_"
    "lookism_incel/Being_Alpha_is_a_look_not_an_act_lookism_incel_4jq9WQBAKXs_.mp4"
)
HLSFORM_LOST_DASH = (
    "-rw-r--r-- root/root  100 2025-11-19 15:10 ./Animosity/2021-05-15_Some_Title/Some_Title_b95fovRkDU_.mp4"
)
NO_ID = (
    "-rwxrwxrwx nobody/users 100 2019-09-25 10:00 ./Urban Redpill/2019-09-25 Why wont MGTOW stop talking about "
    "women and go their own way? /＂Why won't MGTOW stop talking about women and go their own way?.mp4"
)


class ParseLineTests(unittest.TestCase):
    def test_a_link_as_a_scan_writes_it(self) -> None:
        self.assertEqual(
            parse_line(LINK),
            Name(
                "9qFiYu3Ls9M", CHANNEL, "2025-03-12",
                "Life shouldn't be hard, it's made more difficult than needs to be",
                "DaVoid", "snapshot", "2026-04-01",
            ),
        )

    def test_links_without_a_channel_folder_in_both_styles(self) -> None:
        spaced = parse_line(SMALL_SPACED)
        self.assertEqual(
            (spaced.video_id, spaced.channel_id, spaced.published, spaced.title, spaced.channel_name, spaced.kind),
            ("9HQ90iSGpJM", COLT, "2016-09-07", "Individuals, Groups, And The Alt Right.", None, "snapshot"),
        )
        old = parse_line(SMALL_UNDERSCORED)
        self.assertEqual(
            (old.video_id, old.published, old.title, old.kind),
            ("4wpca1ZDIRQ", "2016-01-10", "Biology Culture Ideology", "snapshot_lossy"),
        )
        bare = parse_line(NO_DOT_SLASH)
        self.assertEqual((bare.video_id, bare.title), ("HpUK7npkniw", "The right doesn't think"))

    def test_real_files_take_the_title_from_the_file_name(self) -> None:
        real = parse_line(REAL)
        self.assertEqual(
            (real.video_id, real.channel_id, real.published, real.title, real.channel_name, real.kind),
            ("JYU_SbiGV1M", None, "2023-11-02", "＂Femcels＂ Are the Biggest Trolls in the Universe",
             "Millenial Blackpill", "snapshot"),
        )
        suffixed = parse_line(REAL_FORMAT_SUFFIX)
        self.assertEqual(
            (suffixed.video_id, suffixed.published, suffixed.title),
            ("nB3UIf92C6A", "2023-11-01", "Jews Are Not The Problem. The Problem Is Women's Rights!"),
        )

    def test_underscored_real_files(self) -> None:
        name = parse_line(HLSFORM)
        self.assertEqual(
            (name.video_id, name.published, name.title, name.channel_name, name.kind),
            ("4jq9WQBAKXs", "2021-03-17", "Being Alpha is a look not an act lookism incel",
             "Animosity", "snapshot_lossy"),
        )
        damaged = parse_line(HLSFORM_LOST_DASH)
        self.assertEqual((damaged.video_id, damaged.other_id), ("_b95fovRkDU", "-b95fovRkDU"))

    def test_lines_that_hold_no_name_say_why(self) -> None:
        cases = {
            "": "blank",
            "drwxrwxrwx wander/wander 0 2026-04-01 15:57 ./DaVoid/2025-03-12 - A folder/": "folder",
            "-rw-r--r-- nobody/users 5120 2026-04-01 15:57 ./DaVoid/poster.jpg": "not_a_video",
            NO_ID: "no_video_id",
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./Chan [Recovered]/g58pQud8er0.mp4 -> "
            "/mnt/user/tubearchives/bp/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4": "no_name",
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./DaVoid/2025-13-45 - Not a date/video.mp4 -> "
            "/mnt/user/tubearchives/bp/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4": "no_name",
            "-rwxrwxrwx nobody/users 10 2023-10-29 22:45 ./UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4": "no_name",
            "{not json": "not_understood",
            '{"title": "No id"}': "no_video_id",
        }
        for line, reason in cases.items():
            with self.subTest(line=line[:60]):
                self.assertEqual(parse_line(line), reason)

    def test_other_shapes_of_listing(self) -> None:
        plain = parse_line(
            "./DaVoid/2025-04-14 - A normal life/video.mp4 -> /mnt/x/UC_drCPPlI3jaO9S4B8deejA/nSJRPEuSC7M.mp4"
        )
        self.assertEqual((plain.video_id, plain.title, plain.listed_on), ("nSJRPEuSC7M", "A normal life", None))
        recovered = parse_line(
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./Chan [Recovered]/2025-06-17 - A Title [g58pQud8er0].mp4 -> "
            "/mnt/x/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4"
        )
        self.assertEqual(
            (recovered.video_id, recovered.published, recovered.title, recovered.channel_name),
            ("g58pQud8er0", "2025-06-17", "A Title", "Chan [Recovered]"),
        )
        stream = parse_line(
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./DaVoid/#streams/2025-01-02 - Live/video.mkv -> "
            "/mnt/x/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mkv"
        )
        self.assertEqual((stream.title, stream.channel_name), ("Live", "DaVoid"))
        escaped = parse_line(
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./DaVoid/2025-01-02 - Caf\\303\\251/video.mp4 -> "
            "/mnt/x/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4"
        )
        self.assertEqual(escaped.title, "Café")
        disambiguated = parse_line(
            "lrwxrwxrwx a/b 0 2026-04-01 15:57 ./My Story [UC_drCPPlI3jaO9S4B8deejA]/2025-01-02 - One/video.mp4 "
            "-> /mnt/x/UC_drCPPlI3jaO9S4B8deejA/g58pQud8er0.mp4"
        )
        self.assertEqual(disambiguated.channel_name, "My Story")

    def test_an_export_of_tubearchivists_own_records(self) -> None:
        name = parse_line(
            '{"youtube_id": "g58pQud8er0", "channel_id": "UC_drCPPlI3jaO9S4B8deejA", '
            '"published": "2021-03-17T00:00:00+00:00", "title": "Re: Escape Velocity?", '
            '"channel_name": "DaVoid"}'
        )
        self.assertEqual(
            name,
            Name("g58pQud8er0", CHANNEL, "2021-03-17", "Re: Escape Velocity?", "DaVoid", "tubearchivist"),
        )
        epoch = parse_line('{"video_id": "g58pQud8er0", "published": 1616000000, "title": "T"}')
        self.assertEqual((epoch.published, epoch.channel_id), ("2021-03-17", None))


class ImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.lists = self.root / "data" / "name-lists"
        self.lists.mkdir(parents=True)
        self.source = self.root / "source"
        (self.source / CHANNEL).mkdir(parents=True)
        for patcher in (
            patch.object(db, "DB_PATH", self.root / "data" / "videos.db"),
            patch.object(saved_names, "NAME_LISTS_DIR", self.lists),
            patch.object(saved_names, "SOURCE_DIR", self.source),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.temporary_directory.cleanup)
        db.init_db()

    def names(self, channel_id: str = CHANNEL) -> dict[str, dict]:
        return wayback.get_lookup(channel_id)["videos"]

    def write(self, name: str, *lines: str) -> None:
        (self.lists / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_import_stores_names_and_the_channels_name(self) -> None:
        self.write("April 2026 library backup.txt", LINK, SMALL_SPACED, SMALL_UNDERSCORED,
                   "drwxrwxrwx wander/wander 0 2026-04-01 15:57 ./DaVoid/", NO_ID)

        result = saved_names.import_listing("April 2026 library backup.txt", actor="tester")

        self.assertEqual(
            (result["lines"], result["names_new"], result["names_updated"], result["channels_named"]),
            (5, 3, 0, 1),
        )
        self.assertEqual(result["skipped"], {"folder": 1, "no_video_id": 1})
        stored = self.names()["9qFiYu3Ls9M"]
        self.assertEqual(stored["published"], "2025-03-12")
        self.assertEqual(stored["kind"], "snapshot")
        self.assertEqual(stored["source_label"], "April 2026 library backup")
        self.assertIsNone(stored["source_url"])
        lookup = wayback.get_lookup(CHANNEL)
        self.assertEqual([entry["name"] for entry in lookup["channel_names"]], ["DaVoid"])
        self.assertEqual(lookup["channel_names"][0]["last_seen"], "2026")
        self.assertEqual(saved_names.names_on_file(), {CHANNEL: 1, COLT: 2})
        overview = saved_names.overview()
        self.assertEqual((overview["names"], overview["channels"]), (3, 2))
        (listed,) = overview["files"]
        self.assertEqual(listed["imported"]["result"]["names_new"], 3)
        self.assertEqual(listed["imported"]["imported_by"], "tester")

    def test_importing_again_changes_nothing(self) -> None:
        self.write("links.txt", LINK, SMALL_SPACED)
        saved_names.import_listing("links.txt")

        again = saved_names.import_listing("links.txt")

        self.assertEqual((again["names_new"], again["names_updated"], again["names_unchanged"]), (0, 0, 2))
        self.assertEqual(len(saved_names.overview()["files"]), 1)

    def test_a_spaced_name_beats_an_underscored_one_whichever_comes_first(self) -> None:
        spaced = SMALL_SPACED.replace("9HQ90iSGpJM", "4wpca1ZDIRQ").replace(
            "2016-09-07 - Individuals, Groups, And The Alt Right.", "2016-01-10 - Biology, Culture, Ideology"
        )
        for order in ((SMALL_UNDERSCORED, spaced), (spaced, SMALL_UNDERSCORED)):
            with self.subTest(first=order[0][60:90]):
                with db.get_db() as conn:
                    conn.execute("DELETE FROM wayback_video_names")
                    conn.commit()
                saved_names.import_lines(order, "x")
                self.assertEqual(self.names(COLT)["4wpca1ZDIRQ"]["title"], "Biology, Culture, Ideology")

    def test_a_folder_name_never_replaces_an_archived_page_or_tubearchivists_record(self) -> None:
        with db.get_db() as conn:
            wayback._store_video(
                conn, CHANNEL, "9qFiYu3Ls9M", title="The Real Title: With Punctuation?",
                published=None, precision=None, timestamp="20250401000000",
                original="https://www.youtube.com/watch?v=9qFiYu3Ls9M", kind="watch",
            )
            conn.commit()

        result = saved_names.import_lines([LINK], "x")

        self.assertEqual(result["better_name_kept"], 1)
        self.assertEqual(self.names()["9qFiYu3Ls9M"]["title"], "The Real Title: With Punctuation?")
        export = (
            '{"video_id": "9qFiYu3Ls9M", "channel_id": "%s", "published": "2025-03-12", '
            '"title": "From TubeArchivist", "channel_name": "DaVoid"}' % CHANNEL
        )
        self.assertEqual(saved_names.import_lines([export], "March backup")["names_updated"], 1)
        self.assertEqual(self.names()["9qFiYu3Ls9M"]["title"], "From TubeArchivist")
        self.assertEqual(self.names()["9qFiYu3Ls9M"]["kind"], "tubearchivist")
        # And an archived page does not push TubeArchivist's own record out again.
        with db.get_db() as conn:
            wayback._store_video(
                conn, CHANNEL, "9qFiYu3Ls9M", title="Wayback again", published=None, precision=None,
                timestamp="20260101000000", original="https://www.youtube.com/watch?v=9qFiYu3Ls9M",
                kind="watch",
            )
            conn.commit()
        self.assertEqual(self.names()["9qFiYu3Ls9M"]["title"], "From TubeArchivist")

    def test_an_archived_page_replaces_a_folder_name(self) -> None:
        saved_names.import_lines([LINK], "x")
        with db.get_db() as conn:
            wayback._store_video(
                conn, CHANNEL, "9qFiYu3Ls9M", title="The Real Title", published=None, precision=None,
                timestamp="20250401000000", original="https://www.youtube.com/watch?v=9qFiYu3Ls9M",
                kind="watch",
            )
            conn.commit()

        stored = self.names()["9qFiYu3Ls9M"]
        self.assertEqual((stored["title"], stored["kind"], stored["source_label"]), ("The Real Title", "watch", None))
        self.assertEqual(stored["published"], "2025-03-12")

    def test_real_files_find_their_channel_through_the_download_folder(self) -> None:
        (self.source / CHANNEL / "JYU_SbiGV1M.mp4").write_bytes(b"video")
        (self.source / CHANNEL / "-b95fovRkDU.mp4").write_bytes(b"video")

        result = saved_names.import_lines([REAL, HLSFORM, HLSFORM_LOST_DASH], "real copies")

        self.assertEqual(result["names_new"], 2)
        self.assertEqual(result["skipped"], {"not_in_downloads": 1})
        names = self.names()
        self.assertEqual(names["JYU_SbiGV1M"]["title"], "＂Femcels＂ Are the Biggest Trolls in the Universe")
        self.assertEqual(names["-b95fovRkDU"]["title"], "Some Title")

    def test_only_plain_files_in_the_folder_are_imported(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text(LINK)
        (self.lists / "link.txt").symlink_to(outside)
        for bad in ("../outside.txt", "link.txt", "missing.txt", "x.sh", "", None, 7):
            with self.subTest(name=bad):
                with self.assertRaises(saved_names.SavedNamesError):
                    saved_names.import_listing(bad)
        self.assertEqual(saved_names.overview()["files"], [])
        self.assertEqual(self.names(), {})


class AppliedNamesTests(unittest.TestCase):
    """A saved name behaves like any other suggestion inside an investigation."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        (self.source / CHANNEL).mkdir(parents=True)
        self.target.mkdir()
        (self.root / "data").mkdir()
        (self.source / CHANNEL / "9qFiYu3Ls9M.mp4").write_bytes(b"video")
        for patcher in (
            patch.object(db, "DB_PATH", self.root / "data" / "videos.db"),
            patch.object(recovered_channels, "SOURCE_DIR", self.source),
            patch.object(recovered_channels, "TARGET_DIR", self.target),
            patch.object(recovered_channels, "HOST_SOURCE_BASE", self.source),
            patch.object(saved_names, "SOURCE_DIR", self.source),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.temporary_directory.cleanup)
        db.init_db()
        recovered_channels.reset_runtime_for_tests()
        self.addCleanup(recovered_channels.reset_runtime_for_tests)

    def test_use_all_names_fills_in_the_date_and_title_as_a_placeholder(self) -> None:
        saved_names.import_lines([LINK], "April 2026 library backup")
        case = recovered_channels.create_case(CHANNEL, "DaVoid", actor="tester")
        self.assertEqual(wayback.get_lookup(CHANNEL, case["case_id"])["ready_for_case"], 1)

        result = wayback.apply_suggestions(case["case_id"], "tester")

        self.assertEqual((result["applied"], result["failed"]), (1, []))
        (item,) = recovered_channels.list_items(case["case_id"], page=1, per_page=10)["items"]
        self.assertEqual(
            (item["manual_published"], item["manual_title"]),
            ("2025-03-12", "Life shouldn't be hard, it's made more difficult than needs to be"),
        )
        self.assertEqual(item["metadata_notes"], NAME_FROM_FOLDER_NOTE)
        self.assertTrue(item["name_from_folder"])
        self.assertEqual(wayback.get_lookup(CHANNEL, case["case_id"])["ready_for_case"], 0)
        # TubeArchivist's own record, arriving later, replaces the placeholder.
        export = '{"video_id": "9qFiYu3Ls9M", "channel_id": "%s", "title": "The Real: Title"}' % CHANNEL
        saved_names.import_lines([export], "March backup")
        self.assertEqual(wayback.get_lookup(CHANNEL, case["case_id"])["ready_for_case"], 1)
        wayback.apply_suggestions(case["case_id"], "tester")
        (item,) = recovered_channels.list_items(case["case_id"], page=1, per_page=10)["items"]
        self.assertEqual((item["manual_title"], item["metadata_notes"]), ("The Real: Title", None))


if __name__ == "__main__":
    unittest.main()
