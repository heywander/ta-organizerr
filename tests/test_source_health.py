from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from ta_organizerr import (
    availability,
    db,
    media_reservations,
    reconciliation,
    recovered_channels,
    salvage,
    source_health,
    ta_api,
)


CHANNEL = "UCtbyZ5js_2m1LLi4nrrnFfw"
OTHER_CHANNEL = "UC" + "y" * 22
VIDEO = "abcdefghijk"
SECOND = "lmnopqrstuv"
THIRD = "wxyzABCDEFG"
FOURTH = "HIJKLMNOPQR"
T0 = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
MOOV_ERROR = "moov atom not found"


def mp4_bytes(payload: bytes = b"x" * 64, *, moov: bool = True, cut: int = 0) -> bytes:
    """A tiny file with real MP4 box framing (not decodable media)."""
    data = struct.pack(">I4s", 16, b"ftyp") + b"isom\x00\x00\x00\x00"
    if moov:
        data += struct.pack(">I4s", 8, b"moov")
    data += struct.pack(">I4s", 8 + len(payload), b"mdat") + payload
    return data[: len(data) - cut] if cut else data


def diagnosis(sha: str, *, clean: bool = True, height: int = 1080, duration: float = 100.0):
    """A salvage diagnosis shaped like the real one, healthy or damaged."""
    stream = {
        "type": "video", "index": 0, "clean": clean,
        "decoded_duration_seconds": duration if clean else duration / 2,
        "declared_duration_seconds": duration,
        "messages": [] if clean else ["corrupt decoded frame"],
    }
    return {
        "assessment": "healthy" if clean else "damaged",
        "input_sha256": sha,
        "expected_duration_seconds": None,
        "source": {
            "decode": {"streams": [stream]},
            "warnings": [] if clean else ["At least one audio/video stream did not fully decode cleanly."],
            "streams": [{"type": "video", "height": height}],
            "declared_duration_seconds": duration,
            "duration_seconds": duration,
            "readable_duration_seconds": stream["decoded_duration_seconds"],
        },
    }


class FakeSalvage:
    """Stands in for the decode worker so tests decide each job's outcome."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.started: list[dict] = []
        self.refuse: tuple[str, int] | None = None

    def start_job(self, source_path, mode, **kwargs):
        if self.refuse is not None:
            return None, self.refuse[0], self.refuse[1]
        job_id = f"job{len(self.started) + 1}"
        job = {"id": job_id, "status": "running", "path": source_path, **kwargs}
        self.jobs[job_id] = job
        self.started.append(job)
        return dict(job), None, 202

    def get_job(self, job_id):
        job = self.jobs.get(job_id)
        return dict(job) if job is not None else None

    def discard_job(self, job_id):
        return self.jobs.pop(job_id, None) is not None

    def active_job_count(self):
        return sum(1 for job in self.jobs.values() if job["status"] in {"queued", "running"})

    def finish(self, result=None, *, status="completed", error=None):
        job = self.started[-1]
        job.update({"status": status, "result": result, "error": error})


class SourceHealthTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.data = self.root / "data"
        self.salvage_dir = self.data / "media-salvage"
        for path in (self.source, self.data):
            path.mkdir()
        self.probe_errors: dict[str, str] = {}
        self.fake = FakeSalvage()
        self.ta_video = {
            "channel": {"channel_id": CHANNEL},
            "media_url": f"/youtube/{CHANNEL}/{VIDEO}.mp4",
            "player": {"duration": 100},
            "streams": [{"type": "video", "height": 1080}],
        }
        self.queue_item: dict | None = None
        self.mocks = {
            "support": MagicMock(return_value=(True, None, "v0.6.0")),
            "get_video": MagicMock(side_effect=lambda _id: self.ta_video),
            "get_item": MagicMock(side_effect=lambda _id: self.queue_item),
            "request": MagicMock(return_value="task-1"),
            "delete_item": MagicMock(return_value=True),
            "probe": MagicMock(return_value={"state": "available", "reason_code": "public"}),
            "channel_probe": MagicMock(
                return_value={"state": "accessible", "reason_code": "channel_page"}
            ),
        }
        self.patchers = [
            patch.object(db, "DB_PATH", self.data / "videos.db"),
            patch.object(source_health, "SOURCE_DIR", self.source),
            patch.object(source_health, "SALVAGE_DIR", self.salvage_dir),
            patch.object(source_health, "DATA_DIR", self.data),
            patch.object(source_health, "SOURCE_HEALTH_SETTLE_MINUTES", 0),
            patch.object(source_health, "SOURCE_HEALTH_CONFIRM_MINUTES", 60),
            patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", ""),
            patch.object(reconciliation, "SOURCE_DIR", self.source),
            patch.object(salvage, "SALVAGE_DIR", self.salvage_dir),
            patch.object(salvage, "MEDIA_ROOTS", (self.source, self.salvage_dir)),
            patch.object(salvage, "_quick_probe_path", side_effect=self.fake_probe),
            patch.object(salvage, "start_job", side_effect=self.fake.start_job),
            patch.object(salvage, "get_job", side_effect=self.fake.get_job),
            patch.object(salvage, "discard_job", side_effect=self.fake.discard_job),
            patch.object(salvage, "active_job_count", side_effect=self.fake.active_job_count),
            patch.object(ta_api, "redownload_support", self.mocks["support"]),
            patch.object(ta_api, "get_video", self.mocks["get_video"]),
            patch.object(ta_api, "get_download_item", self.mocks["get_item"]),
            patch.object(ta_api, "request_redownload", self.mocks["request"]),
            patch.object(ta_api, "delete_download_item", self.mocks["delete_item"]),
            patch.object(availability, "_rate_limited_video_probe", self.mocks["probe"]),
            patch.object(availability, "probe", self.mocks["channel_probe"]),
        ]
        for patcher in self.patchers:
            patcher.start()
        db.init_db()
        media_reservations._reset_reservations_for_tests()
        recovered_channels.reset_runtime_for_tests()
        source_health.reset_runtime_for_tests()

    def tearDown(self) -> None:
        source_health.reset_runtime_for_tests()
        media_reservations._reset_reservations_for_tests()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    # -- helpers ----------------------------------------------------------

    def fake_probe(self, path, *, expected_identity, expected_video_id, timeout_seconds=10.0):
        error = self.probe_errors.get(expected_video_id)
        if error:
            return None, error
        return {
            "duration_seconds": 100.0,
            "streams": [{"type": "video", "height": 1080}],
        }, None

    def media(self, video_id: str = VIDEO, *, channel: str = CHANNEL, data: bytes | None = None,
              name: str | None = None) -> Path:
        folder = self.source / channel
        folder.mkdir(exist_ok=True)
        path = folder / (name or f"{video_id}.mp4")
        path.write_bytes(data if data is not None else mp4_bytes())
        return path

    def row(self, video_id: str = VIDEO):
        with db.get_db() as conn:
            return conn.execute(
                "SELECT * FROM source_health WHERE video_id = ?", (video_id,)
            ).fetchone()

    def attempt(self, redownload_id: str):
        with db.get_db() as conn:
            return conn.execute(
                "SELECT * FROM source_redownloads WHERE redownload_id = ?", (redownload_id,)
            ).fetchone()

    def events(self, kind: str | None = None) -> list:
        with db.get_db() as conn:
            rows = conn.execute("SELECT * FROM source_health_events ORDER BY event_id").fetchall()
        return [row for row in rows if kind is None or row["kind"] == kind]

    def make_bad(self, video_id: str = VIDEO, *, data: bytes | None = None) -> Path:
        """A file that failed to open twice, an hour apart: confirmed bad."""
        path = self.media(video_id, data=data)
        self.probe_errors[video_id] = MOOV_ERROR
        source_health.run_quick_sweep(T0)
        source_health._recheck_due_suspects(T0 + timedelta(minutes=61))
        self.assertEqual(self.row(video_id)["state"], "bad")
        return path

    def step(self, now: datetime) -> str | None:
        return source_health._advance_redownloads(now)

    def advance_to_downloading(self, redownload_id: str, now: datetime) -> datetime:
        for expected in ("queued", "probing", "backing_up", "requesting"):
            self.assertEqual(self.attempt(redownload_id)["status"], expected)
            self.step(now)
        self.assertEqual(self.attempt(redownload_id)["status"], "downloading")
        return now

    def replace_file(self, path: Path, data: bytes) -> str:
        """Swap in new bytes the way a same-filesystem move would."""
        fresh = path.with_name(f".{path.name}.new")
        fresh.write_bytes(data)
        os.replace(fresh, path)
        return hashlib.sha256(data).hexdigest()


class LayoutTests(unittest.TestCase):
    def check(self, data: bytes) -> str | None:
        with tempfile.NamedTemporaryFile() as handle:
            handle.write(data)
            handle.flush()
            fd = os.open(handle.name, os.O_RDONLY)
            try:
                return source_health.mp4_layout_problem(fd, len(data))
            finally:
                os.close(fd)

    def test_sound_layout_passes(self) -> None:
        self.assertIsNone(self.check(mp4_bytes()))

    def test_missing_index_is_reported(self) -> None:
        self.assertIn("no index", self.check(mp4_bytes(moov=False)))

    def test_cut_short_file_is_reported(self) -> None:
        self.assertIn("cut short", self.check(mp4_bytes(cut=20)))

    def test_impossible_box_size_is_reported(self) -> None:
        self.assertIn("impossible size", self.check(struct.pack(">I4s", 4, b"ftyp") + b"\x00" * 32))

    def test_zeroed_file_has_no_index(self) -> None:
        self.assertIn("no index", self.check(b"\x00" * 64))


class QuickSweepTests(SourceHealthTestCase):
    def test_healthy_files_are_tracked_and_unchanged_ones_skipped(self) -> None:
        self.media(VIDEO)
        self.media(SECOND)
        first = source_health.run_quick_sweep(T0)
        self.assertEqual((first["status"], first["checked"], first["flagged"]), ("completed", 2, 0))
        self.assertEqual(self.row()["state"], "ok")
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(hours=1))["checked"], 0)
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(hours=2), force=True)["checked"], 2)
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(days=8))["checked"], 2)
        self.assertEqual(self.events(), [])

    def test_files_that_cannot_be_owned_or_are_still_settling_are_left_out(self) -> None:
        self.media(VIDEO)
        self.media(name="no id here.mp4")
        self.media(SECOND)
        self.media(SECOND, channel=OTHER_CHANNEL)
        # A channel with a recovered-channel investigation: the investigation's
        # own file is left to it, but a file TubeArchivist still manages in
        # the same folder is checked like any other.
        mixed_channel = "UC" + "r" * 22
        recovered = "zyxwvutsrqp"
        still_managed = "ponmlkjihgf"
        recovered_path = self.media(recovered, channel=mixed_channel)
        self.media(still_managed, channel=mixed_channel)
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO recovered_channel_cases (case_id, source_channel_id, "
                "target_channel_name, target_component) VALUES ('c1', ?, 'Lost', 'Lost [Recovered]')",
                (mixed_channel,),
            )
            conn.execute(
                "INSERT INTO recovered_channel_items (item_id, case_id, video_id, source_path, "
                "suffix, size_bytes, device, inode, mtime_ns, ctime_ns) "
                "VALUES ('i1', 'c1', ?, ?, '.mp4', 1, 1, 1, 1, 1)",
                (recovered, str(recovered_path)),
            )
            conn.commit()
        self.assertEqual(source_health.run_quick_sweep(T0)["checked"], 2)
        self.assertIsNotNone(self.row(VIDEO))
        self.assertIsNone(self.row(SECOND))
        self.assertIsNone(self.row(recovered))
        self.assertIsNotNone(self.row(still_managed))
        # A channel check on that folder covers the managed file too.
        scoped = source_health.run_quick_sweep(
            T0 + timedelta(minutes=5), force=True, channel=mixed_channel
        )
        self.assertEqual(scoped["status"], "completed")
        self.assertEqual(scoped["checked"], 1)

        with patch.object(source_health, "SOURCE_HEALTH_SETTLE_MINUTES", 60):
            self.media("AAAAAAAAAAA")
            real_now = datetime.now(timezone.utc)
            result = source_health.run_quick_sweep(real_now, force=True)
        self.assertEqual(result["checked"], 0)
        self.assertGreaterEqual(result["settling"], 2)

    def test_a_file_that_will_not_open_is_bad_only_after_a_second_look(self) -> None:
        self.media(VIDEO)
        self.probe_errors[VIDEO] = MOOV_ERROR
        source_health.run_quick_sweep(T0)
        self.assertEqual(self.row()["state"], "suspect")
        self.assertEqual(self.events("bad"), [])

        source_health._recheck_due_suspects(T0 + timedelta(minutes=30))
        self.assertEqual(self.row()["state"], "suspect")

        source_health._recheck_due_suspects(T0 + timedelta(minutes=61))
        row = self.row()
        self.assertEqual((row["state"], row["confirmed"]), ("bad", 1))
        self.assertIn("moov", row["state_reason"])
        self.assertEqual(len(self.events("bad")), 1)

        # Still bad on later sweeps, without a second alert.
        source_health.run_quick_sweep(T0 + timedelta(days=8))
        self.assertEqual(len(self.events("bad")), 1)

    def test_new_bytes_start_over(self) -> None:
        path = self.make_bad()
        del self.probe_errors[VIDEO]
        path.write_bytes(mp4_bytes(b"y" * 200))
        source_health.run_quick_sweep(T0 + timedelta(hours=3))
        row = self.row()
        self.assertEqual((row["state"], row["confirmed"], row["quick_fail_count"]), ("ok", 0, 0))
        self.assertEqual(len(self.events("recovered")), 1)

    def test_a_timeout_or_read_error_never_marks_a_file(self) -> None:
        self.media(VIDEO)
        for error in ("ffprobe exceeded its time limit", "pipe: Input/output error"):
            self.probe_errors[VIDEO] = error
            source_health.run_quick_sweep(T0, force=True)
            source_health._recheck_due_suspects(T0 + timedelta(hours=2))
            self.assertEqual(self.row()["state"], "unchecked")
        self.assertEqual(self.events(), [])

    def test_many_failures_at_once_are_treated_as_a_storage_problem(self) -> None:
        for index in range(25):
            video_id = f"vid{index:08d}"
            self.media(video_id)
            if index < 5:
                self.probe_errors[video_id] = MOOV_ERROR
        result = source_health.run_quick_sweep(T0)
        self.assertEqual(result["status"], "storage_problem")
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0], 0)
        self.assertEqual(len(self.events("storage_problem")), 1)
        self.assertIsNotNone(source_health.overview()["storage_problem"])

        source_health.run_quick_sweep(T0 + timedelta(hours=1))
        self.assertEqual(len(self.events("storage_problem")), 1)

        self.probe_errors.clear()
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(hours=2))["status"], "completed")
        self.assertIsNone(source_health.overview()["storage_problem"])

    def test_a_vanished_library_keeps_its_records(self) -> None:
        paths = [self.media(f"vid{index:08d}") for index in range(22)]
        source_health.run_quick_sweep(T0)
        for path in paths[:15]:
            path.unlink()
        result = source_health.run_quick_sweep(T0 + timedelta(days=1))
        self.assertEqual(result["status"], "storage_problem")
        self.assertIn("7 of 22", result["message"])
        for path in paths[15:]:
            path.unlink()
        self.assertEqual(
            source_health.run_quick_sweep(T0 + timedelta(days=2))["status"], "storage_problem"
        )
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_health").fetchone()[0], 22)

    def test_a_single_deleted_file_is_forgotten(self) -> None:
        self.media(VIDEO)
        gone = self.media(SECOND)
        source_health.run_quick_sweep(T0)
        gone.unlink()
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(days=1))["removed"], 1)
        self.assertIsNone(self.row(SECOND))

    def test_decoder_noise_is_turned_into_a_plain_finding(self) -> None:
        raw = (
            "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x55ad6474d7c0] moov atom not found\n"
            "/proc/self/fd/13: Invalid data found when processing input"
        )
        readable = source_health._readable_error(raw)
        self.assertIn("no index", readable)
        self.assertNotIn("0x55ad", readable)
        self.assertNotIn("/proc/self/fd", readable)
        other = source_health._readable_error(
            "[matroska,webm @ 0x1f] EBML header parsing failed\n/proc/self/fd/9: Invalid data"
        )
        self.assertEqual(other, "EBML header parsing failed Invalid data")
        self.assertEqual(source_health._classify_probe_error(raw), "invalid")

    def test_a_deleted_file_with_a_kept_copy_stays_listed(self) -> None:
        path = self.make_bad()
        rid = source_health.request_redownload(VIDEO, trigger="manual", actor="t", now=T0)["id"]
        now = T0 + timedelta(hours=2)
        for _ in range(4):
            source_health._advance_redownloads(now)
        self.queue_item = {"youtube_id": VIDEO, "message": "ERROR: gone"}
        source_health._advance_redownloads(now + timedelta(seconds=20))
        self.assertEqual(self.attempt(rid)["status"], "failed")
        self.media(SECOND)
        path.unlink()
        result = source_health.run_quick_sweep(T0 + timedelta(days=1))
        self.assertEqual(result["removed"], 0)
        listed = source_health.list_videos("redownloads")["videos"][0]
        self.assertEqual(listed["backup_redownload_id"], rid)
        source_health.delete_backup(rid, "tester")
        self.assertEqual(source_health.run_quick_sweep(T0 + timedelta(days=2))["removed"], 1)

    def test_a_cut_short_file_with_a_readable_index_gets_a_full_decode(self) -> None:
        self.media(VIDEO, data=mp4_bytes(cut=20))
        source_health.run_quick_sweep(T0)
        row = self.row()
        self.assertEqual(row["state"], "suspect")
        self.assertIsNotNone(row["deep_requested_at"])
        self.assertIn("cut short", row["state_reason"])

        source_health._advance_deep(T0 + timedelta(minutes=1))
        self.assertTrue(self.fake.started[-1]["background"])
        self.fake.finish(diagnosis("a" * 64))
        source_health._advance_deep(T0 + timedelta(minutes=2))
        self.assertEqual(self.row()["state"], "ok")
        # The same layout note is not raised again for the same bytes.
        source_health.run_quick_sweep(T0 + timedelta(days=8))
        self.assertEqual(self.row()["state"], "ok")


class DeepPassTests(SourceHealthTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.media(VIDEO)
        source_health.run_quick_sweep(T0)

    def test_serious_damage_is_bad_and_confirmed_by_a_later_second_decode(self) -> None:
        source_health._advance_deep(T0)
        self.assertEqual(len(self.fake.started), 1)
        self.fake.finish(diagnosis("b" * 64, clean=False))
        source_health._advance_deep(T0 + timedelta(minutes=1))
        row = self.row()
        self.assertEqual((row["state"], row["confirmed"]), ("bad", 0))
        self.assertEqual(len(self.events("bad")), 1)

        source_health._advance_deep(T0 + timedelta(minutes=10))
        self.assertEqual(len(self.fake.started), 1)

        source_health._advance_deep(T0 + timedelta(minutes=62))
        self.assertEqual(len(self.fake.started), 2)
        self.fake.finish(diagnosis("b" * 64, clean=False))
        source_health._advance_deep(T0 + timedelta(minutes=63))
        row = self.row()
        self.assertEqual((row["state"], row["confirmed"]), ("bad", 1))
        self.assertIsNone(row["deep_requested_at"])
        self.assertEqual(len(self.events("bad")), 1)

    def test_background_decodes_wait_for_other_work(self) -> None:
        self.fake.jobs["user"] = {"id": "user", "status": "running"}
        source_health._advance_deep(T0)
        self.assertEqual(self.fake.started, [])
        del self.fake.jobs["user"]
        with patch.object(recovered_channels, "inspection_active", return_value=True):
            source_health._advance_deep(T0)
        self.assertEqual(self.fake.started, [])
        source_health._advance_deep(T0)
        self.assertEqual(len(self.fake.started), 1)

    def test_a_decode_cancelled_for_an_operator_leaves_the_file_unjudged(self) -> None:
        source_health._advance_deep(T0)
        self.fake.finish(status="cancelled")
        source_health._advance_deep(T0 + timedelta(minutes=1))
        row = self.row()
        self.assertEqual((row["state"], row["deep_status"]), ("ok", None))
        source_health._advance_deep(T0 + timedelta(minutes=5))
        self.assertEqual(len(self.fake.started), 1)
        with patch.object(source_health, "_last_routine_deep", None):
            source_health._advance_deep(T0 + timedelta(minutes=12))
        self.assertEqual(len(self.fake.started), 2)

    def test_routine_decodes_are_spaced_out(self) -> None:
        self.media(SECOND)
        source_health.run_quick_sweep(T0, force=True)
        with patch.object(source_health, "SOURCE_HEALTH_DEEP_PER_HOUR", 4):
            source_health._advance_deep(T0)
            self.fake.finish(diagnosis("c" * 64))
            source_health._advance_deep(T0 + timedelta(minutes=1))
            source_health._advance_deep(T0 + timedelta(minutes=5))
            self.assertEqual(len(self.fake.started), 1)
            source_health._advance_deep(T0 + timedelta(minutes=16))
            self.assertEqual(len(self.fake.started), 2)
        self.assertEqual(source_health.overview()["deep_checked"], 1)

    def test_turning_the_routine_pass_off_still_decodes_suspects(self) -> None:
        with patch.object(source_health, "SOURCE_HEALTH_DEEP_PER_HOUR", 0):
            source_health._advance_deep(T0)
            self.assertEqual(self.fake.started, [])
            source_health.request_recheck(VIDEO)
            source_health._advance_deep(T0)
            self.assertEqual(len(self.fake.started), 1)

    def test_a_container_the_decoder_cannot_parse_counts_as_a_failed_open(self) -> None:
        source_health._advance_deep(T0)
        self.fake.finish(status="failed", error=MOOV_ERROR)
        source_health._advance_deep(T0 + timedelta(minutes=1))
        self.assertEqual(self.row()["state"], "suspect")
        self.fake.finish(status="failed", error="Media source bytes changed during diagnosis")


class ChannelCheckTests(SourceHealthTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.media(VIDEO)
        self.media(SECOND)
        self.media(THIRD, channel=OTHER_CHANNEL)
        source_health.run_quick_sweep(T0)

    def check(self, channel: str = CHANNEL, now: datetime = T0) -> dict:
        """Ask for a channel check and let its quick part finish."""
        result = source_health.request_channel_check(channel, "tester", now)
        if source_health._sweep_thread is not None:
            source_health._sweep_thread.join(timeout=10)
        return result

    def test_every_file_in_the_channel_is_queued_and_no_other(self) -> None:
        result = self.check()
        self.assertEqual((result["queued"], result["quick_check_started"]), (2, True))
        self.assertEqual(result["channel"]["check_queued"], 2)
        for video_id in (VIDEO, SECOND):
            row = self.row(video_id)
            self.assertEqual((row["deep_batch"], row["state"]), (CHANNEL, "ok"))
            self.assertIsNotNone(row["deep_requested_at"])
        self.assertIsNone(self.row(THIRD)["deep_requested_at"])
        self.assertEqual(source_health.overview()["channel_check_queued"], 2)
        self.assertEqual(self.events(), [])

    def test_the_queued_decodes_run_back_to_back_and_clear_the_queue(self) -> None:
        self.check()
        with patch.object(source_health, "SOURCE_HEALTH_DEEP_PER_HOUR", 0):
            source_health._advance_deep(T0)
            self.assertTrue(self.fake.started[0]["path"].endswith(f"{VIDEO}.mp4"))
            self.fake.finish(diagnosis("a" * 64))
            source_health._advance_deep(T0 + timedelta(seconds=15))
            source_health._advance_deep(T0 + timedelta(seconds=30))
            self.assertTrue(self.fake.started[1]["path"].endswith(f"{SECOND}.mp4"))
            self.fake.finish(diagnosis("b" * 64, clean=False))
            source_health._advance_deep(T0 + timedelta(seconds=45))
            # The other channel was never asked for, and routine checks are off.
            source_health._advance_deep(T0 + timedelta(minutes=5))
        self.assertEqual(len(self.fake.started), 2)
        channel = source_health._channel_payload(CHANNEL)
        self.assertEqual(
            (channel["check_queued"], channel["deep_checked"], channel["bad"]), (0, 2, 1)
        )
        self.assertEqual(self.row(VIDEO)["state"], "ok")
        second = self.row(SECOND)
        # The damaged one keeps its ordinary confirming decode, outside the batch.
        self.assertEqual((second["state"], second["deep_batch"]), ("bad", None))
        self.assertIsNotNone(second["deep_requested_at"])

    def test_a_single_request_goes_ahead_of_a_channel_check(self) -> None:
        self.check()
        source_health.request_recheck(THIRD)
        source_health._advance_deep(T0 + timedelta(minutes=1))
        self.assertTrue(self.fake.started[0]["path"].endswith(f"{THIRD}.mp4"))

    def test_stopping_withdraws_only_what_the_channel_check_queued(self) -> None:
        source_health.request_recheck(SECOND)
        result = self.check()
        self.assertEqual(result["queued"], 1)
        stopped = source_health.cancel_channel_check(CHANNEL, "tester")
        self.assertEqual((stopped["withdrawn"], stopped["channel"]["check_queued"]), (1, 0))
        self.assertIsNone(self.row(VIDEO)["deep_requested_at"])
        self.assertIsNotNone(self.row(SECOND)["deep_requested_at"])

    def test_the_quick_part_finds_a_file_that_no_longer_opens_and_new_files(self) -> None:
        self.probe_errors[SECOND] = MOOV_ERROR
        self.media(FOURTH)
        result = self.check(now=T0 + timedelta(hours=1))
        self.assertEqual(result["queued"], 2)
        broken = self.row(SECOND)
        self.assertEqual((broken["state"], broken["deep_requested_at"]), ("suspect", None))
        self.assertEqual(self.row(FOURTH)["deep_batch"], CHANNEL)
        self.assertEqual(source_health._channel_payload(CHANNEL)["check_queued"], 2)
        # A channel check leaves the library sweep's own clock alone.
        with db.get_db() as conn:
            last = source_health._config_get(conn, source_health._KEY_LAST_SWEEP)
        self.assertEqual(source_health._parse(last), T0)

    def test_a_channel_check_never_forgets_files_or_raises_a_library_alert(self) -> None:
        for path in (self.source / CHANNEL).iterdir():
            path.unlink()
        result = source_health.run_quick_sweep(T0 + timedelta(hours=1), force=True, channel=CHANNEL)
        self.assertEqual(result["status"], "skipped")
        self.assertIsNotNone(self.row(VIDEO))
        self.assertIsNone(source_health.overview()["storage_problem"])
        self.assertEqual(self.events(), [])

    def test_a_cut_short_file_in_the_channel_is_still_listed_as_a_suspect(self) -> None:
        self.media(FOURTH, data=mp4_bytes(cut=10))
        self.check(now=T0 + timedelta(hours=1))
        row = self.row(FOURTH)
        self.assertEqual((row["state"], row["deep_batch"]), ("suspect", None))
        source_health._advance_deep(T0 + timedelta(hours=1))
        self.assertTrue(self.fake.started[0]["path"].endswith(f"{FOURTH}.mp4"))

    def test_unknown_channels_and_a_disabled_feature_are_refused(self) -> None:
        with self.assertRaises(source_health.SourceHealthError) as missing:
            source_health.request_channel_check("UC" + "z" * 22, "tester")
        self.assertEqual(missing.exception.status, 404)
        with patch.object(source_health, "SOURCE_HEALTH_ENABLED", False):
            with self.assertRaises(source_health.SourceHealthError) as off:
                source_health.request_channel_check(CHANNEL, "tester")
        self.assertEqual(off.exception.status, 409)
        self.assertIsNone(self.row(VIDEO)["deep_requested_at"])

    def test_channels_are_listed_with_counts_and_filter_the_video_list(self) -> None:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title, channel) VALUES (?, 'A video', 'Zed Channel')",
                (VIDEO,),
            )
            conn.commit()
        channels = source_health.list_channels()
        self.assertEqual(
            [(item["channel_id"], item["name"], item["tracked"]) for item in channels],
            [(OTHER_CHANNEL, OTHER_CHANNEL, 1), (CHANNEL, "Zed Channel", 2)],
        )
        listing = source_health.list_videos("all", channel=OTHER_CHANNEL)
        self.assertEqual([video["video_id"] for video in listing["videos"]], [THIRD])
        self.assertEqual(source_health.list_videos("all")["total"], 3)


class RedownloadTests(SourceHealthTestCase):
    def start(self, video_id: str = VIDEO, trigger: str = "manual") -> str:
        return source_health.request_redownload(video_id, trigger=trigger, actor="tester", now=T0)["id"]

    def backup_file(self, redownload_id: str) -> Path:
        return Path(self.attempt(redownload_id)["backup_path"])

    def test_a_confirmed_bad_video_is_replaced_and_the_copy_removed(self) -> None:
        path = self.make_bad()
        old_bytes = path.read_bytes()
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title, channel, video_codec, audio_codec) "
                "VALUES (?, 'A Title', 'A Channel', 'h264', 'aac')",
                (VIDEO,),
            )
            conn.commit()
        now = T0 + timedelta(hours=2)
        rid = self.start()
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "probing")
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "backing_up")
        self.mocks["request"].assert_not_called()
        self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "requesting")
        backup = self.backup_file(rid)
        self.assertEqual(backup.read_bytes(), old_bytes)
        self.assertEqual(attempt["backup_sha256"], hashlib.sha256(old_bytes).hexdigest())
        self.assertTrue(str(backup).startswith(str(self.salvage_dir / "source-redownloads")))

        self.step(now)
        self.mocks["request"].assert_called_once_with(VIDEO)
        self.assertEqual(self.attempt(rid)["status"], "downloading")
        with self.assertRaises(media_reservations.MediaReservationConflict):
            with media_reservations.media_mutation_guard(paths=(path,), action="transcode"):
                pass

        self.queue_item = {"youtube_id": VIDEO, "status": "pending"}
        now += timedelta(seconds=20)
        self.step(now)
        self.assertEqual(self.attempt(rid)["queue_seen"], 1)

        new_sha = self.replace_file(path, mp4_bytes(b"n" * 300))
        self.queue_item = None
        now += timedelta(seconds=20)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "downloading")
        now += timedelta(seconds=61)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "verifying")

        self.step(now)
        self.assertFalse(self.fake.started[-1].get("background"))
        self.assertEqual(self.fake.started[-1]["expected_duration_seconds"], 100.0)
        self.fake.finish(diagnosis(new_sha))
        self.step(now)

        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["backup_path"]), ("completed", None))
        self.assertFalse(backup.exists())
        self.assertFalse(backup.parent.exists())
        row = self.row()
        self.assertEqual((row["state"], row["confirmed"], row["sha256"]), ("ok", 0, new_sha))
        with db.get_db() as conn:
            codecs = conn.execute(
                "SELECT video_codec, audio_codec FROM videos WHERE video_id = ?", (VIDEO,)
            ).fetchone()
        self.assertEqual(tuple(codecs), (None, None))
        self.assertEqual(len(self.events("redownload_completed")), 1)
        with media_reservations.media_mutation_guard(paths=(path,), action="transcode"):
            pass
        self.mocks["delete_item"].assert_not_called()

    def test_a_video_that_is_gone_online_is_never_touched(self) -> None:
        path = self.make_bad()
        before = path.read_bytes()
        self.mocks["probe"].return_value = {"state": "private", "reason_code": "private"}
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["backup_path"]), ("unavailable", None))
        self.assertIn("left untouched", attempt["error"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.salvage_dir / "source-redownloads").exists())
        self.mocks["request"].assert_not_called()
        self.assertEqual(len(self.events("redownload_unavailable")), 1)

    def test_the_path_tubearchivist_reports_is_matched_whatever_its_media_root(self) -> None:
        rel = f"{CHANNEL}/{VIDEO}.mp4"
        same = source_health._same_media_path
        self.assertTrue(same(f"/youtube/{CHANNEL}/{VIDEO}.mp4", rel))
        self.assertTrue(same(f"/media/{CHANNEL}/{VIDEO}.mp4", rel))
        self.assertTrue(same(rel, rel))
        # The API URL-quotes the path.
        self.assertTrue(same("/youtube/UC%2Dab/a%20b.mp4", "UC-ab/a b.mp4"))
        self.assertFalse(same(f"/youtube/{OTHER_CHANNEL}/{VIDEO}.mp4", rel))
        self.assertFalse(same(f"/youtube/{CHANNEL}/{SECOND}.mp4", rel))
        self.assertFalse(same(f"/youtube/{VIDEO}.mp4", rel))
        self.assertFalse(same("", rel))

    def test_a_real_tubearchivist_path_does_not_block_and_a_wrong_one_names_both(self) -> None:
        self.make_bad()
        rid = self.start()
        self.step(T0 + timedelta(hours=2))
        self.assertEqual(self.attempt(rid)["status"], "probing")

        with db.get_db() as conn:
            conn.execute("DELETE FROM source_redownloads")
            conn.commit()
        self.ta_video = {**self.ta_video, "media_url": f"/youtube/{CHANNEL}/{SECOND}.mp4"}
        rid = self.start()
        with patch.object(source_health, "log") as logged:
            self.step(T0 + timedelta(hours=2))
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "blocked")
        # The reason is also sent in alerts, so the paths go to the log only.
        self.assertNotIn(CHANNEL, attempt["error"])
        self.assertIn("activity log", attempt["error"])
        lines = " ".join(str(call.args[0]) for call in logged.call_args_list)
        self.assertIn(f"/youtube/{CHANNEL}/{SECOND}.mp4", lines)
        self.assertIn(f"{CHANNEL}/{VIDEO}.mp4", lines)

    def channel_state(self, channel: str = CHANNEL):
        with db.get_db() as conn:
            return conn.execute(
                "SELECT designation, current_state FROM channel_identities WHERE channel_id = ?",
                (channel,),
            ).fetchone()

    def test_a_channel_that_is_gone_stops_the_attempt_before_the_video_is_asked_about(self) -> None:
        path = self.make_bad()
        before = path.read_bytes()
        self.make_bad(SECOND)
        self.mocks["channel_probe"].return_value = {
            "state": "terminated_explicit", "reason_code": "account_terminated",
        }
        now = T0 + timedelta(hours=2)
        rid = self.start()
        self.step(now)
        self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["backup_path"]), ("unavailable", None))
        self.assertIn("channel is no longer on YouTube", attempt["error"])
        self.assertEqual(attempt["availability_state"], "channel_terminated")
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.salvage_dir / "source-redownloads").exists())
        self.mocks["channel_probe"].assert_called_once_with("channel", CHANNEL)
        self.mocks["probe"].assert_not_called()
        self.mocks["request"].assert_not_called()
        # The answer is kept with the other availability evidence ...
        self.assertEqual(self.channel_state()["current_state"], "terminated_explicit")
        self.assertTrue(source_health._video_payload(VIDEO)["channel_gone"])

        # ... so the next damaged video in that channel costs no lookup at all.
        self.ta_video = {**self.ta_video, "media_url": f"/youtube/{CHANNEL}/{SECOND}.mp4"}
        second = self.start(SECOND)
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(second)["status"], "unavailable")
        self.mocks["channel_probe"].assert_called_once()
        self.mocks["probe"].assert_not_called()

    def test_a_deleted_channel_stops_the_attempt_the_same_way(self) -> None:
        self.make_bad()
        self.mocks["channel_probe"].return_value = {
            "state": "deleted_explicit", "reason_code": "channel_does_not_exist",
        }
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "unavailable")
        self.assertEqual(attempt["availability_state"], "channel_deleted")
        self.mocks["probe"].assert_not_called()
        self.mocks["request"].assert_not_called()
        self.assertTrue(source_health._video_payload(VIDEO)["channel_gone"])

    def test_a_channel_labelled_deleted_is_never_looked_up(self) -> None:
        self.make_bad()
        with db.get_db() as conn:
            availability.upsert_channel_identity(conn, CHANNEL)
            conn.execute(
                "UPDATE channel_identities SET designation = 'deleted' WHERE channel_id = ?",
                (CHANNEL,),
            )
            conn.commit()
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "unavailable")
        self.mocks["channel_probe"].assert_not_called()
        self.mocks["probe"].assert_not_called()

    def test_a_channel_marked_terminated_is_never_looked_up(self) -> None:
        self.make_bad()
        with db.get_db() as conn:
            availability.upsert_channel_identity(conn, CHANNEL)
            conn.execute(
                "UPDATE channel_identities SET designation = 'terminated' WHERE channel_id = ?",
                (CHANNEL,),
            )
            conn.commit()
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "unavailable")
        self.mocks["channel_probe"].assert_not_called()
        self.mocks["probe"].assert_not_called()

    def test_a_reachable_channel_is_asked_about_once_a_day_not_once_a_video(self) -> None:
        self.make_bad()
        self.make_bad(SECOND)
        now = T0 + timedelta(hours=2)
        first = self.start()
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(first)["status"], "backing_up")
        self.assertFalse(source_health._video_payload(VIDEO)["channel_gone"])
        with db.get_db() as conn:
            conn.execute("DELETE FROM source_redownloads")
            conn.commit()
        self.ta_video = {**self.ta_video, "media_url": f"/youtube/{CHANNEL}/{SECOND}.mp4"}
        second = self.start(SECOND)
        self.step(now + timedelta(hours=1))
        self.step(now + timedelta(hours=1))
        self.assertEqual(self.attempt(second)["status"], "backing_up")
        self.mocks["channel_probe"].assert_called_once()
        self.assertEqual(self.mocks["probe"].call_count, 2)

        # A day later the stored answer is too old to rely on.
        with db.get_db() as conn:
            conn.execute("DELETE FROM source_redownloads")
            conn.commit()
        third = self.start(SECOND)
        later = now + timedelta(hours=26)
        self.step(later)
        self.step(later)
        self.assertEqual(self.attempt(third)["status"], "backing_up")
        self.assertEqual(self.mocks["channel_probe"].call_count, 2)

    def test_an_unclear_channel_answer_leaves_the_decision_to_the_video_check(self) -> None:
        self.make_bad()
        self.mocks["channel_probe"].return_value = {
            "state": "unavailable_unknown", "reason_code": "generic",
        }
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "backing_up")
        self.mocks["probe"].assert_called_once()

    def test_a_channel_lookup_that_fails_waits_and_then_gives_up(self) -> None:
        self.make_bad()
        self.mocks["channel_probe"].side_effect = RuntimeError("yt-dlp crashed")
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "queued")
        for _ in range(2):
            now += timedelta(minutes=31)
            self.step(now)
            self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "failed")
        self.assertIn("channel is still online", attempt["error"])
        self.mocks["probe"].assert_not_called()
        self.mocks["request"].assert_not_called()
        # A failed lookup is not evidence about the channel.
        self.assertIsNone(self.channel_state())

    def test_a_transient_probe_failure_waits_and_then_gives_up(self) -> None:
        self.make_bad()
        self.mocks["probe"].return_value = {"state": "transient_failure"}
        rid = self.start()
        now = T0 + timedelta(hours=2)
        for _ in range(3):
            self.step(now)
            self.step(now)
            now += timedelta(minutes=31)
        self.assertEqual(self.attempt(rid)["status"], "failed")
        self.mocks["request"].assert_not_called()

    def test_no_room_for_a_copy_blocks_the_request(self) -> None:
        self.make_bad()
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        usage = MagicMock(free=1024)
        with patch.object(source_health.shutil, "disk_usage", return_value=usage):
            self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["backup_path"]), ("blocked", None))
        self.assertIn("free space", attempt["error"])
        self.assertFalse((self.salvage_dir / "source-redownloads" / rid).exists())
        self.mocks["request"].assert_not_called()

    def test_preconditions_are_checked_before_anything_is_copied(self) -> None:
        self.make_bad()
        cases = [
            ("support", (False, "TubeArchivist v0.5.5 is older than 0.5.10", "v0.5.5"), "older"),
            ("video_none", None, "no longer lists"),
            ("channel", {"channel": {"channel_id": OTHER_CHANNEL}}, "different channel"),
            ("path", {"channel": {"channel_id": CHANNEL}, "media_url": "/youtube/elsewhere/x.mp4"}, "different path"),
        ]
        for name, value, expected in cases:
            if name == "support":
                self.mocks["support"].return_value = value
            else:
                self.mocks["support"].return_value = (True, None, "v0.6.0")
                self.ta_video = value
            rid = self.start()
            self.step(T0 + timedelta(hours=2))
            attempt = self.attempt(rid)
            self.assertEqual(attempt["status"], "blocked", name)
            self.assertIn(expected, attempt["error"])
        self.mocks["probe"].assert_not_called()
        self.mocks["request"].assert_not_called()

    def test_a_failed_download_keeps_the_copy_and_the_next_attempt_reuses_it(self) -> None:
        path = self.make_bad()
        before = path.read_bytes()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        self.queue_item = {"youtube_id": VIDEO, "message": "ERROR: Video unavailable"}
        self.step(now + timedelta(seconds=20))
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "failed")
        self.assertIn("Video unavailable", attempt["error"])
        backup = self.backup_file(rid)
        self.assertTrue(backup.exists())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.events("redownload_failed")), 1)

        second = source_health.request_redownload(
            VIDEO, trigger="manual", actor="tester", now=T0 + timedelta(hours=3)
        )["id"]
        later = T0 + timedelta(hours=3)
        for _ in range(3):
            self.step(later)
        self.assertEqual(self.attempt(second)["status"], "requesting")
        self.assertEqual(self.backup_file(second), backup)
        self.assertIsNone(self.attempt(rid)["backup_path"])
        self.step(later)
        self.mocks["delete_item"].assert_called_once_with(VIDEO)
        self.assertEqual(self.mocks["request"].call_count, 2)

    def test_a_file_still_being_written_is_not_checked_yet(self) -> None:
        path = self.make_bad()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        for size in (100, 200, 300):
            now += timedelta(seconds=61)
            path.write_bytes(mp4_bytes(b"p" * size))
            self.step(now)
            self.assertEqual(self.attempt(rid)["status"], "downloading")
        now += timedelta(seconds=61)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "verifying")

    def test_tubearchivist_reporting_done_without_new_bytes_is_not_a_success(self) -> None:
        path = self.make_bad()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        os.utime(path, None)
        old_sha = self.attempt(rid)["backup_sha256"]
        self.step(now + timedelta(seconds=20))
        self.step(now + timedelta(seconds=90))
        self.assertEqual(self.attempt(rid)["status"], "verifying")
        self.step(now + timedelta(seconds=91))
        self.fake.finish(diagnosis(old_sha, clean=False))
        self.step(now + timedelta(seconds=92))
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "downloading")
        self.assertTrue(self.backup_file(rid).exists())

        later = now + timedelta(minutes=20)
        self.step(later)
        self.assertEqual(self.attempt(rid)["status"], "failed")
        self.assertIn("never queued", self.attempt(rid)["error"])

    def test_a_worse_replacement_is_held_for_review_with_the_copy_kept(self) -> None:
        path = self.make_bad()
        with db.get_db() as conn:
            conn.execute("UPDATE source_health SET video_height = 1080 WHERE video_id = ?", (VIDEO,))
            conn.commit()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        new_sha = self.replace_file(path, mp4_bytes(b"q" * 150))
        self.step(now + timedelta(seconds=20))
        self.step(now + timedelta(seconds=90))
        self.step(now + timedelta(seconds=91))
        self.fake.finish(diagnosis(new_sha, height=720))
        self.step(now + timedelta(seconds=92))
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "needs_review")
        self.assertIn("720p instead of 1080p", attempt["error"])
        backup = self.backup_file(rid)
        self.assertTrue(backup.exists())
        self.assertEqual(source_health.overview()["needs_review"], 1)

        with self.assertRaises(source_health.SourceHealthError):
            source_health.cancel_redownload(rid, "tester")
        accepted = source_health.accept_replacement(rid, "tester")
        self.assertEqual((accepted["status"], accepted["has_backup"]), ("completed", False))
        self.assertFalse(backup.exists())

    def test_a_replacement_that_does_not_decode_is_held_for_review(self) -> None:
        path = self.make_bad()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        new_sha = self.replace_file(path, mp4_bytes(b"r" * 150))
        self.step(now + timedelta(seconds=20))
        self.step(now + timedelta(seconds=90))
        self.step(now + timedelta(seconds=91))
        self.fake.finish(diagnosis(new_sha, clean=False))
        self.step(now + timedelta(seconds=92))
        self.assertEqual(self.attempt(rid)["status"], "needs_review")
        self.assertEqual(self.row()["state"], "bad")
        self.assertTrue(self.backup_file(rid).exists())

        deleted = source_health.delete_backup(rid, "tester")
        self.assertFalse(deleted["has_backup"])

    def test_nothing_is_queued_while_the_feature_is_turned_off(self) -> None:
        self.make_bad()
        with patch.object(source_health, "SOURCE_HEALTH_ENABLED", False):
            with self.assertRaises(source_health.SourceHealthError) as off:
                self.start()
            self.assertEqual(off.exception.status, 409)
            self.assertFalse(source_health.start_worker())
        with db.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_redownloads").fetchone()[0], 0)

    def test_only_flagged_files_and_one_attempt_at_a_time(self) -> None:
        self.media(SECOND)
        self.make_bad()
        with self.assertRaises(source_health.SourceHealthError) as healthy:
            self.start(SECOND)
        self.assertEqual(healthy.exception.status, 409)
        with self.assertRaises(source_health.SourceHealthError) as missing:
            self.start("AAAAAAAAAAA")
        self.assertEqual(missing.exception.status, 404)
        rid = self.start()
        with self.assertRaises(source_health.SourceHealthError) as duplicate:
            self.start()
        self.assertEqual(duplicate.exception.status, 409)
        cancelled = source_health.cancel_redownload(rid, "tester")
        self.assertEqual(cancelled["status"], "cancelled")
        self.start()

    def test_a_download_that_never_finishes_times_out_with_the_copy_kept(self) -> None:
        self.make_bad()
        rid = self.start()
        now = self.advance_to_downloading(rid, T0 + timedelta(hours=2))
        self.queue_item = {"youtube_id": VIDEO, "status": "pending"}
        self.step(now + timedelta(hours=1))
        self.assertEqual(self.attempt(rid)["status"], "downloading")
        self.step(now + timedelta(hours=13))
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "failed")
        self.assertIn("in time", attempt["error"])
        self.assertTrue(self.backup_file(rid).exists())

    def test_a_restart_resumes_from_what_tubearchivist_and_the_file_show(self) -> None:
        self.make_bad()
        rid = self.start()
        now = T0 + timedelta(hours=2)
        self.step(now)
        self.step(now)
        # Killed mid-copy: a partial file and a journalled path, no checksum.
        directory = self.salvage_dir / "source-redownloads" / rid
        directory.mkdir(parents=True)
        (directory / ".backup-abc.partial.mp4").write_bytes(b"half")
        with db.get_db() as conn:
            conn.execute(
                "UPDATE source_redownloads SET backup_path = ? WHERE redownload_id = ?",
                (str(directory / "original.mp4"), rid),
            )
            conn.commit()
        source_health.reset_runtime_for_tests()
        source_health.recover_interrupted()
        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["backup_path"]), ("queued", None))
        self.assertFalse(directory.exists())

        for _ in range(3):
            self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "requesting")
        # Killed after TubeArchivist accepted the request but before it was
        # recorded: the queue entry is there, so it is not asked twice.
        source_health.reset_runtime_for_tests()
        source_health.recover_interrupted()
        self.queue_item = {"youtube_id": VIDEO, "status": "pending"}
        self.step(now)
        attempt = self.attempt(rid)
        self.assertEqual((attempt["status"], attempt["queue_seen"]), ("downloading", 1))
        self.mocks["request"].assert_not_called()

    def test_a_tubearchivist_outage_while_asking_is_retried_then_reported(self) -> None:
        self.make_bad()
        rid = self.start()
        now = T0 + timedelta(hours=2)
        for _ in range(3):
            self.step(now)
        self.mocks["request"].side_effect = ta_api.TaApiError("TubeArchivist answered with HTTP 502")
        for _ in range(3):
            self.step(now)
            now += timedelta(minutes=2)
        attempt = self.attempt(rid)
        self.assertEqual(attempt["status"], "failed")
        self.assertIn("HTTP 502", attempt["error"])
        self.assertTrue(self.backup_file(rid).exists())


class AutoModeTests(SourceHealthTestCase):
    def queued(self) -> list:
        with db.get_db() as conn:
            return conn.execute("SELECT * FROM source_redownloads ORDER BY created_at").fetchall()

    def test_off_by_default_and_only_confirmed_damage_is_queued(self) -> None:
        self.make_bad()
        now = T0 + timedelta(hours=2)
        self.assertEqual(source_health._auto_enqueue(now), 0)
        source_health.set_auto_redownload(True, "tester")
        with db.get_db() as conn:
            conn.execute("UPDATE source_health SET confirmed = 0")
            conn.commit()
        self.assertEqual(source_health._auto_enqueue(now), 0)
        with db.get_db() as conn:
            conn.execute("UPDATE source_health SET confirmed = 1")
            conn.commit()
        self.assertEqual(source_health._auto_enqueue(now), 1)
        self.assertEqual(self.queued()[0]["trigger"], "auto")
        self.assertEqual(source_health._auto_enqueue(now), 0)

    def test_dismissed_videos_and_recent_attempts_are_left_alone(self) -> None:
        self.make_bad()
        source_health.set_auto_redownload(True, "tester")
        source_health.dismiss(VIDEO, True)
        now = T0 + timedelta(hours=2)
        self.assertEqual(source_health._auto_enqueue(now), 0)
        source_health.dismiss(VIDEO, False)
        self.assertEqual(source_health._auto_enqueue(now), 1)
        rid = self.queued()[0]["redownload_id"]
        self.mocks["probe"].return_value = {"state": "private"}
        self.step(now)
        self.step(now)
        self.assertEqual(self.attempt(rid)["status"], "unavailable")
        self.assertEqual(source_health._auto_enqueue(now + timedelta(days=3)), 0)
        self.assertEqual(source_health._auto_enqueue(now + timedelta(days=8)), 1)

    def test_the_daily_limit_caps_automatic_requests_only(self) -> None:
        ids = [f"vid{index:08d}" for index in range(3)]
        for video_id in ids:
            self.media(video_id)
            self.probe_errors[video_id] = MOOV_ERROR
        source_health.run_quick_sweep(T0)
        source_health._recheck_due_suspects(T0 + timedelta(minutes=61))
        source_health.set_auto_redownload(True, "tester")
        now = T0 + timedelta(hours=2)
        with patch.object(source_health, "SOURCE_HEALTH_AUTO_DAILY_LIMIT", 2):
            self.assertEqual(source_health._auto_enqueue(now), 2)
            self.assertEqual(source_health._auto_enqueue(now), 0)
            remaining = next(
                video_id for video_id in ids
                if video_id not in {row["video_id"] for row in self.queued()}
            )
            manual = source_health.request_redownload(
                remaining, trigger="manual", actor="tester", now=now
            )
        self.assertEqual(manual["status"], "queued")

    def test_turning_it_on_needs_a_tubearchivist_that_supports_it(self) -> None:
        self.mocks["support"].return_value = (False, "too old", "v0.5.5")
        with self.assertRaises(source_health.SourceHealthError):
            source_health.set_auto_redownload(True, "tester")
        self.assertFalse(source_health.get_settings()["auto_redownload"])
        source_health.set_auto_redownload(False, "tester")


class AlertTests(SourceHealthTestCase):
    def emit(self, count: int, kind: str = "bad") -> None:
        with db.get_db() as conn:
            for index in range(count):
                source_health._emit(
                    conn, f"vid{index:08d}", kind,
                    {"reason": "moov atom not found", "title": f"Video {index}"}, now=T0,
                )
            conn.commit()

    def pending(self) -> int:
        return sum(1 for row in self.events() if row["notified_at"] is None)

    def test_without_a_webhook_nothing_is_sent_or_replayed_later(self) -> None:
        self.emit(3)
        with patch.object(source_health.requests, "post") as post:
            self.assertEqual(source_health._flush_notifications(T0), 0)
            post.assert_not_called()
            self.assertEqual(self.pending(), 0)
            with patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", "https://hook.example/secret"):
                self.assertEqual(source_health._flush_notifications(T0), 0)
            post.assert_not_called()

    def test_events_are_batched_into_one_message_without_paths(self) -> None:
        self.make_bad()
        self.emit(12)
        response = MagicMock(status_code=204)
        with patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", "https://hook.example/secret"), \
                patch.object(source_health.requests, "post", return_value=response) as post:
            sent = source_health._flush_notifications(T0 + timedelta(hours=2))
            self.assertEqual(source_health._flush_notifications(T0 + timedelta(hours=3)), 0)
        self.assertEqual(sent, 13)
        post.assert_called_once()
        kwargs = post.call_args.kwargs
        body = kwargs["json"]
        self.assertIn("13 source videos will not play", body["title"])
        self.assertIn("+3 more", body["message"])
        self.assertEqual(body["event"], "batch")
        self.assertFalse(kwargs["allow_redirects"])
        serialized = json.dumps(body)
        self.assertNotIn(str(self.source), serialized)
        self.assertNotIn(CHANNEL, serialized)
        self.assertEqual(self.pending(), 0)

    def test_a_failing_webhook_backs_off_and_gives_up_after_three_tries(self) -> None:
        self.emit(1)
        now = T0
        with patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", "https://hook.example/secret"), \
                patch.object(source_health.requests, "post",
                             side_effect=requests.ConnectionError("https://hook.example/secret")) as post, \
                patch.object(source_health, "log") as log:
            source_health._flush_notifications(now)
            source_health._flush_notifications(now + timedelta(minutes=1))
            self.assertEqual(post.call_count, 1)
            for _ in range(4):
                now += timedelta(minutes=6)
                source_health._flush_notifications(now)
            self.assertEqual(post.call_count, 3)
        for call in log.call_args_list:
            self.assertNotIn("hook.example", call.args[0])
        self.assertEqual(self.events()[0]["notify_attempts"], 3)

    def test_ntfy_format_sends_plain_text_with_a_title(self) -> None:
        self.emit(1, "redownload_completed")
        response = MagicMock(status_code=200)
        with patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_URL", "https://ntfy.example/topic"), \
                patch.object(source_health, "SOURCE_HEALTH_WEBHOOK_FORMAT", "ntfy"), \
                patch.object(source_health.requests, "post", return_value=response) as post:
            self.assertEqual(source_health._flush_notifications(T0), 1)
            delivered, problem = source_health.send_test_notification()
        kwargs = post.call_args_list[0].kwargs
        self.assertIn(b"Re-downloaded and verified: Video 0", kwargs["data"])
        self.assertEqual(kwargs["headers"]["Title"], "TubeSorter: source video alert")
        self.assertEqual((delivered, problem), (True, None))

    def test_the_overview_counts_what_needs_attention(self) -> None:
        self.make_bad()
        self.media(SECOND)
        source_health.run_quick_sweep(T0 + timedelta(hours=2))
        overview = source_health.overview()
        self.assertEqual((overview["attention"], overview["bad"], overview["tracked"]), (1, 1, 2))
        listing = source_health.list_videos("attention")
        self.assertEqual([item["video_id"] for item in listing["videos"]], [VIDEO])
        self.assertTrue(listing["videos"][0]["can_redownload"])
        self.assertEqual(source_health.list_videos("all")["total"], 2)
        source_health.dismiss(VIDEO, True)
        self.assertEqual(source_health.overview()["attention"], 0)
        self.assertEqual(source_health.list_videos("dismissed")["total"], 1)


if __name__ == "__main__":
    unittest.main()
