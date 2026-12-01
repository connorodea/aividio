"""Run the user's ClipsMachine installation as a local Studio repurposing engine."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from video_studio import ingest
from video_studio.clips import parse_srt
from video_studio.production.files import publish_project


def _command() -> str:
    adjacent = Path(sys.executable).with_name("clipsmachine.exe" if os.name == "nt" else "clipsmachine")
    if adjacent.is_file() and os.access(adjacent, os.X_OK):
        return str(adjacent)
    installed = shutil.which("clipsmachine")
    if not installed:
        raise ValueError("Install ClippingPro's clipsmachine package in the Studio environment or on PATH.")
    return installed


def _source(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        return value
    local = Path(value).expanduser()
    if local.is_file():
        return str(local.resolve())
    raise ValueError("ClippingPro requires a local video file or an HTTP(S) video URL.")


def _caption_window(movie: Path, maximum: int) -> tuple[int, int]:
    """Return the intersection of the visible and audible tracks on the playback clock."""
    if ingest.sniff(movie) != "isobmff":
        raise ValueError(f"Expected MP4 video for {movie.name}.")
    probe = ingest.ffprobe(movie, demuxer="mov")
    info = ingest.validate_probe(probe, maximum + 1, "isobmff")
    if (info.width, info.height, info.rotation, info.video_codec, info.audio_codec) != (1080, 1920, 0, "h264", "aac"):
        raise ValueError(f"Expected a 1080×1920 H.264 clip with AAC audio in {movie.name}.")
    picture = next(
        t
        for t in probe["streams"]
        if t.get("codec_type") == "video" and not t.get("disposition", {}).get("attached_pic")
    )
    audio = next(t for t in probe["streams"] if t.get("codec_type") == "audio")
    picture_ms = ingest.stream_duration_ms(picture)
    audio_ms = ingest.stream_duration_ms(audio)
    if not picture_ms or picture_ms <= 0 or not audio_ms or audio_ms <= 0:
        raise ValueError(f"Missing video or audio duration in {movie.name}.")
    frame_ms = round(1000 / info.fps)
    if picture_ms > maximum * 1000 + frame_ms:
        raise ValueError(f"ClippingPro exceeded the maximum clip duration in {movie.name}.")
    origin = float(probe["format"].get("start_time", 0))
    picture_start = round(1000 * (float(picture.get("start_time", 0)) - origin))
    audio_start = round(1000 * (float(audio.get("start_time", 0)) - origin))
    sample_rate = int(audio.get("sample_rate", 0))
    audio_pad = max(frame_ms, round(1024000 / sample_rate)) if sample_rate > 0 else frame_ms
    return (
        max(0, picture_start - frame_ms, audio_start - audio_pad),
        min(picture_start + picture_ms + frame_ms, audio_start + audio_ms + audio_pad),
    )


def _collect(work: Path, result: Path, count: int, maximum: int) -> str:
    movies = sorted(work.glob("*/clips/*.mp4"))
    if not movies or len(movies) > count:
        raise ValueError("ClippingPro returned an unexpected number of clips.")
    project = movies[0].parent.parent
    (result / "clips").mkdir(parents=True)
    (result / "subtitles").mkdir()
    for movie in movies:
        if movie.parent.parent != project or not movie.resolve().is_relative_to(work):
            raise ValueError("ClippingPro returned clips from outside the source project.")
        subtitle = project / "subtitles" / movie.with_suffix(".srt").name
        if not subtitle.is_file() or not subtitle.resolve().is_relative_to(work):
            raise ValueError(f"ClippingPro did not return captions for {movie.name}.")
        if movie.is_symlink() or subtitle.is_symlink():
            raise ValueError(f"Expected a local MP4 and SRT pair for {movie.name}.")
        first_ms, last_ms = _caption_window(movie, maximum)
        cues = parse_srt(subtitle.read_text(encoding="utf-8-sig"))
        if not cues or any(not c.text.strip() or not first_ms <= c.start_ms < c.end_ms <= last_ms for c in cues):
            raise ValueError(f"ClippingPro returned missing or out-of-range captions in {subtitle.name}.")
        if any(left.end_ms > right.start_ms for left, right in zip(cues, cues[1:], strict=False)):
            raise ValueError(f"ClippingPro returned overlapping captions in {subtitle.name}.")
        movie.rename(result / "clips" / movie.name)
        subtitle.rename(result / "subtitles" / subtitle.name)
    return project.name


def repurpose(source: str, out: Path, count: int, minimum: int, maximum: int, model: str, picker: str) -> Path:
    """Publish the verified MP4 and SRT pairs together, without replacing a previous run."""
    if not 1 <= count <= 20 or not 0 < minimum < maximum:
        raise ValueError("Use a clip count from 1 to 20 and positive durations with --min below --max.")
    source = _source(source)
    command = _command()
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".clippingpro-", dir=out) as tmp:
        staging = Path(tmp)
        work = staging / "work"
        subprocess.run(
            [
                command, "--output", str(work), "--num-clips", str(count),
                "--min-duration", str(minimum), "--max-duration", str(maximum),
                "--model", model, "--picker", picker, "--", source,
            ],
            check=True,
        )  # fmt: skip
        result = staging / "result"
        name = _collect(work, result, count, maximum)
        destination = out / name
        try:
            publish_project(result, destination)
        except FileExistsError:
            raise ValueError(
                f"ClippingPro output already exists at {destination}. Choose a new --out folder."
            ) from None
    return destination
