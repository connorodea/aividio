"""Assemble a flat composition from immutable, local video snapshots supplied by the caller."""

from __future__ import annotations

import math
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from video_studio.caption_pipeline import _source_input
from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence
from video_studio.ingest import FAMILY_DEMUXERS, UploadRejected, ffprobe, stream_duration_ms
from video_studio.render import BT709, BT709_OUT, RenderError, _ffmpeg, _run_with_progress, _threads
from video_studio.studio.sources import Source

FPS = 30
SAMPLE_RATE = 48_000
MAX_FRAMES = 7200  # Upper bound supported by verify_video_cadence.


class CompositionClip(BaseModel):
    """A full source on the script layer. The exported reference is independent of storage paths."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    asset_id: UUID
    mute: bool = False


class CompositionPlan(BaseModel):
    """Replayable script-layer graph. Version 1 fits video inside the canvas on black at 30 fps."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    version: Literal["1"] = "1"
    width: int = Field(default=1920, ge=16, le=4096, multiple_of=2, strict=True)
    height: int = Field(default=1080, ge=16, le=4096, multiple_of=2, strict=True)
    clips: tuple[CompositionClip, ...] = Field(min_length=1, max_length=64)


def composition_frame_at(duration_ms: int) -> int:
    """The output frame at a cumulative source boundary on the composition clock."""
    return (duration_ms * FPS + 500) // 1000


def _remaining(deadline: float) -> int:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RenderError("composition render timed out")
    return math.ceil(left)


def _piece_command(plan: CompositionPlan, source: Source, frames: int, muted: bool, dest: Path) -> list[str]:
    # Fit by display aspect ratio, including anamorphic sources, and reserve an even chroma grid.
    width = f"'max(2,min({plan.width},2*trunc({plan.height}*dar/2)))'"
    height = f"'max(2,min({plan.height},2*trunc({plan.width}/dar/2)))'"
    video = (
        f"[0:V:0]fps={FPS}:start_time=0:eof_action=pass,tpad=stop_mode=clone:stop=1,"
        f"trim=end_frame={frames},setpts=N/({FPS}*TB),scale={width}:{height},setsar=1,"
        f"pad={plan.width}:{plan.height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,{BT709}[v]"
    )
    audio = (
        "anullsrc=r=48000:cl=stereo"
        if muted or not source.has_audio
        else ("[0:a:0]aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,apad")
    )
    graph = f"{video};{audio},atrim=end_sample={frames * (SAMPLE_RATE // FPS)},asetpts=N/SR/TB[a]"
    local_options = ["-enable_drefs", "0", "-use_absolute_path", "0"] if source.container == "mov" else []
    return [
        _ffmpeg(), "-v", "error", "-nostdin", "-xerror", "-err_detect", "explode",
        "-threads", "1", "-max_pixels", str(4096**2), *local_options,
        *_source_input(source.path.resolve(), source.container, source.duration_ms / 1000),
        "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-map_metadata", "-1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-bf", "0", *BT709_OUT,
        "-video_track_timescale", str(SAMPLE_RATE), "-c:a", "pcm_s16le", *_threads(), str(dest),
    ]  # fmt: skip


def render_composition(
    plan: CompositionPlan,
    sources: Mapping[UUID, Source],
    output: Path,
    *,
    timeout_s: int = 900,
    progress: Callable[[float], None] = lambda _fraction: None,
) -> dict:
    """Encode and verify an MP4, then atomically replace output. The caller owns source validation and tenancy.

    Sources must be immutable throughout the call and have accurate stream metadata. Repeated references are
    preserved. A muted ordinary clip mutes the whole script layer. The progress callback may raise to cancel.
    Use a distinct output per worker attempt; project publication belongs to the owning transaction.
    """
    if type(timeout_s) is not int or not 1 <= timeout_s <= 3600:
        raise RenderError("composition timeout must be between 1 and 3600 seconds")
    deadline = time.monotonic() + timeout_s
    pieces: list[tuple[UUID, int]] = []
    total_ms = total_frames = 0
    for clip in plan.clips:
        source = sources.get(clip.asset_id)
        if source is None or not source.has_video or source.container not in FAMILY_DEMUXERS.values():
            raise RenderError("composition needs a validated local video for every clip")
        if not source.path.is_file() or source.path.resolve() == output.resolve():
            raise RenderError("composition source is missing or overlaps the output")
        if type(source.duration_ms) is not int or source.duration_ms <= 0:
            raise RenderError("composition source has no duration")
        total_ms += source.duration_ms
        end_frame = composition_frame_at(total_ms)
        if end_frame <= total_frames or end_frame > MAX_FRAMES:
            raise RenderError("each clip must cover a frame and the composition must fit within four minutes")
        pieces.append((clip.asset_id, end_frame - total_frames))
        total_frames = end_frame

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".composition-", dir=output.parent) as workspace:
        directory = Path(workspace)
        normalized: dict[tuple[UUID, int], Path] = {}
        muted = any(clip.mute for clip in plan.clips)
        done = 0
        for asset_id, frames in pieces:
            key = (asset_id, frames)
            if key not in normalized:
                dest = directory / f"clip-{len(normalized)}.mov"
                _run_with_progress(
                    _piece_command(plan, sources[asset_id], frames, muted, dest),
                    _remaining(deadline),
                    frames / FPS,
                    lambda fraction, done=done, frames=frames: progress(
                        0.85 * (done + frames * fraction) / total_frames
                    ),
                )
                normalized[key] = dest
            done += frames
            progress(0.85 * done / total_frames)

        listing = directory / "clips.txt"
        listing.write_text("".join(f"file '{normalized[key].name}'\n" for key in pieces), encoding="ascii")
        candidate = directory / "composition.mp4"
        cmd = [
            _ffmpeg(), "-v", "error", "-nostdin", "-xerror", "-protocol_whitelist", "file",
            "-f", "concat", "-safe", "1", "-i", str(listing), "-map", "0:v:0", "-map", "0:a:0",
            "-map_metadata", "-1", "-c:v", "copy", "-video_track_timescale", str(SAMPLE_RATE),
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", *_threads(), str(candidate),
        ]  # fmt: skip
        _run_with_progress(cmd, _remaining(deadline), total_frames / FPS, lambda f: progress(0.85 + 0.10 * f))
        try:
            verify_video_cadence(candidate, total_frames, FPS, timeout_s=_remaining(deadline))
            info = ffprobe(candidate, timeout=_remaining(deadline), demuxer="mov")
        except (FrameClockError, UploadRejected) as exc:
            raise RenderError("the composed video failed verification") from exc
        video, audio = info["streams"]
        expected_ms = round(1000 * total_frames / FPS)
        if (
            (video["codec_name"], video["width"], video["height"]) != ("h264", plan.width, plan.height)
            or audio["codec_name"] != "aac"
            or int(audio["sample_rate"]) != SAMPLE_RATE
            or audio["channels"] != 2
            or abs((stream_duration_ms(audio) or 0) - expected_ms) > 22  # One AAC frame at 48 kHz.
        ):
            raise RenderError("the composed picture or sound does not match the plan")
        summary = {
            "duration_ms": expected_ms,
            "size_bytes": candidate.stat().st_size,
            "width": plan.width,
            "height": plan.height,
            "has_video": True,
            "has_audio": True,
        }
        progress(1.0)
        _remaining(deadline)
        candidate.replace(output)
    return summary
