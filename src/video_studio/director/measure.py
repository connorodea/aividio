"""Deterministic measurements of a rendered MP4 with ffmpeg: loudness, black and frozen stretches, sample frames.

These are the numbers the final QA gate checks; docs/pipeline/DIAGNOSIS.md uses the same functions on the
legacy pipeline's output so before/after scores are comparable.
"""

import json
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from video_studio.providers.base import ProviderError

LOUDNESS_RANGE_LUFS = (-26.0, -14.0)
# Longest stretch of black or frozen picture the final QA accepts. Slow zooms are not frozen (pixels change).
MAX_BLACK_S = 0.5
MAX_FROZEN_S = 2.5
# Match the renderer's 150 ms duration tolerance, allowing normal encoder padding.
MAX_AV_SKEW_S = 0.15
# A continuous near-silent mix during planned narration is a dropped-audio defect.
NARRATION_SILENCE_S = 2.0


class MeasureError(ProviderError):
    """A measurement failed; a ProviderError so the director records the stage and the job runner reports it."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise MeasureError(f"{Path(cmd[0]).name} measurement timed out after {timeout} s", retryable=True) from exc


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise MeasureError("ffmpeg is not installed")
    return path


def _stderr(args: list[str], timeout: int = 600) -> str:
    # FFmpeg normally conceals some decoder errors and still exits zero. QA must reject damaged media.
    proc = _run([_ffmpeg(), "-hide_banner", "-nostats", "-xerror", *args], timeout)
    if proc.returncode != 0:
        raise MeasureError(proc.stderr.decode(errors="replace")[-800:])
    return proc.stderr.decode(errors="replace")


def integrated_loudness(path: Path) -> float:
    """EBU R128 integrated loudness of the file's audio in LUFS."""
    err = _stderr(["-i", str(path), "-map", "0:a:0", "-af", "ebur128=framelog=quiet", "-f", "null", "-"])
    found = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", err)
    if not found:
        raise MeasureError("ebur128 printed no integrated loudness")
    return float("-inf") if found[-1] == "-inf" else float(found[-1])


@dataclass(frozen=True)
class Stretch:
    start_s: float
    end_s: float

    @property
    def seconds(self) -> float:
        return round(self.end_s - self.start_s, 3)


def _video_duration_s(path: Path, *, terminal_kind: str = "black") -> float:
    """Duration of the first video stream, excluding any audio-only tail."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MeasureError("ffprobe is not installed")
    out = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        60,
    )
    try:
        duration = float(out.stdout.decode().strip())
        if out.returncode or not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid video duration")
    except ValueError as exc:
        raise MeasureError(f"Cannot verify terminal {terminal_kind} stretch: invalid video duration") from exc
    return duration


def black_stretches(path: Path, min_s: float = 0.1) -> list[Stretch]:
    # blackdetect's EOF summary ends at the last frame's PTS, not the end of
    # that frame. Use transition metadata and close a trailing black stretch
    # at the video stream's actual end, relative to its first frame.
    filters = (
        f"setpts=PTS-STARTPTS,blackdetect=d={min_s}:pix_th=0.10,"
        "metadata=mode=print:key=lavfi.black_start,metadata=mode=print:key=lavfi.black_end"
    )
    err = _stderr(["-i", str(path), "-map", "0:v:0", "-vf", filters, "-f", "null", "-"])
    spans = []
    start = None
    for kind, raw in re.findall(r"lavfi\.black_(start|end)=([^\s]+)", err):
        try:
            t = float(raw)
        except ValueError as exc:
            raise MeasureError("Invalid black transition timestamp") from exc
        if not math.isfinite(t) or t < 0:
            raise MeasureError("Invalid black transition timestamp")
        if kind == "start" and start is None:
            start = t
        elif kind == "end" and start is not None and t >= start:
            spans.append(Stretch(start, t))
            start = None
        else:
            raise MeasureError("Invalid black transition sequence")
    if start is not None:
        end = _video_duration_s(path)
        if end <= start:
            raise MeasureError("Cannot verify terminal black stretch: invalid end time")
        spans.append(Stretch(start, end))
    return [span for span in spans if span.seconds >= min_s]


def frozen_stretches(path: Path, min_s: float = 1.0) -> list[Stretch]:
    # A terminal freeze ends with the picture, not with a possibly longer audio stream.
    # Normalize timestamps to the first video frame, just as black_stretches does.
    filters = f"setpts=PTS-STARTPTS,freezedetect=n=0.001:d={min_s}"
    err = _stderr(["-i", str(path), "-map", "0:v:0", "-vf", filters, "-f", "null", "-"])
    spans = []
    start = None
    for kind, raw in re.findall(r"\bfreeze_(start|end):\s+(\S+)", err):
        try:
            t = float(raw)
        except ValueError as exc:
            raise MeasureError("Invalid freeze transition timestamp") from exc
        if not math.isfinite(t) or t < 0:
            raise MeasureError("Invalid freeze transition timestamp")
        if kind == "start" and start is None:
            start = t
        elif kind == "end" and start is not None and t >= start:
            spans.append(Stretch(start, t))
            start = None
        else:
            raise MeasureError("Invalid freeze transition sequence")
    if start is not None:
        end = _video_duration_s(path, terminal_kind="frozen")
        if end <= start:
            raise MeasureError("Cannot verify terminal frozen stretch: invalid end time")
        spans.append(Stretch(start, end))
    return spans


def media_duration_s(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MeasureError("ffprobe is not installed")
    out = _run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)], 60)
    if out.returncode != 0:
        raise MeasureError(f"ffprobe could not read {path.name}: {out.stderr.decode(errors='replace')[-300:]}")
    return float(out.stdout.decode().strip() or 0)


def stream_spans(path: Path) -> tuple[Stretch, Stretch]:
    """Probe the actual video/audio stream intervals, not just the container duration."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MeasureError("ffprobe is not installed")
    out = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,start_time,duration",
            "-of",
            "json",
            str(path),
        ],
        60,
    )
    if out.returncode != 0:
        raise MeasureError(f"ffprobe could not read streams: {out.stderr.decode(errors='replace')[-300:]}")
    try:
        streams = json.loads(out.stdout)["streams"]
        spans: dict[str, list[Stretch]] = {"video": [], "audio": []}
        for stream in streams:
            kind = stream["codec_type"]
            if kind not in spans:
                continue
            start = float(stream["start_time"])
            duration = float(stream["duration"])
            end = start + duration
            if not all(math.isfinite(v) for v in (start, duration, end)) or duration <= 0:
                raise ValueError("invalid stream timing")
            spans[kind].append(Stretch(start, end))
        if len(spans["video"]) != 1 or len(spans["audio"]) != 1:
            raise ValueError("expected exactly one video and one audio stream")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise MeasureError(f"Cannot verify audio/video stream timing: {exc}") from exc
    return spans["video"][0], spans["audio"][0]


def silent_stretches(path: Path, audio_span: Stretch) -> list[Stretch]:
    """Near-silent intervals in output time, including a terminal silence."""
    filters = f"asetpts=PTS-STARTPTS,silencedetect=n=-50dB:d={NARRATION_SILENCE_S}"
    err = _stderr(["-i", str(path), "-map", "0:a:0", "-af", filters, "-f", "null", "-"])
    spans = []
    start = None
    for kind, raw in re.findall(r"\bsilence_(start|end):\s+(\S+)", err):
        try:
            t = float(raw)
        except ValueError as exc:
            raise MeasureError("Invalid silence transition timestamp") from exc
        if not math.isfinite(t) or t < 0:
            raise MeasureError("Invalid silence transition timestamp")
        if kind == "start" and start is None:
            start = t
        elif kind == "end" and start is not None and t >= start:
            spans.append(Stretch(audio_span.start_s + start, audio_span.start_s + t))
            start = None
        else:
            raise MeasureError("Invalid silence transition sequence")
    if start is not None:
        if audio_span.start_s + start >= audio_span.end_s:
            raise MeasureError("Cannot verify terminal silence: invalid end time")
        spans.append(Stretch(audio_span.start_s + start, audio_span.end_s))
    return spans


def sample_frames(path: Path, times_s: list[float], out_dir: Path, width: int = 360) -> list[Path]:
    """One JPEG per timestamp, scaled to `width` (enough for a vision model, cheap in tokens)."""
    if any(not math.isfinite(t) or t < 0 for t in times_s):
        raise MeasureError("Frame sample timestamps must be finite and non-negative")
    out_dir.mkdir(parents=True, exist_ok=True)
    # FFmpeg can exit successfully without writing a frame (for example, at EOF).
    # Extract into a fresh directory so a previous QA attempt cannot supply a stale
    # frame. Do not expose the new set until every requested frame was produced.
    with tempfile.TemporaryDirectory(prefix=".sample-", dir=out_dir) as tmp:
        staged = []
        for i, t in enumerate(times_s):
            dest = Path(tmp) / f"frame_{i:02d}.jpg"
            _stderr(
                [
                    "-y",
                    "-ss",
                    f"{t:.3f}",
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={width}:-2",
                    str(dest),
                ]
            )
            if not dest.is_file() or dest.stat().st_size == 0:
                raise MeasureError(f"No video frame produced at {t:.3f} s")
            staged.append(dest)
        frames = []
        for source in staged:
            dest = out_dir / source.name
            source.replace(dest)
            frames.append(dest)
    return frames


def contact_sheet(path: Path, dest: Path, tiles: int = 12, cols: int = 6) -> Path:
    """A cols x rows grid of evenly spaced frames, for docs and side-by-side comparisons."""
    step = media_duration_s(path) / tiles
    rows = -(-tiles // cols)
    _stderr(
        [
            "-y",
            "-i",
            str(path),
            "-vf",
            f"fps=1/{step:.4f},scale=270:480,tile={cols}x{rows}",
            "-frames:v",
            "1",
            str(dest),
        ]
    )
    return dest


@dataclass
class MediaReport:
    duration_s: float
    loudness_lufs: float
    black: list[Stretch] = field(default_factory=list)
    frozen: list[Stretch] = field(default_factory=list)
    video_span: Stretch | None = None
    audio_span: Stretch | None = None
    silent: list[Stretch] = field(default_factory=list)

    def problems(self, *, narration_spans: list[Stretch] | None = None) -> list[str]:
        lo, hi = LOUDNESS_RANGE_LUFS
        out = []
        if not lo <= self.loudness_lufs <= hi:
            out.append(f"loudness {self.loudness_lufs:.1f} LUFS is outside {lo:.0f}..{hi:.0f} LUFS")
        out += [f"black picture {b.seconds:.1f}s at {b.start_s:.1f}s" for b in self.black if b.seconds > MAX_BLACK_S]
        out += [f"frozen picture {f.seconds:.1f}s at {f.start_s:.1f}s" for f in self.frozen if f.seconds > MAX_FROZEN_S]
        if self.video_span is not None and self.audio_span is not None:
            start_delta = abs(self.video_span.start_s - self.audio_span.start_s)
            end_delta = abs(self.video_span.end_s - self.audio_span.end_s)
            if start_delta > MAX_AV_SKEW_S:
                out.append(f"audio/video stream start mismatch ({start_delta:.3f}s)")
            if end_delta > MAX_AV_SKEW_S:
                out.append(f"audio/video stream end mismatch ({end_delta:.3f}s)")
        # Only flag silence overlapping planned narration; a closing sources card may be silent.
        for silence in self.silent:
            for narration in narration_spans or []:
                start = max(silence.start_s, narration.start_s)
                end = min(silence.end_s, narration.end_s)
                if round(end - start, 3) >= NARRATION_SILENCE_S:
                    out.append(f"silent mix during narration ({end - start:.3f}s at {start:.3f}s)")
        return out

    def to_dict(self, *, narration_spans: list[Stretch] | None = None) -> dict:
        d = asdict(self)
        d["problems"] = self.problems(narration_spans=narration_spans)
        return d


def measure(path: Path) -> MediaReport:
    video_span, audio_span = stream_spans(path)
    return MediaReport(
        duration_s=round(media_duration_s(path), 3),
        loudness_lufs=round(integrated_loudness(path), 2),
        black=black_stretches(path),
        frozen=frozen_stretches(path),
        video_span=video_span,
        audio_span=audio_span,
        silent=silent_stretches(path, audio_span),
    )
