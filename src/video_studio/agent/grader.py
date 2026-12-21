"""Score a finished video against a brief with real measurements (docs/AGENT.md#outcomes). No model reads the video:
every check is a number from ffprobe or ffmpeg, or text from the captions the video was made with."""

import json
import re
import shutil
import subprocess
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.clips import parse_srt
from video_studio.storage import job_dir

SHAPES = {"vertical": (1080, 1920), "square": (1080, 1080), "landscape": (1920, 1080)}
_SILENT_DB = -60.0  # quieter than this at its loudest point is a silent track
_PROBE_TIMEOUT_S = 60
_LATE_CUE_MS = 1000  # a cue this far past the end of the video was timed for something else
_MAX_VOLUME = re.compile(r"max_volume: (-?[\d.]+|-inf) dB")


class CannotMeasure(Exception):
    """The server cannot run a measurement, which says nothing about the video, so it must not cost a revision."""


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_seconds: float | None = Field(default=None, gt=0, le=3600)
    max_seconds: float | None = Field(default=None, gt=0, le=3600)
    shape: Literal["vertical", "square", "landscape"] = "vertical"
    audio: bool = Field(default=True, description="the video must have a track that is not silent")
    captions: bool = Field(default=True, description="the video must have captions timed inside it")
    must_mention: list[str] = Field(
        default_factory=list, max_length=10, description="words the user asked to hear; looked for in the captions"
    )

    @model_validator(mode="after")
    def _sane(self) -> "Brief":
        if self.min_seconds and self.max_seconds and self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds is more than max_seconds")
        if any(not 1 <= len(words.strip()) <= 100 for words in self.must_mention):
            raise ValueError("each must_mention entry needs 1 to 100 characters")
        return self


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str  # numbers and fixed words, except must_mention, which quotes the brief


@dataclass(frozen=True)
class Grade:
    checks: list[Check]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def score(self) -> float:
        return round(sum(c.passed for c in self.checks) / len(self.checks), 2)

    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    def as_dict(self) -> dict:
        return {"score": self.score, "passed": self.passed, "checks": [asdict(c) for c in self.checks]}


def _probe(path: Path) -> dict | None:
    """What ffprobe reads from the file, or None if it is not a media file."""
    tool = shutil.which("ffprobe")
    if not tool:
        raise CannotMeasure("ffprobe is not installed")
    try:
        done = subprocess.run(
            [tool, "-v", "error", "-of", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise CannotMeasure("ffprobe did not finish in time") from exc
    return json.loads(done.stdout) if done.returncode == 0 else None


def _max_volume(path: Path) -> float:
    tool = shutil.which("ffmpeg")
    if not tool:
        raise CannotMeasure("ffmpeg is not installed")
    try:
        done = subprocess.run(
            [tool, "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=2 * _PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise CannotMeasure("ffmpeg did not finish in time") from exc
    found = _MAX_VOLUME.search(done.stderr)
    if not found:
        raise CannotMeasure("ffmpeg did not report a volume")
    return float(found.group(1))


def _spoken(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def _duration_checks(seconds: float, brief: Brief) -> list[Check]:
    low, high = brief.min_seconds, brief.max_seconds
    if low is None and high is None:
        return []
    wanted = f"{low or 0:g} to {high:g} s" if high is not None else f"at least {low:g} s"
    ok = (low is None or seconds >= low) and (high is None or seconds <= high)
    return [Check("duration", ok, f"{seconds:.1f} s, wanted {wanted}")]


def _caption_checks(folder: Path, seconds: float, brief: Brief) -> list[Check]:
    path = folder / "captions.srt"
    try:
        segments = parse_srt(path.read_text(errors="replace")) if path.is_file() else []
    except ValueError:  # a broken file shows no captions to a player either
        segments = []
    checks = []
    if brief.captions:
        checks.append(Check("captions", bool(segments), f"{len(segments)} captions"))
        if segments:
            end = max(s.end_ms for s in segments)
            late = end > seconds * 1000 + _LATE_CUE_MS
            checks.append(
                Check("captions_timing", not late, f"last caption ends at {end / 1000:.1f} s of {seconds:.1f}")
            )
    heard = _spoken(" ".join(s.text for s in segments))
    for words in brief.must_mention:
        found = f" {_spoken(words)} " in f" {heard} "
        checks.append(Check("must_mention", found, f"{'found' if found else 'not found'}: {words}"))
    return checks


def grade(data_dir: Path, tenant_id: uuid.UUID, job_id: uuid.UUID, brief: Brief) -> Grade:
    """Raises CannotMeasure if the tools cannot run. A bad or missing file is a failed check, not an error."""
    folder = job_dir(data_dir, tenant_id, job_id)
    video = folder / "output.mp4"
    info = _probe(video) if video.is_file() else None
    if info is None:
        return Grade([Check("video_file", False, "no playable output.mp4")])
    checks = [Check("video_file", True, "playable")]
    streams = info.get("streams", [])
    picture = next((s for s in streams if s.get("codec_type") == "video"), None)
    width, height = SHAPES[brief.shape]
    size = (picture.get("width"), picture.get("height")) if picture else (0, 0)
    checks.append(Check("shape", size == (width, height), f"{size[0]}x{size[1]}, wanted {width}x{height}"))
    seconds = float(info.get("format", {}).get("duration") or 0)
    checks.extend(_duration_checks(seconds, brief))
    if brief.audio:
        has_track = any(s.get("codec_type") == "audio" for s in streams)
        checks.append(Check("audio", has_track, "has an audio track" if has_track else "no audio track"))
        if has_track:
            loudest = _max_volume(video)
            checks.append(Check("audio_not_silent", loudest > _SILENT_DB, f"loudest point {loudest:g} dB"))
    checks.extend(_caption_checks(folder, seconds, brief))
    return Grade(checks)
