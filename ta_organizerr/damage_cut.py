"""Cut the damaged stretches out of a video and join what is left.

Bit rot usually destroys a handful of packets while the file's index stays
readable. Nothing can bring those packets back, but the rest of the video is
intact, so this module finds the stretches FFmpeg cannot decode and writes a
copy without them.

A video can only be cut at a keyframe, so the unit of work is the group of
pictures between two keyframes. Each group is decoded on its own; a group that
produces a decoding error, or that FFmpeg had to paper over, is dropped
together with the sound that plays over it. The surviving groups are copied
without re-encoding.

Every command reads the source through a private link in the job directory
and never writes anywhere but the requested output.
"""
from __future__ import annotations

import math
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO, Callable

# Muxer for each container this module can write.
MUXERS = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".3gp": "3gp"}

_TEST_LIST = ".cut-test.ffconcat"
_FINAL_LIST = ".cut-final.ffconcat"
# Names a cut may leave behind in its job directory if the process dies.
WORK_FILES = (_TEST_LIST, _FINAL_LIST)

_STDERR_LIMIT = 1024 * 1024
_INDEX_LIMIT = 512 * 1024 * 1024
_COARSE_SECONDS = 30.0
_COARSE_CHUNKS = 240
_REPORTED_RANGES = 200
_MICRO = 1_000_000

_LEVEL_TAG = re.compile(r"\s*\[(?:panic|fatal|error|warning|info|verbose|debug|trace)\]")
_ERROR_TAG = re.compile(r"\[(?:panic|fatal|error)\]")
# FFmpeg hides some damage instead of reporting it as an error: it fills the
# broken area of the picture from its surroundings and carries on. Older
# releases only mention that at the "info" level.
_CONCEALED = re.compile(r"concealing \d+ DC|corrupt decoded frame", re.IGNORECASE)

# Decode flags that make FFmpeg label every line with its severity, so real
# damage can be told apart from routine chatter.
STRICT_LOG_FLAGS = ("-loglevel", "level+info", "-nostats")


class CutError(RuntimeError):
    """The file could not be cut; the message is safe to show."""


class CutCancelled(CutError):
    pass


@dataclass(frozen=True)
class Keyframe:
    pts: Fraction
    dts: Fraction


@dataclass(frozen=True)
class Index:
    keyframes: tuple[Keyframe, ...]
    start: Fraction
    end: Fraction

    def begins(self, position: int) -> Fraction:
        return self.start if position == 0 else self.keyframes[position].pts

    def ends(self, position: int) -> Fraction:
        """Presentation time at which the group before ``position`` stops."""
        if position >= len(self.keyframes):
            return self.end
        return self.keyframes[position].pts


def damage_lines(stderr: bytes) -> list[str]:
    """Return the lines of a labelled FFmpeg log that report damage."""
    found: list[str] = []
    for raw in stderr.decode("utf-8", errors="replace").splitlines():
        text = raw.strip()
        if not text:
            continue
        if _ERROR_TAG.search(text) or _CONCEALED.search(text):
            found.append(_LEVEL_TAG.sub("", text).strip())
    return found


def _stop(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait(timeout=3)


def _run(command: list[str], *, cwd: Path, pass_fds: tuple[int, ...],
         env: dict[str, str] | None, deadline: float,
         cancel: threading.Event | None = None,
         stdout: BinaryIO | None = None,
         watch: Callable[[], None] | None = None) -> tuple[int, bytes, bool]:
    """Run one media command.

    Returns the exit status, up to one megabyte of its log, and whether the
    log outgrew that limit.
    """
    with tempfile.TemporaryFile() as stderr:
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL,
                stdout=stdout if stdout is not None else subprocess.DEVNULL,
                stderr=stderr, pass_fds=pass_fds, start_new_session=True,
                cwd=str(cwd), env=env,
            )
        except OSError as exc:
            raise CutError(f"{command[0]} could not start: {exc}") from None
        overflowed = False
        try:
            while process.poll() is None:
                if cancel is not None and cancel.is_set():
                    raise CutCancelled("Repair cancelled")
                if time.monotonic() >= deadline:
                    raise CutError("Cutting out the damage exceeded its time limit")
                if watch is not None:
                    watch()
                if os.fstat(stderr.fileno()).st_size > _STDERR_LIMIT:
                    overflowed = True
                    stderr.seek(0)
                    stderr.truncate(0)
                time.sleep(0.02)
            returncode = process.wait(timeout=3)
        except BaseException:
            _stop(process)
            raise
        stderr.seek(0)
        return returncode, stderr.read(_STDERR_LIMIT), overflowed


def _fraction(value: str) -> Fraction | None:
    text = value.strip()
    if not text or text == "N/A":
        return None
    try:
        parsed = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    return parsed


def _stamp(value: Fraction, *, up: bool) -> str:
    """Write a time in whole microseconds, rounded the safe way.

    A start is rounded up so the seek cannot land on the keyframe before it,
    and an end is rounded down so the next keyframe is never let through.
    """
    scaled = value * _MICRO
    whole = math.ceil(scaled) if up else math.floor(scaled)
    sign = "-" if whole < 0 else ""
    whole = abs(whole)
    return f"{sign}{whole // _MICRO}.{whole % _MICRO:06d}"


def read_index(source_name: str, *, cwd: Path, pass_fds: tuple[int, ...],
               env: dict[str, str] | None, deadline: float,
               cancel: threading.Event | None = None) -> Index:
    """List where the video's keyframes are."""
    with tempfile.TemporaryFile() as listing:
        def watch() -> None:
            if os.fstat(listing.fileno()).st_size > _INDEX_LIMIT:
                raise CutError("This file's packet index is too large to cut")

        returncode, _log, _overflowed = _run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0",
             "-show_entries",
             "stream=time_base:packet=pts,dts,flags:format=start_time,duration",
             "-of", "csv=p=1", "-i", source_name],
            cwd=cwd, pass_fds=pass_fds, env=env, deadline=deadline,
            cancel=cancel, stdout=listing, watch=watch,
        )
        if returncode != 0:
            raise CutError(
                "FFmpeg cannot read this file's index, so there is nothing to cut along"
            )
        listing.seek(0)
        time_base: Fraction | None = None
        start: Fraction | None = None
        duration: Fraction | None = None
        ticks: list[tuple[Fraction, Fraction]] = []
        for raw in listing:
            parts = raw.decode("ascii", errors="replace").strip().split(",")
            kind = parts[0]
            if kind == "packet" and len(parts) >= 4:
                if "K" not in parts[3]:
                    continue
                pts, dts = _fraction(parts[1]), _fraction(parts[2])
                if pts is not None and dts is not None:
                    ticks.append((pts, dts))
            elif kind == "stream" and len(parts) >= 2:
                time_base = _fraction(parts[1])
            elif kind == "format" and len(parts) >= 3:
                start, duration = _fraction(parts[1]), _fraction(parts[2])
    if time_base is None or time_base <= 0 or not ticks:
        raise CutError("This file has no video keyframes to cut along")
    if duration is None or duration <= 0:
        raise CutError("FFmpeg could not tell how long this file is")
    start = start if start is not None else Fraction(0)
    keyframes: list[Keyframe] = []
    for pts, dts in sorted(ticks, key=lambda pair: pair[1]):
        frame = Keyframe(pts * time_base, dts * time_base)
        if keyframes and (frame.pts <= keyframes[-1].pts or frame.dts <= keyframes[-1].dts):
            continue
        keyframes.append(frame)
    end = start + duration
    keyframes = [frame for frame in keyframes if frame.pts < end]
    if not keyframes:
        raise CutError("This file has no video keyframes to cut along")
    start = min(start, keyframes[0].pts)
    return Index(tuple(keyframes), start, end)


def _entry(index: Index, source_name: str, first: int, last: int) -> list[str]:
    """Describe groups ``first`` up to, not including, ``last`` for FFmpeg."""
    lines = [f"file '{source_name}'"]
    if first > 0:
        lines.append(f"inpoint {_stamp(index.keyframes[first].pts, up=True)}")
    if last < len(index.keyframes):
        # The cut is made on decoding time: everything from the next keyframe
        # onward is left out, and every picture before it is kept.
        lines.append(f"outpoint {_stamp(index.keyframes[last].dts, up=False)}")
    length = index.ends(last) - index.begins(first)
    lines.append(f"duration {_stamp(length, up=False)}")
    return lines


def _write_list(path: Path, entries: list[list[str]]) -> None:
    body = "ffconcat version 1.0\n" + "".join(
        line + "\n" for entry in entries for line in entry
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)


def _coarse_chunks(index: Index) -> list[tuple[int, int]]:
    """Group consecutive keyframe intervals into stretches worth one test."""
    total = float(index.end - index.start)
    target = max(_COARSE_SECONDS, total / _COARSE_CHUNKS)
    chunks: list[tuple[int, int]] = []
    count = len(index.keyframes)
    first = 0
    while first < count:
        last = first + 1
        while last < count and float(index.ends(last) - index.begins(first)) < target:
            last += 1
        chunks.append((first, last))
        first = last
    return chunks


def cut_damage(*, source_name: str, job_dir: Path, output: Path, suffix: str,
               pass_fds: tuple[int, ...], deadline: float,
               env: dict[str, str] | None = None,
               cancel: threading.Event | None = None,
               progress: Callable[[str, float], None] | None = None,
               watch: Callable[[], None] | None = None) -> dict[str, Any]:
    """Write ``output`` as ``source_name`` minus its undecodable stretches.

    ``source_name`` is the name of the source inside ``job_dir``. Returns a
    summary of what was kept and what was removed, in seconds of the original
    timeline. Raises :class:`CutError` when nothing is damaged, when nothing
    survives, or when FFmpeg cannot join the result.
    """
    muxer = MUXERS.get(suffix)
    if muxer is None:
        raise CutError("Cutting supports MP4, MOV, M4V, and 3GP files only")

    def report(phase: str, fraction: float) -> None:
        if progress is not None:
            progress(phase, max(0.0, min(1.0, fraction)))

    common = {"cwd": job_dir, "pass_fds": pass_fds, "env": env,
              "deadline": deadline, "cancel": cancel}
    report("reading the index", 0.0)
    index = read_index(source_name, **common)
    count = len(index.keyframes)
    test_list = job_dir / _TEST_LIST
    final_list = job_dir / _FINAL_LIST
    tests = 0
    resolved = 0
    damaged: set[int] = set()
    unlocated = False

    def clean(first: int, last: int) -> bool:
        nonlocal tests
        tests += 1
        _write_list(test_list, [_entry(index, source_name, first, last)])
        returncode, log, overflowed = _run(
            ["ffmpeg", "-hide_banner", "-nostdin", *STRICT_LOG_FLAGS,
             "-f", "concat", "-safe", "0", "-i", _TEST_LIST,
             "-map", "0:V?", "-map", "0:a?", "-f", "null", "-"],
            **common,
        )
        return returncode == 0 and not overflowed and not damage_lines(log)

    def settle(groups: int) -> None:
        nonlocal resolved
        resolved += groups
        report("finding damage", resolved / count)

    def narrow(first: int, last: int, *, known_damaged: bool) -> bool:
        """Mark the damaged groups in a stretch. Returns whether any was found."""
        if last - first == 1:
            # A single group is always decoded on its own before it is
            # dropped, so a clean group is never removed on inference alone.
            bad = not clean(first, last)
            if bad:
                damaged.add(first)
            settle(1)
            return bad
        if not known_damaged and clean(first, last):
            settle(last - first)
            return False
        middle = (first + last) // 2
        left = narrow(first, middle, known_damaged=False)
        right = narrow(middle, last, known_damaged=not left)
        return left or right

    try:
        for first, last in _coarse_chunks(index):
            if clean(first, last):
                settle(last - first)
            elif not narrow(first, last, known_damaged=True):
                # The stretch fails as a whole but each part decodes alone.
                # It is kept, and the final check on the result decides.
                unlocated = True

        if not damaged:
            raise CutError(
                "No damaged stretch could be isolated: every part of this file "
                "decodes on its own, so there is nothing to cut out"
            )
        kept: list[tuple[int, int]] = []
        position = 0
        while position < count:
            if position in damaged:
                position += 1
                continue
            last = position
            while last < count and last not in damaged:
                last += 1
            kept.append((position, last))
            position = last
        if not kept:
            raise CutError(
                "No part of this file decodes cleanly, so nothing would be left"
            )

        report("joining clean stretches", 0.0)
        _write_list(final_list, [_entry(index, source_name, a, b) for a, b in kept])
        returncode, log, _overflowed = _run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
             "-f", "concat", "-safe", "0", "-i", _FINAL_LIST,
             "-i", source_name,
             "-map", "0:V?", "-map", "0:a?",
             "-map_metadata", "1", "-map_chapters", "-1",
             "-c", "copy", "-movflags", "+faststart", "-f", muxer, str(output)],
            watch=watch, **common,
        )
        if returncode != 0:
            lines = [line.strip() for line in log.decode("utf-8", "replace").splitlines()
                     if line.strip()]
            detail = lines[-1][:500] if lines else f"FFmpeg exited with status {returncode}"
            raise CutError(f"The clean stretches could not be joined: {detail}")
    finally:
        for leftover in (test_list, final_list):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass

    report("joining clean stretches", 1.0)
    removed: list[dict[str, float]] = []
    position = 0
    while position < count:
        if position not in damaged:
            position += 1
            continue
        last = position
        while last < count and last in damaged:
            last += 1
        removed.append({
            "start": round(float(index.begins(position) - index.start), 3),
            "end": round(float(index.ends(last) - index.start), 3),
        })
        position = last
    kept_seconds = sum(
        (index.ends(b) - index.begins(a) for a, b in kept), Fraction(0)
    )
    source_seconds = index.end - index.start
    return {
        "source_seconds": round(float(source_seconds), 3),
        "kept_seconds": round(float(kept_seconds), 3),
        "removed_seconds": round(float(source_seconds - kept_seconds), 3),
        "removed": removed[:_REPORTED_RANGES],
        "removed_count": len(removed),
        "kept_count": len(kept),
        "tests": tests,
        "unlocated": unlocated,
    }
