"""Check actual packet presentation timestamps for the creative motion path."""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path


class FrameClockError(ValueError):
    """The encoded video does not have the promised constant frame cadence."""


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
        tick = Fraction(info["streams"][0]["time_base"])
        if not 0 < tick < Fraction(1, fps * 2):
            raise ValueError("time base too coarse")
        pts = sorted(int(packet["pts"]) for packet in info["packets"])
        if len(set(pts)) != frames:
            raise ValueError("duplicate presentation timestamp")
        if any(abs(stamp * tick - Fraction(index, fps)) > tick for index, stamp in enumerate(pts)):
            raise ValueError("nonuniform frame cadence")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise FrameClockError("creative video frame cadence does not match the scene") from exc
