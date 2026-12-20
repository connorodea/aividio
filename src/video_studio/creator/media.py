"""Local media checks for creator exports; never mutate the original recording."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any


class MediaValidationError(ValueError):
    """A local recording cannot be safely used as a publishable video."""


def sha256_file(path: Path) -> str:
    """Hash file bytes without loading a complete recording into memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(command: list[str], operation: str, *, timeout: float = 120) -> str:
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise MediaValidationError(f"{operation} requires {command[0]} installed on this worker.") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaValidationError(f"{operation} exceeded its processing time limit.") from exc
    except subprocess.CalledProcessError as exc:
        # FFmpeg diagnostics can contain source URLs, paths and embedded metadata.
        raise MediaValidationError(f"{operation} failed (exit code {exc.returncode}).") from exc
    return result.stdout


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _ratio(value: Any) -> float | None:
    try:
        number = float(Fraction(str(value).replace(":", "/")))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _duration(stream: dict[str, Any]) -> float | None:
    raw_duration = stream.get("duration")
    seconds = _number(raw_duration)
    if raw_duration is not None and str(raw_duration).upper() != "N/A" and (seconds is None or seconds <= 0):
        raise MediaValidationError("Media duration must be finite and greater than zero.")
    if seconds is None:
        ticks = _number(stream.get("duration_ts"))
        time_base = _ratio(stream.get("time_base"))
        if ticks is not None and time_base is not None:
            seconds = ticks * time_base
    return seconds if seconds is not None and math.isfinite(seconds) and seconds > 0 else None


def _probe(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.stat().st_size == 0:
        raise MediaValidationError("A nonempty local video file is required.")
    raw = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        "Video inspection",
        timeout=60,
    )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MediaValidationError("Video inspection returned invalid metadata.") from exc
    if not isinstance(payload, dict):
        raise MediaValidationError("Video inspection returned invalid metadata.")
    return payload


def _details(payload: dict[str, Any], *, vertical: bool) -> tuple[dict[str, Any], int, int]:
    streams = payload.get("streams", [])
    videos = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos:
        raise MediaValidationError("The recording has no video stream.")
    if not audios:
        raise MediaValidationError("The recording has no audio stream.")
    video, audio = videos[0], audios[0]
    width = _number(video.get("width"))
    height = _number(video.get("height"))
    fps = _ratio(video.get("avg_frame_rate")) or _ratio(video.get("r_frame_rate"))
    if width is None or height is None or width <= 0 or height <= 0 or fps is None:
        raise MediaValidationError("The video dimensions or frame rate are invalid.")
    rotation = _number(video.get("tags", {}).get("rotate")) or 0.0
    for entry in video.get("side_data_list", []):
        if entry.get("side_data_type") == "Display Matrix":
            rotation = _number(entry.get("rotation")) or 0.0
    pixel_aspect = _ratio(video.get("sample_aspect_ratio")) or 1.0
    display_aspect = width * pixel_aspect / height
    if math.isclose(abs(rotation) % 180, 90, abs_tol=0.1):
        width, height = height, width
        display_aspect = 1 / display_aspect
    if vertical and not math.isclose(display_aspect, 9 / 16, rel_tol=0.01):
        raise MediaValidationError("The vertical export must have a 9:16 display aspect ratio.")
    if not video.get("codec_name") or not audio.get("codec_name"):
        raise MediaValidationError("The recording uses an unidentified video or audio codec.")
    if (_number(audio.get("sample_rate")) or 0) <= 0 or (_number(audio.get("channels")) or 0) <= 0:
        raise MediaValidationError("The audio stream has invalid sampling metadata.")
    container_duration = _duration(payload.get("format", {}))
    video_duration = _duration(video)
    audio_duration = _duration(audio)
    duration = video_duration or container_duration
    if duration is None:
        raise MediaValidationError("The video duration must be finite and greater than zero.")
    tolerance = max(0.5, 3 / fps)
    if video_duration is not None and audio_duration is not None:
        video_start = _number(video.get("start_time")) or 0.0
        audio_start = _number(audio.get("start_time")) or 0.0
        if (
            abs(video_duration - audio_duration) > tolerance
            or abs(video_start - audio_start) > tolerance
            or abs(video_start + video_duration - audio_start - audio_duration) > tolerance
        ):
            raise MediaValidationError("The audio and video durations or start times differ materially.")
    details = {
        "duration_seconds": duration,
        "width": int(width),
        "height": int(height),
        "video_codec": video["codec_name"],
        "audio_codec": audio["codec_name"],
        "has_audio": True,
        "fps": fps,
    }
    return details, int(video["index"]), int(audio["index"])


def inspect_video(path: Path, *, vertical: bool = False, full_decode: bool = True) -> dict[str, Any]:
    """Inspect real streams and, by default, decode both fully to detect corruption.

    Width/height follow display rotation. ``vertical`` requires a 9:16 display
    ratio, including pixel aspect. Duration disagreement above 0.5 seconds or
    three video frames (whichever is larger) is rejected when streams expose it.
    This checks playability and stream presence, not speech content or loudness.
    """
    source = Path(path).expanduser().resolve()
    details, video_index, audio_index = _details(_probe(source), vertical=vertical)
    if full_decode:
        _run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-err_detect",
                "explode",
                "-protocol_whitelist",
                "file",
                "-i",
                str(source),
                "-map",
                f"0:{video_index}",
                "-map",
                f"0:{audio_index}",
                "-f",
                "null",
                "-",
            ],
            "Full video and audio decode",
            timeout=max(120, min(7200, details["duration_seconds"] * 4)),
        )
    return details


def make_thumbnail(video: Path, destination: Path, *, at_seconds: float | None = None) -> Path:
    """Extract an actual source frame, preserving display aspect and the original.

    The default frame is 10% into the video, capped at five seconds. Existing
    destinations are never overwritten, and partial renders are not installed.
    """
    source = Path(video).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()
    if destination.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise MediaValidationError("Thumbnail destination must be JPG, PNG or WebP.")
    if destination.exists() or source == destination:
        raise FileExistsError("The thumbnail destination already exists.")
    details, video_index, _ = _details(_probe(source), vertical=False)
    when = min(5.0, details["duration_seconds"] * 0.1) if at_seconds is None else _number(at_seconds)
    if when is None or not 0 <= when < details["duration_seconds"]:
        raise MediaValidationError("The thumbnail timestamp must be within the video duration.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".thumbnail-", dir=destination.parent) as directory:
        temporary = Path(directory) / f"frame{destination.suffix.lower()}"
        _run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-n",
                "-ss",
                f"{when:.6f}",
                "-protocol_whitelist",
                "file",
                "-i",
                str(source),
                "-map",
                f"0:{video_index}",
                "-frames:v",
                "1",
                "-an",
                "-map_metadata",
                "-1",
                "-vf",
                "scale=trunc(iw*sar/2)*2:ih,setsar=1",
                "-q:v",
                "2",
                str(temporary),
            ],
            "Thumbnail extraction",
        )
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise MediaValidationError("Thumbnail extraction produced no image.")
        # Same-filesystem link makes installation atomic and refuses overwrites.
        os.link(temporary, destination)
    return destination
