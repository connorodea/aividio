"""Validate encoded frame clocks and decoded graphics artifacts."""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

from video_studio.graphics.scene import SceneSpec


class FrameClockError(ValueError):
    """The encoded video does not have the promised constant frame cadence."""


def _check_timestamps(pts: list[int], tick: Fraction, fps: int) -> None:
    if not 0 < tick < Fraction(1, fps * 2):
        raise ValueError("time base too coarse")
    if len(set(pts)) != len(pts):
        raise ValueError("duplicate presentation timestamp")
    if any(abs(stamp * tick - Fraction(index, fps)) > tick for index, stamp in enumerate(sorted(pts))):
        raise ValueError("nonuniform frame cadence")


def verify_video_cadence(path: Path, frames: int, fps: int, *, timeout_s: int) -> None:
    """Require one video packet per frame on the zero-based presentation grid.

    MP4 H.264 packet order may differ from presentation order (B-frames).
    Average frame rate and total duration alone cannot detect uneven timing.
    Allow one container time-base tick for rounding nonintegral frame periods.
    This checks locally generated MP4s, not arbitrary uploaded media.
    """
    if type(frames) is not int or not 1 <= frames <= 7200 or type(fps) is not int or not 1 <= fps <= 60:
        raise FrameClockError("invalid creative video frame clock")
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise FrameClockError("ffprobe is unavailable for frame cadence verification")
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-select_streams",
                "v:0",
                "-show_packets",
                "-show_streams",
                "-show_entries",
                "packet=pts:stream=time_base",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=timeout_s,
        )
        info = json.loads(proc.stdout)
        if len(info["streams"]) != 1 or len(info["packets"]) != frames:
            raise ValueError("frame count")
        _check_timestamps([int(p["pts"]) for p in info["packets"]], Fraction(info["streams"][0]["time_base"]), fps)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise FrameClockError("creative video frame cadence does not match the scene") from exc


def verify_scene_video(path: Path, scene: SceneSpec, *, timeout_s: float) -> None:
    """Decode a staged H.264 or ProRes movie and validate its single video track before publication."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-err_detect",
                "explode",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-show_frames",
                "-show_streams",
                "-read_intervals",
                f"%+#{scene.frame_count + 1}",
                "-show_entries",
                "frame=pts,width,height,pix_fmt:stream=codec_name,time_base,duration_ts,nb_frames",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=timeout_s,
        )
        # ffprobe can report a decoder error on stderr and still exit successfully.
        if result.stderr.strip():
            raise ValueError("decoder error")
        info = json.loads(result.stdout)
        (stream,) = info["streams"]
        frames = info["frames"]
        tick = Fraction(stream["time_base"])
        if (
            stream["codec_name"] != ("prores" if scene.transparent else "h264")
            or int(stream["nb_frames"]) != scene.frame_count
            or len(frames) != scene.frame_count
            or abs(int(stream["duration_ts"]) * tick - Fraction(scene.frame_count, scene.fps)) > tick
        ):
            raise ValueError("unexpected encoded video stream")
        formats = {"yuva444p10le", "yuva444p12le"} if scene.transparent else {"yuv420p"}
        if any((f["width"], f["height"]) != (scene.width, scene.height) or f["pix_fmt"] not in formats for f in frames):
            raise ValueError("unexpected decoded frame format")
        _check_timestamps([int(f["pts"]) for f in frames], tick, scene.fps)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise FrameClockError("invalid encoded scene video") from exc
