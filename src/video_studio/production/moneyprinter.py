"""Import one MoneyPrinterTurbo task variant into Studio's editable timeline format."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

from video_studio import ingest
from video_studio.clips import parse_srt
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.production.files import publish_project as _publish_project
from video_studio.render import render, verify_output
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip


def _load_track(file: Path, kind: str):
    if kind == "video":
        if ingest.sniff(file) != "isobmff":
            raise ValueError(f"{file.name} must contain MP4 video")
        demuxer, codecs = "mov", ingest.VIDEO_CODECS
    else:
        if ingest.sniff_audio(file) != "mp3":
            raise ValueError(f"{file.name} must contain MP3 audio")
        demuxer, codecs = "mp3", {"mp3"}
    info = ingest.ffprobe(file, demuxer=demuxer)
    streams = [
        s
        for s in info.get("streams", [])
        if s["codec_type"] == kind and not s.get("disposition", {}).get("attached_pic")
    ]
    if len(streams) != 1:
        raise ValueError(f"{file.name} must contain one {kind} track")
    stream = streams[0]
    if stream.get("codec_name") not in codecs:
        raise ValueError(f"{file.name} has an unsupported {kind} codec")
    try:
        length = round(Fraction(stream["duration"]) * 1000)
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{file.name} has no valid {kind} track duration") from exc
    if length <= 0:
        raise ValueError(f"{file.name} has an empty {kind} track")
    return stream, length


def _decoded_audio_ms(path: Path, picture_ms: int, frame_ms: Fraction) -> int:
    """Count decoded narration time after MP3 priming and padding. Stop once an overrun is certain."""
    limit_s = float((picture_ms + 2 * frame_ms) / 1000)
    timeout = max(30, min(900, round(limit_s)))
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1",
        "-stats_period", "3600", "-progress", "pipe:1",
        "-protocol_whitelist", "file", "-f", "mp3", "-i", str(path),
        "-map", "0:a:0", "-af", "asetpts=N/SR/TB", "-t", f"{limit_s:.6f}", "-f", "null", "-",
    ]  # fmt: skip
    try:
        result = run_bounded(cmd, timeout=timeout)
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
        raise ValueError("MoneyPrinterTurbo narration could not be decoded") from exc
    if result.returncode:
        raise ValueError("MoneyPrinterTurbo narration could not be decoded")
    for line in reversed(result.stdout.splitlines()):
        key, _, elapsed = line.partition(b"=")
        if key == b"out_time_us" and elapsed.isdigit():
            return round(Fraction(int(elapsed), 1000))
    raise ValueError("MoneyPrinterTurbo narration has no decoded duration")


def _asset(file: Path, kind: str, asset_id: str):
    with file.open("rb") as src:
        sha = hashlib.file_digest(src, "sha256").hexdigest()
    return Asset(
        id=asset_id,
        kind=kind,
        path=file.name,
        sha256=sha,
        provenance=Provenance(source="MoneyPrinterTurbo task", license="Operator-supplied, rights unverified"),
    )


def import_task(source: Path, destination: Path, variant: int, render_video: bool) -> Timeline:
    if variant < 1:
        raise ValueError("The MoneyPrinterTurbo variant must be a positive integer")
    if os.path.lexists(destination):
        raise ValueError(f"Choose a new output folder: {destination}")
    picture_name = f"combined-{variant}.mp4"
    names = (picture_name, "audio.mp3", "subtitle.srt")
    for name in names:
        path = source / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing regular MoneyPrinterTurbo task file: {name}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".studio-mpt-") as temp:
        staging = Path(temp) / "project"
        staging.mkdir()
        for name in names:
            shutil.copyfile(source / name, staging / name)
        picture, audio, srt = (staging / name for name in names)
        video_stream, duration = _load_track(picture, "video")
        _load_track(audio, "audio")
        try:
            fps = Fraction(video_stream["avg_frame_rate"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise ValueError("Invalid MoneyPrinterTurbo picture frame rate") from exc
        if fps.denominator != 1 or not 12 <= fps <= 60:
            raise ValueError("Studio requires a whole-number frame rate from 12 to 60 fps")
        frame_ms = 1000 / fps
        audio_duration = _decoded_audio_ms(audio, duration, frame_ms)
        if audio_duration <= 0 or abs(audio_duration - duration) > frame_ms:
            raise ValueError("Combined picture and decoded narration differ by more than one frame")
        cues = parse_srt(srt.read_text(encoding="utf-8-sig"))
        if not cues:
            raise ValueError("MoneyPrinterTurbo subtitle.srt contains no timed cues")
        items = [
            VisualClip(asset_id="picture", start_ms=0, duration_ms=duration, motion="none"),
            AudioClip(asset_id="narration", start_ms=0, duration_ms=min(audio_duration, duration)),
        ]
        last_end = 0
        for number, cue in enumerate(cues, 1):
            if cue.start_ms < last_end or not cue.start_ms < cue.end_ms <= duration:
                raise ValueError(f"Subtitle cue {number} overlaps or is outside the picture timeline")
            items.append(Caption(text=cue.text, start_ms=cue.start_ms, duration_ms=cue.end_ms - cue.start_ms))
            last_end = cue.end_ms
        timeline = Timeline(
            width=video_stream["width"],
            height=video_stream["height"],
            fps=int(fps),
            duration_ms=duration,
            assets=[_asset(picture, "video", "picture"), _asset(audio, "audio", "narration")],
            items=items,
        )
        (staging / "timeline.json").write_text(timeline.model_dump_json(indent=2) + "\n", encoding="utf-8")
        if render_video:
            output = staging / "output.mp4"
            render(timeline, staging, Path(temp) / "render", output)
            verify_output(output, timeline)
        try:
            _publish_project(staging, destination)
        except FileExistsError:
            raise ValueError(f"Choose a new output folder: {destination}") from None
    return timeline


def _run(args):
    try:
        timeline = import_task(args.task_dir, args.output_dir, args.variant, args.render)
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"MoneyPrinterTurbo import failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "timeline": str(args.output_dir / "timeline.json"),
                "duration_ms": timeline.duration_ms,
                "captions": len(timeline.captions()),
                "rendered": args.render,
            }
        )
    )
    return 0


def register(group):
    command = group.add_parser("import-mpt", help="Import a MoneyPrinterTurbo picture, narration and timed subtitles")
    command.add_argument("task_dir", type=Path, help="MoneyPrinterTurbo task folder")
    command.add_argument("output_dir", type=Path, help="New folder for the editable Studio project")
    command.add_argument("--variant", type=int, default=1, help="Combined video number, starting at 1")
    command.add_argument("--render", action="store_true", help="Render and verify the imported timeline as output.mp4")
    command.set_defaults(func=_run)
