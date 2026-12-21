"""Validate decoded AAC presentation continuity for generated creative MP4s."""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path


class AudioClockError(ValueError):
    """The generated audio does not satisfy the canonical sample clock."""


def verify_audio_clock(path: Path, frames: int, fps: int, *, timeout_s: int) -> None:
    """Check stereo AAC-LC coverage, including interior packet loss.

    The canonical mixer produces 44.1 kHz stereo and rounds its timeline to
    milliseconds. MP4 may expose up to 1023 final AAC padding samples. This
    verifier is for server-generated creative artifacts, not source uploads.
    """
    if type(frames) is not int or not 1 <= frames <= 7200 or type(fps) is not int or not 1 <= fps <= 60:
        raise AudioClockError("invalid creative audio clock")
    if frames > fps * 120 or type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
        raise AudioClockError("invalid creative audio clock bounds")
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise AudioClockError("ffprobe unavailable for audio clock verification")
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-select_streams",
                "a:0",
                "-show_frames",
                "-show_streams",
                "-show_entries",
                "frame=best_effort_timestamp,nb_samples,channels:stream=codec_name,profile,sample_rate,channels,channel_layout,time_base,start_pts,duration_ts",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=True,
            timeout=timeout_s,
        )
        if proc.stderr:
            raise ValueError("decoder reported errors")
        info = json.loads(proc.stdout)
        streams, decoded = info["streams"], info["frames"]
        if len(streams) != 1:
            raise ValueError("audio stream count")
        stream = streams[0]
        if (
            stream["codec_name"] != "aac"
            or stream["profile"] != "LC"
            or int(stream["sample_rate"]) != 44100
            or stream["channels"] != 2
            or stream["channel_layout"] != "stereo"
            or Fraction(stream["time_base"]) != Fraction(1, 44100)
            or int(stream["start_pts"]) != 0
        ):
            raise ValueError("audio format or clock")
        duration = int(stream["duration_ts"])
        expected = Fraction(frames * 44100, fps)
        # Presentation duration excludes decoder padding. Allow the canonical
        # millisecond rounding plus one sample, not a full AAC block.
        if duration <= 0 or abs(duration - expected) > 45:
            raise ValueError("audio duration")
        cursor = 0
        if not decoded or len(decoded) > (120 * 44100 // 1024) + 3:
            raise ValueError("decoded frame count")
        for frame in decoded:
            samples = frame["nb_samples"]
            if (
                type(samples) is not int
                or not 1 <= samples <= 1024
                or frame["channels"] != 2
                or int(frame["best_effort_timestamp"]) != cursor
            ):
                raise ValueError("discontinuous decoded audio")
            cursor += samples
        if not duration <= cursor <= duration + 1023 or cursor < expected - 45:
            raise ValueError("decoded audio coverage")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise AudioClockError("creative audio sample clock does not match the scene") from exc
