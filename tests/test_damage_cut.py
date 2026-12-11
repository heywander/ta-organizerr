from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from ta_organizerr import damage_cut


class DamageLineTests(unittest.TestCase):
    def test_errors_and_hidden_damage_are_reported_and_chatter_is_not(self) -> None:
        log = b"\n".join([
            b"[info] Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'damaged.mp4':",
            b"[h264 @ 0x55d0] [error] Invalid NAL unit size (1972144766 > 1554).",
            b"[aac @ 0x55d1] [error] channel element 3.12 is not allocated",
            b"[h264 @ 0x55d0] [info] concealing 442 DC, 442 AC, 442 MV errors in I frame",
            b"[vist#0:0/h264 @ 0x1] [warning] corrupt decoded frame",
            b"[warning] Past duration 0.999 too large",
            b"    Last message repeated 3 times",
            b"[fatal] Conversion failed!",
        ])
        self.assertEqual(damage_cut.damage_lines(log), [
            "[h264 @ 0x55d0] Invalid NAL unit size (1972144766 > 1554).",
            "[aac @ 0x55d1] channel element 3.12 is not allocated",
            "[h264 @ 0x55d0] concealing 442 DC, 442 AC, 442 MV errors in I frame",
            "[vist#0:0/h264 @ 0x1] corrupt decoded frame",
            "Conversion failed!",
        ])

    def test_a_quiet_log_reports_nothing(self) -> None:
        self.assertEqual(damage_cut.damage_lines(b"[info] Stream mapping:\n\n"), [])


class StampTests(unittest.TestCase):
    def test_starts_round_up_and_ends_round_down(self) -> None:
        third = Fraction(1, 3)
        self.assertEqual(damage_cut._stamp(third, up=True), "0.333334")
        self.assertEqual(damage_cut._stamp(third, up=False), "0.333333")
        self.assertEqual(damage_cut._stamp(Fraction(2), up=True), "2.000000")
        self.assertEqual(damage_cut._stamp(Fraction(2), up=False), "2.000000")
        self.assertEqual(damage_cut._stamp(Fraction(-1, 15), up=False), "-0.066667")


class FakeMedia:
    """Stands in for FFmpeg: a video with a keyframe every two seconds."""

    def __init__(self, job: Path, *, groups: int = 60, damaged=(), delay=Fraction(1, 15),
                 whole_only=()):
        self.job = job
        self.groups = groups
        self.damaged = set(damaged)
        # Stretches that fail only when decoded as a whole.
        self.whole_only = set(whole_only)
        self.delay = delay
        self.tests: list[tuple[int, int]] = []
        self.final_list = ""
        self.mux_command: list[str] = []
        self.fail_join = False

    def _span(self, lines: list[str]) -> tuple[int, int]:
        first, last = 0, self.groups
        for line in lines:
            name, _, value = line.partition(" ")
            if name == "inpoint":
                first = round(Fraction(value) / 2)
            elif name == "outpoint":
                last = round((Fraction(value) + self.delay) / 2)
        return first, last

    def run(self, command, *, cwd, stdout=None, **_kwargs):
        if command[0] == "ffprobe":
            rows = ["stream,1/15360"]
            for group in range(self.groups):
                pts = group * 2 * 15360
                rows.append(f"packet,{pts},{pts - 1024},K__")
                rows.append(f"packet,{pts + 512},{pts - 512},___")
            rows.append(f"format,0.000000,{self.groups * 2}.000000")
            stdout.write(("\n".join(rows) + "\n").encode())
            return 0, b"", False
        listing = (Path(cwd) / command[command.index("-i") + 1]).read_text()
        if "-c" in command:
            self.final_list = listing
            self.mux_command = list(command)
            if self.fail_join:
                return 1, b"[mp4 @ 0x1] Could not find tag for codec\n", False
            Path(command[-1]).write_bytes(b"joined")
            return 0, b"", False
        first, last = self._span(listing.splitlines())
        self.tests.append((first, last))
        bad = any(first <= group < last for group in self.damaged)
        bad = bad or (first, last) in self.whole_only
        log = b"[h264 @ 0x1] [error] Invalid NAL unit size\n" if bad else b"[info] ok\n"
        return 0, log, False


class CutDamageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.job = Path(self.temp.name)
        self.output = self.job / ".candidate.partial.mp4"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _cut(self, media: FakeMedia, **extra):
        with patch.object(damage_cut, "_run", side_effect=media.run):
            return damage_cut.cut_damage(
                source_name="damaged.mp4", job_dir=self.job, output=self.output,
                suffix=".mp4", pass_fds=(), deadline=time.monotonic() + 60, **extra,
            )

    def test_damaged_groups_are_removed_and_the_rest_is_joined(self) -> None:
        media = FakeMedia(self.job, damaged={17, 44, 45})
        phases: list[str] = []
        summary = self._cut(media, progress=lambda phase, _fraction: phases.append(phase))
        self.assertEqual(summary["source_seconds"], 120.0)
        self.assertEqual(summary["kept_seconds"], 114.0)
        self.assertEqual(summary["removed_seconds"], 6.0)
        self.assertEqual(summary["removed"], [
            {"start": 34.0, "end": 36.0}, {"start": 88.0, "end": 92.0},
        ])
        self.assertEqual((summary["removed_count"], summary["kept_count"]), (2, 3))
        self.assertFalse(summary["unlocated"])
        self.assertEqual(self.output.read_bytes(), b"joined")
        # The first stretch starts at the top of the file; later ones start on
        # a keyframe and every stretch stops short of the next keyframe.
        self.assertEqual(media.final_list.splitlines(), [
            "ffconcat version 1.0",
            "file 'damaged.mp4'", "outpoint 33.933333", "duration 34.000000",
            "file 'damaged.mp4'", "inpoint 36.000000", "outpoint 87.933333",
            "duration 52.000000",
            "file 'damaged.mp4'", "inpoint 92.000000", "duration 28.000000",
        ])
        self.assertIn("copy", media.mux_command)
        self.assertEqual(media.mux_command[-3:], ["-f", "mp4", str(self.output)])
        self.assertEqual(phases[0], "reading the index")
        self.assertIn("finding damage", phases)
        self.assertEqual(phases[-1], "joining clean stretches")
        # Far fewer decodes than one per group.
        self.assertLess(summary["tests"], 30)
        self.assertEqual(sorted(os.listdir(self.job)), [".candidate.partial.mp4"])

    def test_every_removed_group_was_decoded_on_its_own(self) -> None:
        media = FakeMedia(self.job, damaged={3, 4, 59})
        summary = self._cut(media)
        for group in (3, 4, 59):
            self.assertIn((group, group + 1), media.tests)
        self.assertEqual(summary["removed"], [
            {"start": 6.0, "end": 10.0}, {"start": 118.0, "end": 120.0},
        ])

    def test_damage_at_the_very_start_is_cut(self) -> None:
        media = FakeMedia(self.job, damaged={0})
        summary = self._cut(media)
        self.assertEqual(summary["removed"], [{"start": 0.0, "end": 2.0}])
        self.assertEqual(media.final_list.splitlines()[1:], [
            "file 'damaged.mp4'", "inpoint 2.000000", "duration 118.000000",
        ])

    def test_a_healthy_file_is_refused(self) -> None:
        media = FakeMedia(self.job)
        with self.assertRaisesRegex(damage_cut.CutError, "nothing to cut out"):
            self._cut(media)
        self.assertFalse(self.output.exists())
        self.assertEqual(os.listdir(self.job), [])

    def test_a_file_with_nothing_left_is_refused(self) -> None:
        media = FakeMedia(self.job, groups=8, damaged=set(range(8)))
        with self.assertRaisesRegex(damage_cut.CutError, "nothing would be left"):
            self._cut(media)

    def test_damage_that_cannot_be_pinned_down_is_kept_and_reported(self) -> None:
        media = FakeMedia(self.job, damaged={40}, whole_only={(0, 15)})
        summary = self._cut(media)
        self.assertTrue(summary["unlocated"])
        self.assertEqual(summary["removed"], [{"start": 80.0, "end": 82.0}])

    def test_a_failed_join_reports_ffmpegs_reason_and_cleans_up(self) -> None:
        media = FakeMedia(self.job, damaged={5})
        media.fail_join = True
        with self.assertRaisesRegex(damage_cut.CutError, "Could not find tag for codec"):
            self._cut(media)
        self.assertEqual(os.listdir(self.job), [])

    def test_unsupported_containers_are_refused(self) -> None:
        with self.assertRaisesRegex(damage_cut.CutError, "MP4, MOV, M4V, and 3GP"):
            damage_cut.cut_damage(
                source_name="damaged.mkv", job_dir=self.job, output=self.output,
                suffix=".mkv", pass_fds=(), deadline=time.monotonic() + 60,
            )

    def test_an_unreadable_index_is_refused(self) -> None:
        def run(command, **_kwargs):
            return 1, b"moov atom not found\n", False
        with patch.object(damage_cut, "_run", side_effect=run):
            with self.assertRaisesRegex(damage_cut.CutError, "cannot read this file's index"):
                damage_cut.read_index(
                    "damaged.mp4", cwd=self.job, pass_fds=(), env=None,
                    deadline=time.monotonic() + 60,
                )

    def test_a_file_without_keyframes_is_refused(self) -> None:
        def run(command, *, stdout=None, **_kwargs):
            stdout.write(b"format,0.000000,20.000000\n")
            return 0, b"", False
        with patch.object(damage_cut, "_run", side_effect=run):
            with self.assertRaisesRegex(damage_cut.CutError, "no video keyframes"):
                damage_cut.read_index(
                    "damaged.mp4", cwd=self.job, pass_fds=(), env=None,
                    deadline=time.monotonic() + 60,
                )


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_cancel_stops_the_command(self) -> None:
        cancel = threading.Event()
        cancel.set()
        started = time.monotonic()
        with self.assertRaises(damage_cut.CutCancelled):
            damage_cut._run(["sleep", "30"], cwd=self.cwd, pass_fds=(), env=None,
                            deadline=time.monotonic() + 60, cancel=cancel)
        self.assertLess(time.monotonic() - started, 10)

    def test_the_deadline_stops_the_command(self) -> None:
        with self.assertRaisesRegex(damage_cut.CutError, "time limit"):
            damage_cut._run(["sleep", "30"], cwd=self.cwd, pass_fds=(), env=None,
                            deadline=time.monotonic() - 1)

    def test_a_missing_program_is_a_cut_error(self) -> None:
        with self.assertRaisesRegex(damage_cut.CutError, "could not start"):
            damage_cut._run(["/nonexistent/ffmpeg"], cwd=self.cwd, pass_fds=(), env=None,
                            deadline=time.monotonic() + 5)


def _mdat(data: bytes) -> tuple[int, int] | None:
    position = 0
    while position + 8 <= len(data):
        size = int.from_bytes(data[position:position + 4], "big")
        kind = data[position + 4:position + 8]
        if size == 1:
            size = int.from_bytes(data[position + 8:position + 16], "big")
        if size < 8:
            return None
        if kind == b"mdat":
            return position + 8, position + size
        position += size
    return None


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "needs FFmpeg")
class RealFfmpegTests(unittest.TestCase):
    """Cut a deliberately damaged clip with the real tools."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.clean = cls.root / "clean.mp4"
        made = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001:duration=24",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=24",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "37", "-bf", "2",
             "-pix_fmt", "yuv420p", "-b:v", "300k", "-c:a", "aac", "-b:a", "64k",
             str(cls.clean)],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
        )
        cls.available = made.returncode == 0 and cls.clean.exists()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def _cut(self, source: Path, name: str):
        job = self.root / name
        job.mkdir()
        fd = os.open(source, os.O_RDONLY)
        try:
            os.symlink(f"/proc/self/fd/{fd}", job / "damaged.mp4")
            output = job / "candidate.mp4"
            summary = damage_cut.cut_damage(
                source_name="damaged.mp4", job_dir=job, output=output, suffix=".mp4",
                pass_fds=(fd,), deadline=time.monotonic() + 300,
            )
        finally:
            os.close(fd)
        return summary, output

    @staticmethod
    def _frames(path: Path) -> list[str]:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:V:0",
             "-f", "framemd5", "-"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        return [line.rsplit(",", 1)[-1].strip() for line in result.stdout.splitlines()
                if line.strip() and not line.startswith("#")]

    def test_a_healthy_clip_has_nothing_to_cut(self) -> None:
        if not self.available:
            self.skipTest("this FFmpeg cannot make the test clip")
        with self.assertRaisesRegex(damage_cut.CutError, "nothing to cut out"):
            self._cut(self.clean, "healthy")

    def test_a_rotted_clip_is_cut_to_a_clean_copy_of_what_survived(self) -> None:
        if not self.available:
            self.skipTest("this FFmpeg cannot make the test clip")
        data = bytearray(self.clean.read_bytes())
        span = _mdat(bytes(data))
        self.assertIsNotNone(span)
        randomness = random.Random(3)
        for share in (0.3, 0.7):
            offset = int(span[0] + (span[1] - span[0]) * share)
            for index in range(offset, offset + 2048):
                data[index] = randomness.randrange(256)
        rotted = self.root / "rotted.mp4"
        rotted.write_bytes(bytes(data))

        summary, output = self._cut(rotted, "rotted")

        self.assertGreaterEqual(summary["removed_count"], 1)
        self.assertGreater(summary["kept_seconds"], 12)
        self.assertLess(summary["kept_seconds"], summary["source_seconds"])
        checked = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", *damage_cut.STRICT_LOG_FLAGS,
             "-i", str(output), "-f", "null", "-"],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
        )
        self.assertEqual(checked.returncode, 0)
        self.assertEqual(damage_cut.damage_lines(checked.stderr), [])
        # Every picture in the copy is, bit for bit, a picture of the
        # undamaged original, in the original order.
        original = self._frames(self.clean)
        kept = self._frames(output)
        self.assertGreater(len(kept), 300)
        self.assertLess(len(kept), len(original))
        cursor = 0
        for frame in kept:
            cursor = original.index(frame, cursor) + 1


if __name__ == "__main__":
    unittest.main()
