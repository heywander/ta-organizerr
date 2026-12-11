from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from ta_organizerr import (
    availability,
    availability_designation,
    channel_watch,
    db,
    source_health,
)
from ta_organizerr.media_reservations import _reset_reservations_for_tests


CHANNEL = "UCtbyZ5js_2m1LLi4nrrnFfw"
OTHER = "UC" + "y" * 22
THIRD = "UC" + "z" * 22
VIDEO = "g58pQud8er0"
# The rename service reads the real clock and refuses evidence dated in the
# future, so the scenario clock starts well in the past.
T0 = (datetime.now(timezone.utc) - timedelta(days=20)).replace(minute=0, second=0, microsecond=0)
DELETED = ("deleted_explicit", "channel_does_not_exist")
TERMINATED = ("terminated_explicit", "channel_terminated")
ACCESSIBLE = ("accessible", "public_response")
UNCLEAR = ("transient_failure", "network_or_service_failure")


class ChannelWatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.target = base / "target"
        self.hidden = base / "hidden"
        self.data = base / "data"
        for path in (self.target, self.hidden, self.data):
            path.mkdir()
        self.start = MagicMock(return_value={"job_id": "job"})
        self.patchers = [
            patch.object(db, "DB_PATH", self.data / "videos.db"),
            patch.object(availability_designation, "TARGET_DIR", self.target),
            patch.object(availability_designation, "HIDDEN_DIR", self.hidden),
            patch.object(availability_designation, "DATA_DIR", self.data),
            patch.object(availability, "start_channel_check", self.start),
            patch.object(channel_watch, "CHANNEL_WATCH_ENABLED", True),
            patch.object(channel_watch, "CHANNEL_WATCH_RECHECK_DAYS", 0),
            patch.object(channel_watch, "CHANNEL_WATCH_AUTO_LABEL", False),
            patch.object(channel_watch, "CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT", 5),
        ]
        for patcher in self.patchers:
            patcher.start()
        db.init_db()
        _reset_reservations_for_tests()
        channel_watch.reset_runtime_for_tests()

    def tearDown(self) -> None:
        channel_watch.reset_runtime_for_tests()
        _reset_reservations_for_tests()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    # -- helpers ----------------------------------------------------------

    def channel(self, channel_id: str = CHANNEL, name: str = "Gone Channel",
                component: str | None = None) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO channel_identities (channel_id, display_name, provenance, "
                "storage_component, revision) VALUES (?, ?, 'normal', ?, 1)",
                (channel_id, name, component or name),
            )
            conn.commit()

    def observe(self, when: datetime, state: tuple[str, str], channel_id: str = CHANNEL) -> None:
        """Record an answer the way a finished check does."""
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO availability_observations (job_id, subject_type, subject_id, "
                "channel_id, normalized_state, reason_code, provider, observed_at) "
                "VALUES (?, 'channel', ?, ?, ?, ?, 'test', ?)",
                (f"job-{when.isoformat()}", channel_id, channel_id, *state, when.isoformat()),
            )
            conn.execute(
                "UPDATE channel_identities SET current_state = ?, current_reason_code = ?, "
                "current_state_at = ? WHERE channel_id = ?",
                (*state, when.isoformat(), channel_id),
            )
            conn.commit()

    def confirmed_gone(self, state: tuple[str, str] = DELETED, channel_id: str = CHANNEL) -> None:
        self.observe(T0, state, channel_id)
        self.observe(T0 + timedelta(hours=25), state, channel_id)

    def folder(self, component: str = "Gone Channel", channel_id: str = CHANNEL,
               video: str = VIDEO) -> Path:
        folder = self.target / component
        folder.mkdir()
        link = folder / f"{video}.mp4"
        link.symlink_to(f"/archive/{video}.mp4")
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, channel, channel_id, symlink, status) "
                "VALUES (?, ?, ?, ?, 'linked')",
                (video, component, channel_id, str(link)),
            )
            conn.commit()
        return folder

    def events(self, kind: str | None = None) -> list:
        with db.get_db() as conn:
            rows = conn.execute("SELECT * FROM source_health_events ORDER BY event_id").fetchall()
        return [row for row in rows if kind is None or row["kind"] == kind]

    def identity(self, channel_id: str = CHANNEL):
        with db.get_db() as conn:
            return conn.execute(
                "SELECT * FROM channel_identities WHERE channel_id = ?", (channel_id,)
            ).fetchone()

    def tick(self, when: datetime) -> dict:
        return channel_watch.tick(when, force=True)

    # -- follow-up checks -------------------------------------------------

    def test_the_second_check_runs_by_itself_once_24_hours_have_passed(self) -> None:
        self.channel()
        self.observe(T0, DELETED)
        self.assertIsNone(self.tick(T0 + timedelta(hours=1))["started"])
        self.assertIsNone(self.tick(T0 + timedelta(hours=23, minutes=59))["started"])
        self.start.assert_not_called()

        self.assertEqual(self.tick(T0 + timedelta(hours=24, minutes=1))["started"], CHANNEL)
        self.start.assert_called_once_with(CHANNEL, actor="channel-watch")

    def test_nothing_is_started_while_another_check_is_running(self) -> None:
        self.channel()
        self.observe(T0, TERMINATED)
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO availability_jobs (job_id, kind, channel_id, status) "
                "VALUES ('busy', 'channel', ?, 'running')",
                (CHANNEL,),
            )
            conn.commit()
        self.assertIsNone(self.tick(T0 + timedelta(hours=30))["started"])
        self.start.assert_not_called()

    def test_an_unclear_follow_up_is_asked_again_later_but_a_reachable_channel_is_left_alone(self) -> None:
        self.channel()
        self.observe(T0, DELETED)
        self.observe(T0 + timedelta(hours=25), UNCLEAR)
        self.assertIsNone(self.tick(T0 + timedelta(hours=26))["started"])
        self.assertEqual(self.tick(T0 + timedelta(hours=38))["started"], CHANNEL)

        self.start.reset_mock()
        channel_watch.reset_runtime_for_tests()
        self.observe(T0 + timedelta(hours=39), ACCESSIBLE)
        self.assertIsNone(self.tick(T0 + timedelta(hours=80))["started"])
        self.start.assert_not_called()

    def test_routine_rechecks_go_oldest_first_and_are_spaced_out(self) -> None:
        self.channel(CHANNEL, "One")
        self.channel(OTHER, "Two")
        self.channel(THIRD, "Three")
        self.observe(T0 - timedelta(days=9), ACCESSIBLE, OTHER)
        self.observe(T0 - timedelta(days=2), ACCESSIBLE, THIRD)
        with patch.object(channel_watch, "CHANNEL_WATCH_RECHECK_DAYS", 7):
            # Never checked comes first, then the oldest answer.
            self.assertEqual(self.tick(T0)["started"], CHANNEL)
            self.observe(T0, ACCESSIBLE, CHANNEL)
            self.assertIsNone(self.tick(T0 + timedelta(minutes=5))["started"])
            self.assertEqual(self.tick(T0 + timedelta(minutes=11))["started"], OTHER)
            self.observe(T0 + timedelta(minutes=11), ACCESSIBLE, OTHER)
            # The third was checked two days ago: not due.
            self.assertIsNone(self.tick(T0 + timedelta(minutes=30))["started"])
        # Switched off, nothing routine is started at all.
        channel_watch.reset_runtime_for_tests()
        self.start.reset_mock()
        self.assertIsNone(self.tick(T0 + timedelta(days=30))["started"])
        self.start.assert_not_called()

    def test_a_rate_limit_answer_pauses_every_automatic_check(self) -> None:
        self.channel(CHANNEL, "One")
        self.channel(OTHER, "Two")
        self.observe(T0, DELETED, CHANNEL)
        self.observe(T0, TERMINATED, OTHER)
        first = self.tick(T0 + timedelta(hours=25))["started"]
        self.assertIn(first, {CHANNEL, OTHER})
        self.observe(
            T0 + timedelta(hours=25),
            ("transient_failure", "rate_limited_or_challenged"),
            first,
        )
        self.start.reset_mock()
        self.assertIsNone(self.tick(T0 + timedelta(hours=25, minutes=2))["started"])
        self.assertIsNone(self.tick(T0 + timedelta(hours=30))["started"])
        self.start.assert_not_called()
        # Six hours on, the other waiting channel gets its follow-up.
        self.assertIsNotNone(self.tick(T0 + timedelta(hours=31, minutes=5))["started"])

    def test_a_tick_does_nothing_when_the_watch_is_turned_off(self) -> None:
        self.channel()
        self.confirmed_gone()
        with patch.object(channel_watch, "CHANNEL_WATCH_ENABLED", False):
            outcome = self.tick(T0 + timedelta(days=3))
        self.assertEqual(outcome, {"announced": 0, "labelled": None, "started": None})
        self.assertEqual(self.events(), [])

    # -- alerts -----------------------------------------------------------

    def test_a_confirmed_channel_is_announced_once(self) -> None:
        self.channel()
        self.observe(T0, DELETED)
        self.tick(T0 + timedelta(hours=1))
        self.assertEqual(self.events(), [])

        self.observe(T0 + timedelta(hours=25), DELETED)
        self.assertEqual(self.tick(T0 + timedelta(hours=26))["announced"], 1)
        self.assertEqual(self.tick(T0 + timedelta(hours=27))["announced"], 0)
        events = self.events("channel_gone")
        self.assertEqual(len(events), 1)
        line = source_health._event_line(
            "channel_gone", source_health._json(events[0]["details_json"], {})
        )
        self.assertIn("Gone Channel", line)
        self.assertIn("deleted", line)
        self.assertIn("review the folder label", line)
        self.assertNotIn("/", line.replace("Health, Online availability", ""))
        self.assertEqual(channel_watch.summary(), {"channels_gone": 1, "channels_back": 0})
        self.assertEqual(source_health.overview()["channels_gone"], 1)

    def test_a_channel_that_comes_back_and_goes_again_is_announced_again(self) -> None:
        self.channel()
        self.confirmed_gone(TERMINATED)
        self.tick(T0 + timedelta(hours=26))
        self.observe(T0 + timedelta(hours=30), ACCESSIBLE)
        self.tick(T0 + timedelta(hours=31))
        self.assertEqual(len(self.events("channel_gone")), 1)
        self.observe(T0 + timedelta(hours=40), TERMINATED)
        self.observe(T0 + timedelta(hours=65), TERMINATED)
        self.tick(T0 + timedelta(hours=66))
        self.assertEqual(len(self.events("channel_gone")), 2)

    def test_a_labelled_channel_that_answers_again_raises_one_alert(self) -> None:
        self.channel()
        self.folder()
        self.confirmed_gone(TERMINATED)
        plan = availability_designation.build_designation_plan(CHANNEL, "terminated")
        availability_designation.apply_designation(
            CHANNEL, plan["plan_token"], f"TERMINATE {CHANNEL}", actor="tester",
        )
        self.tick(T0 + timedelta(hours=26))
        self.assertEqual(self.events("channel_back"), [])

        self.observe(T0 + timedelta(hours=50), ACCESSIBLE)
        self.tick(T0 + timedelta(hours=51))
        self.tick(T0 + timedelta(hours=52))
        back = self.events("channel_back")
        self.assertEqual(len(back), 1)
        line = source_health._event_line(
            "channel_back", source_health._json(back[0]["details_json"], {})
        )
        self.assertIn("reachable again", line)
        self.assertIn("label can be removed", line)
        self.assertEqual(channel_watch.summary()["channels_back"], 1)
        # The label itself is not touched.
        self.assertEqual(self.identity()["designation"], "terminated")

    # -- automatic labelling ----------------------------------------------

    def test_with_labelling_off_nothing_is_renamed(self) -> None:
        self.channel()
        folder = self.folder()
        self.confirmed_gone()
        outcome = self.tick(T0 + timedelta(hours=26))
        self.assertIsNone(outcome["labelled"])
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.identity()["designation"], "none")
        self.assertEqual(channel_watch.get_settings()["auto_label"], False)

    def test_with_labelling_on_a_confirmed_folder_is_renamed_through_the_guarded_plan(self) -> None:
        self.channel()
        folder = self.folder()
        self.confirmed_gone()
        channel_watch.set_auto_label(True, "tester")
        self.assertTrue(channel_watch.get_settings()["auto_label"])

        outcome = self.tick(T0 + timedelta(hours=26))

        self.assertEqual(outcome["labelled"], CHANNEL)
        labelled = self.target / "Gone Channel [Deleted]"
        self.assertFalse(folder.exists())
        self.assertEqual(os.readlink(labelled / f"{VIDEO}.mp4"), f"/archive/{VIDEO}.mp4")
        identity = self.identity()
        self.assertEqual(
            (identity["designation"], identity["designation_confirmed_by"]),
            ("deleted", "automatic"),
        )
        self.assertEqual(len(self.events("channel_labelled")), 1)
        gone = source_health._json(self.events("channel_gone")[0]["details_json"], {})
        self.assertIn("labelled automatically", source_health._event_line("channel_gone", gone))
        # Done once; later ticks find nothing left to do.
        self.assertIsNone(self.tick(T0 + timedelta(hours=27))["labelled"])
        self.assertEqual(channel_watch.summary()["channels_gone"], 0)

    def test_the_kind_of_evidence_decides_the_label(self) -> None:
        self.channel(component="Banned Channel", name="Banned Channel")
        self.folder("Banned Channel")
        self.confirmed_gone(TERMINATED)
        channel_watch.set_auto_label(True, "tester")
        self.tick(T0 + timedelta(hours=26))
        self.assertTrue((self.target / "Banned Channel [Terminated]").is_dir())
        self.assertEqual(self.identity()["designation"], "terminated")

    def test_a_channel_without_a_library_folder_is_left_for_a_person(self) -> None:
        # For instance a channel whose name was lost and is not rebuilt yet.
        self.channel(name=CHANNEL, component=None)
        self.confirmed_gone()
        channel_watch.set_auto_label(True, "tester")
        outcome = self.tick(T0 + timedelta(hours=26))
        self.assertIsNone(outcome["labelled"])
        identity = self.identity()
        self.assertEqual(identity["designation"], "none")
        self.assertEqual(self.events("channel_label_blocked"), [])
        # The alert still went out.
        self.assertEqual(len(self.events("channel_gone")), 1)

    def test_a_blocked_plan_is_reported_once_and_tried_again_a_day_later(self) -> None:
        self.channel()
        self.folder()
        (self.hidden / "Gone Channel").mkdir()  # the same folder in both roots
        self.confirmed_gone()
        channel_watch.set_auto_label(True, "tester")

        self.assertIsNone(self.tick(T0 + timedelta(hours=26))["labelled"])
        self.assertIsNone(self.tick(T0 + timedelta(hours=27))["labelled"])
        blocked = self.events("channel_label_blocked")
        self.assertEqual(len(blocked), 1)
        self.assertIn(
            "both Target and Hidden",
            source_health._event_line(
                "channel_label_blocked", source_health._json(blocked[0]["details_json"], {})
            ),
        )
        self.assertEqual(self.identity()["designation"], "none")

        (self.hidden / "Gone Channel").rmdir()
        self.assertIsNone(self.tick(T0 + timedelta(hours=30))["labelled"])  # too soon
        self.assertEqual(self.tick(T0 + timedelta(hours=51))["labelled"], CHANNEL)

    def test_a_label_an_administrator_removed_is_not_put_back(self) -> None:
        self.channel()
        self.folder()
        self.confirmed_gone()
        channel_watch.set_auto_label(True, "tester")
        self.tick(T0 + timedelta(hours=26))
        self.assertEqual(self.identity()["designation"], "deleted")

        removal = availability_designation.build_designation_plan(CHANNEL, "none")
        availability_designation.apply_designation(
            CHANNEL, removal["plan_token"], f"REMOVE LABEL {CHANNEL}",
            actor="tester", designation="none",
        )
        for hours in (27, 60, 200):
            self.assertIsNone(self.tick(T0 + timedelta(hours=hours))["labelled"])
        self.assertEqual(self.identity()["designation"], "none")
        self.assertTrue((self.target / "Gone Channel").is_dir())

    def test_the_daily_limit_caps_automatic_renames(self) -> None:
        for index, channel_id in enumerate((CHANNEL, OTHER, THIRD)):
            name = f"Gone {index}"
            self.channel(channel_id, name)
            self.folder(name, channel_id, video=f"video{index:06d}")
            self.confirmed_gone(DELETED, channel_id)
        channel_watch.set_auto_label(True, "tester")
        with patch.object(channel_watch, "CHANNEL_WATCH_AUTO_LABEL_DAILY_LIMIT", 2):
            start = T0 + timedelta(hours=26)
            labelled = [self.tick(start + timedelta(minutes=minute))["labelled"] for minute in range(4)]
        self.assertEqual(len([item for item in labelled if item]), 2)
        with db.get_db() as conn:
            done = conn.execute(
                "SELECT COUNT(*) FROM channel_identities WHERE designation = 'deleted'"
            ).fetchone()[0]
        self.assertEqual(done, 2)


if __name__ == "__main__":
    unittest.main()
