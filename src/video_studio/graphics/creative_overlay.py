"""Admission for a server-generated, full-canvas alpha motion track.

The worker must produce this track inside its private immutable snapshot using
SceneSpec. This is not a user-upload or remote URL input contract.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

from video_studio.graphics.video_clock import verify_video_cadence


class CreativeOverlayError(ValueError):
    """The alpha track does not match the timeline contract."""


def prepare_creative_overlay(
    path: Path, root: Path, *, width: int, height: int, frames: int, fps: int, timeout_s: int
) -> list[str]:
    """Validate the track and return local-only FFmpeg input arguments."""
    if not (type(frames) is int and type(fps) is int and 12 <= fps <= 60 and 1 <= frames <= fps * 120):
        raise CreativeOverlayError("invalid creative overlay clock")
    try:
        if path.suffix != ".mov" or path.is_symlink():
            raise ValueError("expected a generated MOV")
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or not resolved.is_relative_to(root.resolve(strict=True)):
            raise ValueError("overlay is outside the private snapshot")
        ffprobe = shutil.which("ffprobe")
        if ffprobe is None:
            raise ValueError("ffprobe unavailable")
        local = ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0"]
        info = json.loads(
            subprocess.run(
                [ffprobe, "-v", "error", *local, "-show_streams", "-of", "json", str(resolved)],
                capture_output=True,
                check=True,
                timeout=timeout_s,
            ).stdout
        )
        streams = info["streams"]
        if len(streams) != 1:
            raise ValueError("expected one video stream and no audio")
        stream = streams[0]
        tick = Fraction(stream["time_base"])
        if (
            stream["codec_type"] != "video"
            or stream["codec_name"] != "prores"
            or stream["profile"] != "4444"
            or stream["pix_fmt"] not in {"yuva444p10le", "yuva444p12le"}
            or (stream["width"], stream["height"]) != (width, height)
            or Fraction(stream["avg_frame_rate"]) != fps
            or int(stream["nb_frames"]) != frames
            or not 0 < tick < Fraction(1, fps * 2)
            or int(stream["start_pts"]) != 0
            or abs(int(stream["duration_ts"]) * tick - Fraction(frames, fps)) > tick
        ):
            raise ValueError("overlay stream does not match the timeline")
        verify_video_cadence(resolved, frames, fps, timeout_s=timeout_s)
        return ["-threads", "1", "-err_detect", "explode", *local, "-i", str(resolved)]
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise CreativeOverlayError("invalid generated creative alpha track") from exc
