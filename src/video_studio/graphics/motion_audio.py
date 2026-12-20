"""Bind compiled motion graphics and authorized audio to the canonical Timeline.

The public API/agent must never supply filesystem paths. The job worker stages
and verifies immutable asset bytes, probes their durations, and passes server-
created Asset objects into this adapter. No IO, rendering or authorization is
performed here; the returned Timeline is for the existing video renderer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, SceneSpec
from video_studio.timeline import Asset, AudioClip, Timeline, VisualClip

MAX_AUDIO_TRACKS = 8
MAX_FRAMES = int(MAX_DURATION_S * MAX_FPS)
AssetId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
Digest = Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")]
Frame = Annotated[int, Field(strict=True, ge=0, le=MAX_FRAMES)]
_SAFE_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", re.ASCII)


class AudioCue(BaseModel):
    """Play from the beginning of a pinned audio asset over [start, end) frames."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    asset_id: AssetId
    asset_sha256: Digest
    start_frame: Frame = 0
    end_frame: Frame
    gain_db: float = Field(default=0, strict=True, ge=-60, le=12)

    @model_validator(mode="after")
    def _interval(self) -> AudioCue:
        if self.end_frame <= self.start_frame:
            raise ValueError("audio interval must contain at least one frame")
        return self


@dataclass(frozen=True)
class StagedAudio:
    """Trusted metadata from the worker's verified, private asset snapshot."""

    asset: Asset
    duration_ms: int


def _asset(asset: Asset, kind: str) -> Asset:
    """Validate metadata shape, not the bytes or the worker's authorization."""
    if asset.kind != kind:
        raise ValueError(f"expected a staged {kind} asset")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", asset.id, re.IGNORECASE | re.ASCII):
        raise ValueError("invalid staged asset id")
    if not re.fullmatch(r"[a-f0-9]{64}", asset.sha256):
        raise ValueError("staged asset requires a lowercase SHA-256 digest")
    if not _SAFE_PATH.fullmatch(asset.path) or any(part in {".", ".."} for part in asset.path.split("/")):
        raise ValueError("staged asset requires a canonical relative path")
    return asset.model_copy(deep=True)


def _frame_ms(frame: int, fps: int) -> int:
    # Match the existing renderer's inverse round(ms * fps / 1000).
    return round(frame * 1000 / fps)


def build_motion_timeline(
    scene: SceneSpec,
    motion: Asset,
    cues: Sequence[AudioCue] = (),
    *,
    resolved_audio: Mapping[str, StagedAudio] | None = None,
) -> Timeline:
    """Adapt one already-rendered opaque motion clip and optional audio tracks.

    The motion asset must be the verified output of this scene (same dimensions,
    fps and exact frame count). All assets must live in the private job snapshot.
    Audio starts at source time zero; source offsets, transitions between clips,
    gain limiting and embedded footage audio are outside this initial adapter.
    The existing renderer supplies AAC (including silence when there are no cues).
    """
    if scene.transparent:
        raise ValueError("the canonical H.264 video renderer requires opaque motion")
    if scene.width < 240 or scene.height < 240 or scene.fps < 12:
        raise ValueError("canonical video requires at least 240x240 and 12 fps")
    duration_ms = _frame_ms(scene.frame_count, scene.fps)
    visual = _asset(motion, "video")
    picture = Timeline(
        width=scene.width,
        height=scene.height,
        fps=scene.fps,
        duration_ms=duration_ms,
        assets=[visual],
        items=[VisualClip(asset_id=visual.id, start_ms=0, duration_ms=duration_ms, motion="none")],
    )
    return attach_motion_audio(picture, cues, resolved_audio=resolved_audio)


def attach_motion_audio(
    picture: Timeline,
    cues: Sequence[AudioCue],
    *,
    resolved_audio: Mapping[str, StagedAudio] | None,
) -> Timeline:
    """Bind staged cues to a verified picture timeline, preserving cuts and captions."""
    if picture.audio() or any(asset.kind == "audio" for asset in picture.assets):
        raise ValueError("creative audio must use staged cues")
    if len(cues) > MAX_AUDIO_TRACKS:
        raise ValueError("too many audio tracks")
    frames = round(picture.duration_ms * picture.fps / 1000)
    picture_ids = {asset.id for asset in picture.assets}
    expected: dict[str, str] = {}
    for cue in cues:
        if not isinstance(cue, AudioCue):
            raise ValueError("audio cues must be validated AudioCue models")
        if cue.end_frame > frames:
            raise ValueError("audio interval ends after the motion")
        if cue.asset_id in picture_ids:
            raise ValueError("audio asset id conflicts with motion asset")
        prior = expected.setdefault(cue.asset_id, cue.asset_sha256)
        if prior != cue.asset_sha256:
            raise ValueError("conflicting digests for one audio asset")
    supplied = {} if resolved_audio is None else resolved_audio
    if set(supplied) != set(expected):
        raise ValueError("staged audio must match referenced asset ids exactly")

    assets = list(picture.assets)
    paths = {asset.path for asset in assets}
    for asset_id, digest in expected.items():
        entry = supplied[asset_id]
        audio = _asset(entry.asset, "audio")
        if audio.id != asset_id or audio.sha256 != digest:
            raise ValueError("staged audio id or digest mismatch")
        if type(entry.duration_ms) is not int or entry.duration_ms <= 0:
            raise ValueError("staged audio requires a positive measured duration")
        if audio.path in paths:
            raise ValueError("different staged assets cannot share a path")
        paths.add(audio.path)
        assets.append(audio)

    items = list(picture.items)
    for cue in cues:
        start_ms = _frame_ms(cue.start_frame, picture.fps)
        end_ms = _frame_ms(cue.end_frame, picture.fps)
        # Round both endpoints, not duration independently: adjacent clips meet.
        length = end_ms - start_ms
        if length > supplied[cue.asset_id].duration_ms:
            raise ValueError("audio source is shorter than its requested interval")
        items.append(AudioClip(asset_id=cue.asset_id, start_ms=start_ms, duration_ms=length, gain_db=cue.gain_db))
    return picture.model_copy(update={"assets": assets, "items": items}, deep=True)
