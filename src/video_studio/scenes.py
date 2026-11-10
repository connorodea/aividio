"""Scene cut detection for uploaded footage (UPS-680).

Uses the ffmpeg and ffprobe command-line tools that the app already ships. No Python video library is
needed. The ffmpeg `scene` score marks each frame that changes a lot from the frame before it, and
`showinfo` prints the time of each marked frame.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

DEFAULT_THRESHOLD = 0.3
_TIMEOUT_S = 600

_UNREADABLE = "Could not find scenes: this file is empty or not a readable video, so try again with an MP4 or MOV file."
_NO_FFMPEG = "Could not find scenes: ffmpeg is not installed, so install ffmpeg and try again."
_PTS_TIME = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


class SceneError(ValueError):
    """Why scenes could not be found, in one plain sentence the user can act on."""


def detect_scenes(path: str | Path, threshold: float = DEFAULT_THRESHOLD) -> list[tuple[float, float]]:
    """Return (start_s, end_s) for each scene of the video at `path`.

    A cut is any frame whose ffmpeg scene score is above `threshold` (0 to 1). Scenes tile the video:
    [0, t1), [t1, t2), ..., [tn, duration]. A video with no cuts is one scene.
    Raises SceneError with a plain sentence if the file is missing, empty, or not a readable video.
    """
    src = Path(path)
    if not src.is_file():
        raise SceneError(f"Could not find scenes: there is no file at {src}, so check the path and try again.")
    if src.stat().st_size == 0:
        raise SceneError(_UNREADABLE)

    duration = _probe_duration(src)
    cuts = _scene_cut_times(src, threshold)
    boundaries = [0.0, *[t for t in cuts if 0.0 < t < duration], duration]
    unique = sorted(set(boundaries))
    return [(start, end) for start, end in zip(unique, unique[1:], strict=False)]


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed tool name, file path passed as a list item
            args, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False
        )
    except FileNotFoundError as exc:
        raise SceneError(_NO_FFMPEG) from exc
    except subprocess.TimeoutExpired as exc:
        raise SceneError(_UNREADABLE) from exc


def _probe_duration(src: Path) -> float:
    """Length of the video in seconds. Raises SceneError if there is no video stream or no length."""
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-of",
            "json",
            "-show_entries",
            "format=duration:stream=codec_type",
            str(src),
        ]
    )
    if proc.returncode != 0:
        raise SceneError(_UNREADABLE)
    try:
        info = json.loads(proc.stdout or "{}")
        has_video = any(s.get("codec_type") == "video" for s in info.get("streams", []))
        duration = float(info.get("format", {}).get("duration", 0))
    except (ValueError, TypeError, AttributeError) as exc:
        raise SceneError(_UNREADABLE) from exc
    if not has_video or duration <= 0:
        raise SceneError(_UNREADABLE)
    return duration


def _scene_cut_times(src: Path, threshold: float) -> list[float]:
    """Times in seconds of frames whose scene score is above `threshold`, from ffmpeg's showinfo log."""
    proc = _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(src),
            "-an",
            "-filter:v",
            f"select='gt(scene,{threshold})',showinfo",
            "-f",
            "null",
            "-",
        ]
    )
    if proc.returncode != 0:
        raise SceneError(_UNREADABLE)
    return sorted({float(m.group(1)) for m in _PTS_TIME.finditer(proc.stderr or "")})


def format_scene_lines(scenes: Sequence[tuple[float, float]]) -> list[str]:
    """Plain lines such as 'Scene 1: 0:00 to 0:07' (whole seconds, rounded down)."""
    return [f"Scene {i}: {_clock(start)} to {_clock(end)}" for i, (start, end) in enumerate(scenes, 1)]


def scene_cuts_ms(scenes: Sequence[tuple[float, float]]) -> list[int]:
    """Scene boundaries in milliseconds, sorted and de-duplicated: every scene start plus the final end."""
    if not scenes:
        return []
    points = {round(start * 1000) for start, _ in scenes} | {round(scenes[-1][1] * 1000)}
    return sorted(points)


def _clock(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
