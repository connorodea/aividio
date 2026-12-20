"""Thin wrappers around the ffmpeg / ffprobe command-line tools.

We shell out to the system binaries instead of using a Python ffmpeg binding:
one fewer dependency, and the CLI is the stable, documented interface.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass


class MediaError(RuntimeError):
    """Raised when ffmpeg / ffprobe fails or is missing."""


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:  # ffmpeg/ffprobe not installed
        raise MediaError(f"{cmd[0]} not found — install ffmpeg") from exc
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "").strip().splitlines()[-5:]
        raise MediaError(f"{cmd[0]} failed:\n" + "\n".join(tail)) from exc


def probe_duration(path: str) -> float:
    """Return the media duration in seconds."""
    out = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            path,
        ]
    ).stdout
    return float(json.loads(out)["format"]["duration"])


@dataclass
class VideoInfo:
    width: int
    height: int
    duration: float


def _stream_ms(stream: dict) -> int:
    """A stream's length in ms, read like video_studio.ingest.stream_duration_ms."""
    try:
        if stream.get("duration") not in (None, "", "N/A"):
            return round(float(stream["duration"]) * 1000)
        tags = {k.upper(): v for k, v in (stream.get("tags") or {}).items()}
        h, m, sec = str(tags["DURATION"]).split(":")
        return round((int(h) * 3600 + int(m) * 60 + float(sec)) * 1000)
    except (KeyError, TypeError, ValueError):
        return 0


def _fps(stream: dict) -> float:
    """Frame rate as video_studio.ingest reads it: avg, then r_frame_rate, 1-240."""
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(stream.get(key, "0/1")).partition("/")
        try:
            value = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if 1 <= value <= 240:
            return round(value, 3)
    return 30.0


def playback_window(path: str) -> tuple[float, float]:
    """Seconds where both picture and sound play, on the file's playback clock.

    Captions must sit inside this window; it follows the same arithmetic as the
    Studio bridge check so clips the engine writes pass it.
    """
    data = json.loads(
        _run(["ffprobe", "-v", "error", "-show_entries", "format=start_time:stream", "-of", "json", path]).stdout
    )
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise MediaError(f"no video stream in {path}")
    # Whole milliseconds, each part rounded before summing, exactly like the bridge.
    frame = round(1000 / _fps(video))
    origin = float((data.get("format") or {}).get("start_time") or 0)
    v0 = round(1000 * (float(video.get("start_time") or 0) - origin))
    first, last = max(0, v0 - frame), v0 + _stream_ms(video) + frame
    if audio is not None:  # silent clips are bounded by the picture alone
        rate = int(audio.get("sample_rate") or 0)
        pad = max(frame, round(1024000 / rate)) if rate > 0 else frame
        a0 = round(1000 * (float(audio.get("start_time") or 0) - origin))
        first = max(first, a0 - pad)
        last = min(last, a0 + _stream_ms(audio) + pad)
    first, last = first / 1000, last / 1000
    return first, last


def probe_video(path: str) -> VideoInfo:
    out = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:format=duration",
            "-of",
            "json",
            path,
        ]
    ).stdout
    data = json.loads(out)
    stream = (data.get("streams") or [{}])[0]
    return VideoInfo(
        width=int(stream.get("width", 0)),
        height=int(stream.get("height", 0)),
        duration=float(data["format"]["duration"]),
    )


def extract_audio(video_path: str, wav_path: str) -> str:
    """Extract 16 kHz mono PCM wav — the format Whisper wants."""
    os.makedirs(os.path.dirname(wav_path) or ".", exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            video_path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            wav_path,
        ]
    )
    return wav_path


# Vertical 9:16 canvas used by every short-form platform (TikTok / Reels / Shorts).
VERTICAL_W, VERTICAL_H = 1080, 1920
_CAPTION_MARGIN_BOTTOM = 240  # px from the bottom edge to the caption baseline


def _reframe_base(reframe: str) -> str:
    """Filtergraph that turns the source into a 1080x1920 frame, ending in [base].

    ``fit`` (default): the whole 16:9 frame is kept and centered on a blurred,
    darkened copy of itself — the standard podcast-Short look (no speaker is
    cropped out). ``crop``: zoom-and-center-crop to fill (loses the sides).
    """
    if reframe == "crop":
        return (
            f"[0:v]scale={VERTICAL_W}:{VERTICAL_H}:"
            f"force_original_aspect_ratio=increase,"
            f"crop={VERTICAL_W}:{VERTICAL_H}[base]"
        )
    # fit (default)
    return (
        "[0:v]split=2[bg][fg];"
        f"[bg]scale={VERTICAL_W}:{VERTICAL_H}:force_original_aspect_ratio=increase,"
        f"crop={VERTICAL_W}:{VERTICAL_H},gblur=sigma=30,eq=brightness=-0.12[bgb];"
        f"[fg]scale={VERTICAL_W}:{VERTICAL_H}:force_original_aspect_ratio=decrease[fgs];"
        "[bgb][fgs]overlay=(W-w)/2:(H-h)/2[base]"
    )


def _build_filtergraph(overlays, reframe: str) -> tuple[str, str]:
    """Return (filter_complex, final_video_label).

    First reframe the source to vertical; then overlay each caption PNG, gated
    to its cue's time window. ``t`` is the output timeline (0-based), which
    matches cue times because we seek before the input.
    """
    graph = [_reframe_base(reframe)]
    label = "base"
    for i, ov in enumerate(overlays):
        src_png = i + 1  # input index: 0 is the video, PNGs follow
        nxt = f"v{i}"
        graph.append(
            f"[{label}][{src_png}:v]overlay="
            f"x=(main_w-overlay_w)/2:"
            f"y=main_h-overlay_h-{_CAPTION_MARGIN_BOTTOM}:"
            f"enable='between(t,{ov.start:.3f},{ov.end:.3f})'[{nxt}]"
        )
        label = nxt
    return ";".join(graph), label


def cut_vertical_clip(
    src_video: str,
    start: float,
    duration: float,
    out_path: str,
    overlays=None,
    reframe: str = "fit",
) -> str:
    """Cut [start, start+duration) from src_video, reframe to 9:16, and burn in
    caption PNGs via the overlay filter. ``overlays`` is a list of objects with
    ``png``, ``start`` and ``end`` (times relative to the clip). ``reframe`` is
    ``fit`` (keep whole frame on blurred fill) or ``crop`` (center-crop)."""
    overlays = overlays or []
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    cmd = ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", os.path.abspath(src_video)]
    for ov in overlays:
        cmd += ["-i", os.path.abspath(ov.png)]

    graph, vlabel = _build_filtergraph(overlays, reframe)
    cmd += [
        "-t",
        f"{duration:.3f}",
        "-filter_complex",
        graph,
        "-map",
        f"[{vlabel}]",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        out_path,
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "").strip().splitlines()[-6:]
        raise MediaError("ffmpeg clip cut failed:\n" + "\n".join(tail)) from exc
    return out_path
