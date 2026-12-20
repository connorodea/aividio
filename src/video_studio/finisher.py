"""Finish a studio render: DaVinci Resolve when it is available, otherwise the ffmpeg video that is already rendered.

The studio render always makes ``output.mp4`` with ffmpeg first, so a job has a finished video whatever happens next.
When ``VS_RESOLVE`` is on, Resolve renders the same timeline (``edit.fcpxml``) to a staging file, which replaces
``output.mp4`` only after it succeeds. Any Resolve failure (not installed, not running, scripting refused, render
failed, timed out) leaves the ffmpeg video in place. The result says which finisher ran, so the job records it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

from video_studio.config import Settings
from video_studio.resolve_finish import Preset, ResolveUnavailableError, finish_with_resolve

log = logging.getLogger(__name__)

FINISHER_FFMPEG = "ffmpeg"
FINISHER_RESOLVE = "resolve"


def finish_render(
    settings: Settings,
    job_dir: Path,
    timeline_file: Path,
    out_path: Path,
    *,
    check: Callable[[Path], dict[str, Any] | None] | None = None,
    preset: Preset | None = None,
) -> dict[str, Any]:
    """Make ``out_path`` the finished video if Resolve can, and say which finisher ran.

    ``check`` looks at the Resolve render before it replaces the ffmpeg video. It returns extra facts for the result
    (for example the measured duration) or raises when the file is not what was asked for; a raise falls back.

    Returns ``{"finisher": "resolve" | "ffmpeg", "finisher_reason": str | None, ...check facts}``. On ``"ffmpeg"`` the
    file at ``out_path`` is the ffmpeg render, untouched.

    ``preset`` is the frame size and format Resolve renders at; pass the size of the ffmpeg video so both match.
    """
    if not settings.resolve_enabled:
        return {"finisher": FINISHER_FFMPEG, "finisher_reason": "DaVinci Resolve is turned off"}

    staged = out_path.with_name(f"{out_path.stem}.resolve.mp4")
    reason: str
    try:
        if preset is None:
            finish_with_resolve(job_dir, timeline_file, staged)
        else:
            finish_with_resolve(job_dir, timeline_file, staged, preset=preset)
    except ResolveUnavailableError as exc:
        log.info("DaVinci Resolve is not available; finishing with ffmpeg: %s", exc)
        reason = "DaVinci Resolve is not available on this computer"
    except Exception as exc:  # any Resolve failure: the ffmpeg video is already a finished video
        log.warning("DaVinci Resolve could not finish the video; keeping the ffmpeg video: %s", exc, exc_info=True)
        reason = "DaVinci Resolve could not finish the video, so the ffmpeg video is kept"
    else:
        if not (staged.is_file() and staged.stat().st_size > 0):
            reason = "DaVinci Resolve made no video, so the ffmpeg video is kept"
        else:
            try:
                facts = check(staged) if check is not None else None
            except Exception as exc:
                log.warning("DaVinci Resolve output failed the check; keeping the ffmpeg video: %s", exc)
                reason = "DaVinci Resolve's video did not match the cut, so the ffmpeg video is kept"
            else:
                os.replace(staged, out_path)
                return {"finisher": FINISHER_RESOLVE, "finisher_reason": None, **(facts or {})}
    staged.unlink(missing_ok=True)
    return {"finisher": FINISHER_FFMPEG, "finisher_reason": reason}


# Studio uses three minutes as the upper bound for short videos.
FULL_LENGTH_MS = 180_000


def _master_timeout(settings: Settings, duration_ms: int) -> int:
    """Allow for a full native export and slower media volumes. An explicit site limit always wins."""
    if "render_timeout_s" in settings.model_fields_set:
        return settings.render_timeout_s
    return max(settings.render_timeout_s, 480 + 12 * ((duration_ms + 999) // 1000))


def finish_master(settings: Settings, out_path: Path, duration_ms: int) -> dict[str, Any]:
    """Finish a composed full-length master, preserving the approved sound and subtitle tracks."""
    from video_studio.resolve_finish import RESOLVE_EXECUTABLE, RESOLVE_PYTHON
    from video_studio.resolve_worker_lock import resolve_worker_lock

    def fallback(reason: str) -> dict[str, Any]:
        return {"finisher": FINISHER_FFMPEG, "finisher_reason": reason}

    if settings.resolve_enabled is False:
        return fallback("DaVinci Resolve is turned off")
    if duration_ms <= FULL_LENGTH_MS:
        return fallback("The video uses the short-form renderer")
    if not (RESOLVE_EXECUTABLE.is_file() and RESOLVE_PYTHON.is_file()):
        return fallback("DaVinci Resolve is not available on this computer")
    out = out_path.resolve()
    try:
        timeout = _master_timeout(settings, duration_ms)
        with resolve_worker_lock(out.with_suffix(".finish.lock"), timeout=timeout):
            return _finish_master(out, timeout)
    except Exception as exc:
        log.warning("Full-length Resolve finish failed for %s: %s", out.name, exc)
        return fallback("DaVinci Resolve could not verify a full-length render, so the composed video is kept")


def _verify_decoded_picture(path: Path, stream: dict, rate: Fraction, frames: int, timeout: int) -> None:
    """Decode the whole video and check each presentation time against the approved frame clock."""
    if stream["codec_name"] != "h264" or stream.get("pix_fmt") != "yuv420p":
        raise ValueError("finished master must use H.264 with yuv420p pixels")
    decoded = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-err_detect",
            "explode",
            "-select_streams",
            "v:0",
            "-show_frames",
            "-show_entries",
            "frame=pts",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=timeout,
    )
    if decoded.stderr:
        raise ValueError("finished master contains a video decode error")
    actual = json.loads(decoded.stdout)["frames"]
    if len(actual) != frames:
        raise ValueError("finished master lost decoded video frames")
    ticks_per_frame = 1 / (Fraction(stream["time_base"]) * rate)
    for index, frame in enumerate(actual):
        if abs(int(frame["pts"]) - index * ticks_per_frame) > Fraction(1, 2):
            raise ValueError("finished master does not follow the approved frame clock")


def _finish_master(out: Path, timeout: int) -> dict[str, Any]:
    from video_studio.edit_ops import Edl, Segment
    from video_studio.render import _ffmpeg, probe
    from video_studio.studio.timeline_export import ExportSource, to_fcpxml

    def digest(path: Path) -> str:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def picture(info: dict) -> tuple[int, int, Fraction, int]:
        (video,) = (v for v in info["streams"] if v["codec_type"] == "video")
        return video["width"], video["height"], Fraction(video["avg_frame_rate"]), int(video["nb_frames"])

    receipt = out.with_suffix(".finisher.json")
    before = digest(out)
    if receipt.is_file():
        try:
            prior = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prior = None
        if (
            isinstance(prior, dict)
            and prior.get("verification_version") == 1
            and prior.get("finisher") == FINISHER_RESOLVE
            and prior.get("sha256") == before
            and prior.get("finisher_reason") is None
            and isinstance(prior.get("resolve_project"), str)
        ):
            return {"finisher": FINISHER_RESOLVE, "finisher_reason": None, "resolve_project": prior["resolve_project"]}

    original = probe(out)
    width, height, rate, frames = picture(original)
    duration = round(1000 * frames / rate)
    has_audio = any(s["codec_type"] == "audio" for s in original["streams"])
    with tempfile.TemporaryDirectory(dir=out.parent, prefix="studio-finish-") as directory:
        job = Path(directory)
        media = job / "master.mp4"
        try:
            os.link(out, media)
        except OSError:
            shutil.copyfile(out, media)
        xml = job / "master.fcpxml"
        source = ExportSource(media.name, str(media), duration, width, height, float(rate), has_audio)
        cut = Edl(duration, (Segment(0, duration, 0),), ())
        xml.write_text(to_fcpxml(cut, source, (), name="Studio master"), encoding="utf-8")
        stage = job / "native.mp4"
        try:
            result = finish_with_resolve(
                job,
                xml,
                stage,
                Preset(width, height, "mp4", "H264", float(rate)),
                timeout_s=timeout,
                startup_timeout_s=min(480, timeout),
                private=True,
            )
        except Exception:
            # The temporary project is removed on exit. Retain its final diagnostics for the job owner.
            for diagnostic in job.glob("resolve/finish-*/resolve.log"):
                with diagnostic.open("rb") as src:
                    src.seek(max(0, diagnostic.stat().st_size - 65536))
                    out.with_suffix(".resolve.log").write_bytes(src.read())
            raise
        if picture(probe(stage)) != (width, height, rate, frames):
            raise ValueError("native picture size, frame rate or frame count changed")

        # Missing media and a bad color transform can both produce a full-length, decodable video.
        # Compare decoded samples from the composed and native pictures before committing the master.
        for position in (0.15, 0.5, 0.85):
            seek = f"{(frames - 1) * position / float(rate):.6f}"
            samples = []
            for path in (media, stage):
                sample = subprocess.run(
                    [
                        _ffmpeg(),
                        "-nostdin",
                        "-v",
                        "error",
                        "-ss",
                        seek,
                        "-i",
                        str(path),
                        "-map",
                        "0:v:0",
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=64:36:flags=area",
                        "-pix_fmt",
                        "rgb24",
                        "-f",
                        "rawvideo",
                        "-",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                ).stdout
                if len(sample) != 64 * 36 * 3:
                    raise ValueError("could not decode a master picture sample")
                samples.append(sample)
            differences = sum(abs(x - y) for x, y in zip(*samples, strict=True))
            if differences / len(samples[0]) > 14:
                raise ValueError("native picture differs from the approved composition")

        # Resolve does not round-trip soft captions and can change the approved mix.
        final = job / "finished.mp4"
        buffered = None
        if importlib.util.find_spec("av") is not None:
            buffered = subprocess.run(
                [sys.executable, "-m", "video_studio.master_mux", str(stage), str(media), str(final)],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        if buffered is None or buffered.returncode != 0:
            subprocess.run(
                [
                    _ffmpeg(),
                    "-y",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(stage),
                    "-i",
                    str(media),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a?",
                    "-map",
                    "1:s?",
                    "-map_metadata",
                    "1",
                    "-map_chapters",
                    "1",
                    "-c",
                    "copy",
                    "-write_tmcd",
                    "0",
                    "-flush_packets",
                    "0",
                    "-movflags",
                    "+faststart",
                    str(final),
                ],
                check=True,
                capture_output=True,
                timeout=timeout,
            )
        verified = probe(final)

        def tracks(info: dict) -> list[tuple]:
            return [
                (v["codec_type"], v["codec_name"], v.get("nb_frames"))
                for v in info["streams"]
                if v["codec_type"] in {"audio", "subtitle"}
            ]

        if picture(verified) != (width, height, rate, frames) or tracks(verified) != tracks(original):
            raise ValueError("finished master differs from the approved track layout")
        final_video = next(v for v in verified["streams"] if v["codec_type"] == "video")
        _verify_decoded_picture(final, final_video, rate, frames, timeout)
        facts = {"finisher": FINISHER_RESOLVE, "finisher_reason": None, "resolve_project": result.project_name}
        record = job / "receipt.json"
        record.write_text(
            json.dumps({**facts, "sha256": digest(final), "verification_version": 1}, indent=2), encoding="utf-8"
        )
        # A restart between these operations retries from the intact input.
        record.replace(receipt)
        final.replace(out)
        return facts
