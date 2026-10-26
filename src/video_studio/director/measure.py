"""Deterministic measurements of a rendered MP4 with ffmpeg: loudness, black and frozen stretches, sample frames.

These are the numbers the final QA gate checks; docs/pipeline/DIAGNOSIS.md uses the same functions on the
legacy pipeline's output so before/after scores are comparable.
"""

import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from video_studio.providers.base import ProviderError

LOUDNESS_RANGE_LUFS = (-26.0, -14.0)
# Longest stretch of black or frozen picture the final QA accepts. Slow zooms are not frozen (pixels change).
MAX_BLACK_S = 0.5
MAX_FROZEN_S = 2.5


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
    proc = _run([_ffmpeg(), "-hide_banner", "-nostats", *args], timeout)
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


def black_stretches(path: Path, min_s: float = 0.1) -> list[Stretch]:
    err = _stderr(["-i", str(path), "-map", "0:v:0", "-vf", f"blackdetect=d={min_s}:pix_th=0.10", "-f", "null", "-"])
    return [Stretch(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", err)]


def frozen_stretches(path: Path, min_s: float = 1.0) -> list[Stretch]:
    err = _stderr(["-i", str(path), "-map", "0:v:0", "-vf", f"freezedetect=n=0.001:d={min_s}", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"freeze_end: ([\d.]+)", err)]
    duration = media_duration_s(path)
    return [Stretch(s, ends[i] if i < len(ends) else duration) for i, s in enumerate(starts)]


def media_duration_s(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise MeasureError("ffprobe is not installed")
    out = _run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)], 60)
    if out.returncode != 0:
        raise MeasureError(f"ffprobe could not read {path.name}: {out.stderr.decode(errors='replace')[-300:]}")
    return float(out.stdout.decode().strip() or 0)


def sample_frames(path: Path, times_s: list[float], out_dir: Path, width: int = 360) -> list[Path]:
    """One JPEG per timestamp, scaled to `width` (enough for a vision model, cheap in tokens)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for i, t in enumerate(times_s):
        dest = out_dir / f"frame_{i:02d}.jpg"
        _stderr(["-y", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", "-vf", f"scale={width}:-2", str(dest)])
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

    def problems(self) -> list[str]:
        lo, hi = LOUDNESS_RANGE_LUFS
        out = []
        if not lo <= self.loudness_lufs <= hi:
            out.append(f"loudness {self.loudness_lufs:.1f} LUFS is outside {lo:.0f}..{hi:.0f} LUFS")
        out += [f"black picture {b.seconds:.1f}s at {b.start_s:.1f}s" for b in self.black if b.seconds > MAX_BLACK_S]
        out += [f"frozen picture {f.seconds:.1f}s at {f.start_s:.1f}s" for f in self.frozen if f.seconds > MAX_FROZEN_S]
        return out

    def to_dict(self) -> dict:
        d = asdict(self)
        d["problems"] = self.problems()
        return d


def measure(path: Path) -> MediaReport:
    return MediaReport(
        duration_s=round(media_duration_s(path), 3),
        loudness_lufs=round(integrated_loudness(path), 2),
        black=black_stretches(path),
        frozen=frozen_stretches(path),
    )
