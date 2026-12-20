"""Asking YouTube for the names of lost videos it still has."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from ta_organizerr import db, recovered_channels, wayback, youtube_names

from tests.test_recovered_channels import SECOND_VIDEO_ID, SOURCE_CHANNEL_ID, VIDEO_ID
from tests.test_recovered_consolidate import LostChannelCase


class AnswerTests(LostChannelCase):
    """How yt-dlp's real replies are read (texts copied from actual runs)."""

    def run_with(self, returncode: int, stdout: str = "", stderr: str = "") -> dict:
        reply = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
        with patch.object(youtube_names.subprocess, "run", return_value=reply) as run:
            answer = youtube_names.ask(VIDEO_ID)
        command = run.call_args.args[0]
        self.assertEqual(command[-2:], ["--", f"https://www.youtube.com/watch?v={VIDEO_ID}"])
        self.assertIn("--skip-download", command)
        return answer

    def test_a_video_that_is_still_there(self) -> None:
        answer = self.run_with(0, stdout=(
            '{"title": "Analysing Pessimists : Peter Wessel Zapffe", "upload_date": "20250216", '
            '"channel_id": "UCDVi89ma1V3skBm0Td9IuLw", "availability": "unlisted"}\n'
        ))
        self.assertEqual(
            (answer["state"], answer["title"], answer["published"], answer["detail"]),
            ("found", "Analysing Pessimists : Peter Wessel Zapffe", "2025-02-16", "unlisted"),
        )

    def test_what_youtube_says_when_it_is_not(self) -> None:
        replies = {
            "ERROR: [youtube] -JPmFGAKblY: Private video": "private",
            "ERROR: [youtube] 0sCfhQV-7MM: This video is unavailable": "gone",
            "ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader": "gone",
            "ERROR: [youtube] x: This video is no longer available because the YouTube account "
            "associated with this video has been terminated.": "gone",
            "ERROR: [youtube] x: Sign in to confirm you're not a bot": "blocked",
            "ERROR: unable to download video data: HTTP Error 429: Too Many Requests": "blocked",
            "ERROR: [youtube] x: Sign in to confirm your age": "restricted",
            "ERROR: something nobody has seen before": "error",
        }
        for stderr, state in replies.items():
            with self.subTest(stderr=stderr[:50]):
                self.assertEqual(self.run_with(1, stderr=stderr)["state"], state)

    def test_nothing_is_run_for_something_that_is_not_a_video_id(self) -> None:
        with patch.object(youtube_names.subprocess, "run") as run:
            self.assertEqual(youtube_names.ask("--exec=rm")["state"], "error")
        run.assert_not_called()


class LookupTests(LostChannelCase):
    def setUp(self) -> None:
        super().setUp()
        plan = recovered_channels.build_attach_plan(SOURCE_CHANNEL_ID, actor="tester")
        result = recovered_channels.apply_attach_plan(
            plan["plan_token"], plan["confirmation"], actor="tester"
        )
        self.case = self.case_id(result["case"])
        self.answers: dict[str, dict] = {}
        self.asked: list[str] = []
        for patcher in (
            patch.object(youtube_names, "ask", side_effect=self.fake_ask),
            patch.object(youtube_names, "_PAUSE_SECONDS", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_ask(self, video_id: str) -> dict:
        self.asked.append(video_id)
        return self.answers.get(video_id, {"state": "gone", "detail": "This video is unavailable"})

    def look(self, **kwargs) -> dict:
        return youtube_names.start(self.case, actor="tester", background=False, **kwargs)

    def test_a_found_name_becomes_the_suggestion_and_replaces_the_folder_name(self) -> None:
        self.answers[VIDEO_ID] = {
            "state": "found", "title": "Wolves In Sheep's Clothing", "published": "2020-10-15",
            "detail": "unlisted",
        }
        self.assertEqual(youtube_names.status(self.case)["to_ask"], 2)
        status_before = recovered_channels.get_case(self.case)["case"]["status"]

        job = self.look()

        self.assertEqual((job["status"], job["kind"], job["success_count"], job["fail_count"]),
                         ("completed", "names", 1, 1))
        self.assertEqual(recovered_channels.get_case(self.case)["case"]["status"], status_before)
        stored = wayback.get_lookup(SOURCE_CHANNEL_ID, self.case)
        self.assertEqual(stored["videos"][VIDEO_ID]["kind"], "youtube")
        self.assertEqual(stored["videos"][VIDEO_ID]["published"], "2020-10-15")
        self.assertIn(VIDEO_ID, stored["videos"][VIDEO_ID]["source_url"])
        self.assertEqual(stored["ready_for_case"], 1)
        status = youtube_names.status(self.case)
        self.assertEqual((status["answers"], status["to_ask"]), ({"found": 1, "gone": 1}, 0))

        wayback.apply_suggestions(self.case, "tester")

        item = {entry["video_id"]: entry for entry in self.items(self.case)}[VIDEO_ID]
        self.assertEqual(item["manual_title"], "Wolves In Sheep's Clothing")
        # The folder already gave the day; YouTube's title replaces the folder's wording.
        self.assertEqual(item["manual_published"], "2020-10-14")
        self.assertFalse(item["name_from_folder"])

    def test_a_video_is_not_asked_about_twice_unless_told_to(self) -> None:
        self.look()
        self.assertEqual(sorted(self.asked), sorted([VIDEO_ID, SECOND_VIDEO_ID]))

        with self.assertRaises(recovered_channels.RecoveredChannelError) as raised:
            self.look()
        self.assertIn("already been asked", str(raised.exception))

        self.asked.clear()
        self.look(again=True)
        self.assertEqual(len(self.asked), 2)

    def test_a_name_someone_typed_is_not_looked_up(self) -> None:
        item = {entry["video_id"]: entry for entry in self.items(self.case)}[VIDEO_ID]
        recovered_channels.update_item_metadata(self.case, item["item_id"], {"manual_title": "Mine"})

        self.look()

        self.assertEqual(self.asked, [SECOND_VIDEO_ID])

    def test_being_turned_away_stops_the_run_and_marks_nothing_as_gone(self) -> None:
        self.answers[SECOND_VIDEO_ID] = {"state": "blocked", "detail": "Sign in to confirm you're not a bot"}

        job = self.look()

        self.assertEqual(job["status"], "failed")
        self.assertIn("turned this server away", job["error"])
        self.assertIn("Nothing was marked as gone", job["error"])
        with db.get_db() as conn:
            states = {
                row["video_id"]: row["state"]
                for row in conn.execute("SELECT video_id, state FROM youtube_name_checks")
            }
        self.assertNotIn(SECOND_VIDEO_ID, states)
        # Both are still to be asked next time.
        self.assertEqual(youtube_names.status(self.case)["to_ask"], 2 - len(states))

    def test_a_real_title_is_not_overwritten_by_a_later_archived_page(self) -> None:
        self.answers[VIDEO_ID] = {"state": "found", "title": "From YouTube", "published": None}
        self.look()
        with db.get_db() as conn:
            wayback._store_video(
                conn, SOURCE_CHANNEL_ID, VIDEO_ID, title="From an old capture", published=None,
                precision=None, timestamp="20260101000000",
                original=f"https://www.youtube.com/watch?v={VIDEO_ID}", kind="watch",
            )
            conn.commit()

        self.assertEqual(
            wayback.get_lookup(SOURCE_CHANNEL_ID)["videos"][VIDEO_ID]["title"], "From YouTube"
        )
