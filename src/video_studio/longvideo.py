"""Long-video → vertical shorts pipeline: ffprobe/ffmpeg helpers and ASR grouping.

Production helpers are thin, typed wrappers around the ffmpeg toolchain. All
ffmpeg calls go through a single runner so behaviour (timeouts, error
surfaces) is consistent.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import captions, clips

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
AUDIO_WAV_RATE = 16_000
FFMPEG_TIMEOUT_S = 600


class MediaError(ValueError):
    """Raised when a file is not a usable media file."""


def _run(cmd: Sequence[str], timeout: int = FFMPEG_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise MediaError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc


def probe_media(path: str | Path) -> dict:
    """Probe a media file; return duration_ms, width, height, has_audio.

    Raises ValueError if the file has no video stream.
    """
    proc = _run(
        [
            FFPROBE,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ]
    )
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError(f"no video stream found: {path}")
    fmt = data.get("format", {})
    duration_s = video.get("duration") or fmt.get("duration")
    if duration_s is None:
        raise ValueError(f"no duration reported for {path}")
    duration_ms = int(round(float(duration_s) * 1000))
    return {
        "duration_ms": duration_ms,
        "width": int(video["width"]),
        "height": int(video["height"]),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def extract_audio_wav(src: str | Path, out_wav: str | Path) -> Path:
    """Extract 16 kHz mono s16 PCM audio from *src* into *out_wav*."""
    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            FFMPEG,
            "-y",
            "-i",
            str(src),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(AUDIO_WAV_RATE),
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ]
    )
    return out_wav


def _shifted_srt(srt_cues: Sequence[captions.Cue], start_ms: int, end_ms: int) -> str:
    """Shift cues so clip start == 0, dropping cues entirely outside range."""
    shifted: list[captions.Cue] = []
    for cue in srt_cues:
        rel_start = cue.start_ms - start_ms
        rel_end = rel_start + cue.duration_ms
        if rel_end <= 0 or rel_start >= end_ms - start_ms:
            continue
        clipped_start = max(0, rel_start)
        clipped_end = min(end_ms - start_ms, rel_end)
        shifted.append(captions.Cue(cue.text, clipped_start, max(1, clipped_end - clipped_start)))
    return captions.to_srt(shifted)


def cut_vertical(
    src: str | Path,
    clip: clips.Clip,
    out_mp4: str | Path,
    width: int = 1080,
    height: int = 1920,
    srt_cues: list[captions.Cue] | None = None,
) -> Path:
    """Cut *clip* from *src* into a vertical (width x height) MP4.

    Uses accurate seek (-ss after -i), scales to cover then center-crops.
    When srt_cues are given, writes a sidecar .srt next to out_mp4 with cues
    shifted so the clip starts at 00:00:00. No subtitle burn-in filters.
    """
    if shutil.which(FFMPEG) is None:
        raise MediaError("ffmpeg not found on PATH")
    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    src_probe = probe_media(src)
    start_ms = max(0, min(clip.start_ms, src_probe["duration_ms"]))
    end_ms = max(start_ms + 1, min(clip.end_ms, src_probe["duration_ms"]))
    src_w, src_h = src_probe["width"], src_probe["height"]
    # scale to cover, then center-crop: exact target dimensions guaranteed.
    scale = max(width / src_w, height / src_h)
    scaled_w = round(src_w * scale)
    scaled_h = round(src_h * scale)
    x = (scaled_w - width) // 2
    y = (scaled_h - height) // 2
    vf = f"scale={scaled_w}:{scaled_h}:flags=lanczos,crop={width}:{height}:{x}:{y},setsar=1"
    _run(
        [
            FFMPEG,
            "-y",
            "-i",
            str(src),
            "-ss",
            f"{start_ms / 1000:.3f}",
            "-to",
            f"{end_ms / 1000:.3f}",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
    )
    if srt_cues:
        srt_text = _shifted_srt(srt_cues, start_ms, end_ms)
        srt_path = out_mp4.with_suffix(".srt")
        srt_path.write_text(srt_text, encoding="utf-8")
    return out_mp4


def segments_from_words(
    words: list[tuple[str, int, int]],
    max_gap_ms: int = 700,
    max_len_ms: int = 8000,
) -> list[clips.Segment]:
    """Group ASR words ``(text, start_ms, end_ms)`` into sentence-like segments.

    Breaks after a word ending in '.', '?' or '!', on a gap > max_gap_ms
    between consecutive words, or when a segment would exceed max_len_ms.
    """
    segments: list[clips.Segment] = []
    buf: list[tuple[str, int, int]] = []

    def flush() -> None:
        if not buf:
            return
        text = " ".join(w for w, _, _ in buf).strip()
        segments.append(clips.Segment(buf[0][1], buf[-1][2], text))
        buf.clear()

    for word, start_ms, end_ms in words:
        if buf:
            gap = start_ms - buf[-1][2]
            overlong = (end_ms - buf[0][1]) > max_len_ms
            if gap > max_gap_ms or overlong:
                flush()
        buf.append((word.strip(), start_ms, end_ms))
        if word.rstrip()[-1:] in (".", "?", "!"):
            flush()
    flush()
    return segments
