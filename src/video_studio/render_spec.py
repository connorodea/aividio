"""Public declarative multi-track render specification (schema_version: "1").

Adapts the existing canonical ``Timeline`` (``video_studio.timeline``) and
``CreativeSpec`` (``video_studio.graphics.creative_spec``) contracts instead of
duplicating their schemas, enums, or validation rules.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.asset_library import VIDEO_SUFFIXES, library_dir
from video_studio.caption_styles import catalog as caption_style_catalog
from video_studio.caption_styles import is_known_style
from video_studio.config import Settings, get_settings
from video_studio.db import Tenant, TenantDestination, Upload, UploadStatus, utcnow
from video_studio.graphics.creative_spec import (
    MAX_LAYERS,
    Color,
    CreativeSpec,
    Identifier,
    Layer,
    Sha256,
    compile_scene,
    image_refs,
)
from video_studio.ingest import IMAGE_EXTENSIONS, is_audio, upload_kind
from video_studio.quotas import RESOLUTION_SHORT_SIDES, charge, normalize_resolution
from video_studio.render_filters import ClipFilterSpec
from video_studio.render_transforms import (
    AnchorName,
    CropSpec,
    LumaGradient,
    LumaMatteSpec,
    LumaShape,
    OverlayTransitionSpec,
    OverlayTransitionType,
    ShapeKind,
    TransformSpec,
)
from video_studio.timeline import (
    VERTICAL_CANVAS,
    CanvasDimension,
    CaptionPreset,
    CaptionStyle,
    CaptionWord,
    Motion,
    Xfade,
)
from video_studio.usage import current_usage, plan_for

SCHEMA_VERSION: Literal["1"] = "1"
SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"1", "2"})
SchemaVersion = Literal["1", "2"]
MAX_RENDER_SPEC_BYTES = 256 * 1024
MAX_TRACKS = 16
MAX_CLIPS_PER_TRACK = 128
MAX_TOTAL_CLIPS = 256
MAX_TRANSITIONS = 64
MAX_DURATION_MS = 1_800_000
MAX_FILTERS_PER_CLIP = 16

RenderOutputFormat = Literal["mp4", "mov", "webm"]
TrackKind = Literal["video", "image", "audio", "caption", "text", "motion", "shape", "luma"]
FitMode = Literal["cover", "contain", "fill"]

_SAFE_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FREE_PROVIDERS = frozenset({"local", "procedural", "espeak", "kokoro", "pexels", "pixabay", "effects_pack"})

__all__ = [
    "AnchorName",
    "ClipFilterSpec",
    "CropSpec",
    "LumaClipSpec",
    "LumaGradient",
    "LumaMatteSpec",
    "LumaShape",
    "OverlayTransitionSpec",
    "OverlayTransitionType",
    "ProviderRef",
    "RenderSpec",
    "ShapeClipSpec",
    "ShapeKind",
    "TransformSpec",
]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ProviderRef(_StrictModel):
    """Declarative media/audio provider reference used for cost estimation and inline materialization."""

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    kind: Literal["tts", "image", "video", "music"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=128)
    prompt: str | None = Field(default=None, min_length=1, max_length=1000)
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    params: dict[str, Any] = Field(default_factory=dict)


class DestinationRef(_StrictModel):
    """Reference to a tenant-owned delivery destination configured via POST /v1/destinations."""

    destination_id: uuid.UUID = Field(description="Tenant destination UUID")
    path: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="Optional destination object key / relative path override",
    )
    metadata: dict[str, str] = Field(default_factory=dict, description="Optional string metadata tags")

    @model_validator(mode="after")
    def _validate_path(self) -> DestinationRef:
        if self.path is not None:
            parts = [seg for seg in self.path.strip().lstrip("/").split("/") if seg]
            if not parts or any(seg in (".", "..") for seg in parts) or "\x00" in self.path:
                raise ValueError("destination path must not contain traversal segments or null bytes")
        return self


class OutputSpec(_StrictModel):
    """Canvas, frame rate, container format and audio output settings."""

    width: CanvasDimension = Field(default=VERTICAL_CANVAS[0], description="Output width in pixels (even, 240..4096)")
    height: CanvasDimension = Field(default=VERTICAL_CANVAS[1], description="Output height in pixels (even, 240..4096)")
    fps: int = Field(default=30, ge=12, le=60, description="Frames per second (12..60)")
    format: RenderOutputFormat = Field(default="mp4", description="Output container format")
    background: Color = Field(default="#000000", description="Canvas background hex color (#RRGGBB or #RRGGBBAA)")
    audio_sample_rate: Literal[44100, 48000] = Field(default=44100, description="Output audio sample rate in Hz")
    audio_channels: Literal[1, 2] = Field(default=2, description="Output audio channel count")
    destinations: list[DestinationRef] = Field(
        default_factory=list,
        max_length=10,
        description="Optional tenant-owned external delivery destinations to push the finished render to",
    )


class _ClipTiming(_StrictModel):
    """Timeline placement (`start_ms`) and source trim window (`in_ms`, `out_ms`)."""

    id: Identifier | None = Field(default=None, description="Optional clip identifier, unique across the spec")
    start_ms: int = Field(ge=0, description="Start position on the output timeline in milliseconds")
    in_ms: int = Field(default=0, ge=0, description="Source in-point offset in milliseconds")
    out_ms: int | None = Field(
        default=None,
        gt=0,
        description="Source out-point in milliseconds; clip duration is out_ms - in_ms",
    )
    duration_ms: int | None = Field(
        default=None,
        gt=0,
        description="Optional explicit clip duration in milliseconds (alternative to out_ms)",
    )

    @model_validator(mode="after")
    def _validate_timing(self) -> _ClipTiming:
        if self.out_ms is None and self.duration_ms is None:
            raise ValueError("set out_ms or duration_ms")
        if self.out_ms is not None:
            if self.out_ms <= self.in_ms:
                raise ValueError("out_ms must be greater than in_ms")
            if self.duration_ms is not None and (self.out_ms - self.in_ms) != self.duration_ms:
                raise ValueError("duration_ms must equal out_ms - in_ms")
        return self

    @property
    def effective_duration_ms(self) -> int:
        if self.out_ms is not None:
            return self.out_ms - self.in_ms
        assert self.duration_ms is not None
        return self.duration_ms

    @property
    def effective_out_ms(self) -> int:
        return self.in_ms + self.effective_duration_ms

    @property
    def end_ms(self) -> int:
        return self.start_ms + self.effective_duration_ms


class VideoClipSpec(_ClipTiming):
    """A video clip from a tenant upload, asset library file, or inline provider."""

    kind: Literal["video"] = "video"
    upload_id: uuid.UUID | None = None
    asset_name: str | None = Field(default=None, min_length=1, max_length=128)
    sha256: Sha256 | None = None
    provider: ProviderRef | None = None
    motion: Motion = "none"
    fit: FitMode = "cover"
    volume_db: float = Field(default=0.0, ge=-60.0, le=24.0)
    muted: bool = False
    opacity: float = Field(default=1.0, gt=0.0, le=1.0)
    transform: TransformSpec | None = None
    filters: list[ClipFilterSpec] = Field(default_factory=list, max_length=MAX_FILTERS_PER_CLIP)
    transition_in: OverlayTransitionSpec | None = None
    transition_out: OverlayTransitionSpec | None = None
    luma_matte: LumaMatteSpec | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> VideoClipSpec:
        sources = sum(x is not None for x in (self.upload_id, self.asset_name, self.provider))
        if sources != 1:
            raise ValueError("set exactly one of upload_id, asset_name, or provider")
        if self.asset_name is not None and not _SAFE_ASSET_NAME.fullmatch(self.asset_name):
            raise ValueError("asset_name must be a safe basename without path separators")
        return self


class ImageClipSpec(_ClipTiming):
    """A still image clip from a tenant upload, deterministic solid color, or inline provider."""

    kind: Literal["image"] = "image"
    upload_id: uuid.UUID | None = None
    solid_color: Color | None = None
    sha256: Sha256 | None = None
    provider: ProviderRef | None = None
    motion: Motion = "none"
    fit: FitMode = "cover"
    opacity: float = Field(default=1.0, gt=0.0, le=1.0)
    transform: TransformSpec | None = None
    filters: list[ClipFilterSpec] = Field(default_factory=list, max_length=MAX_FILTERS_PER_CLIP)
    transition_in: OverlayTransitionSpec | None = None
    transition_out: OverlayTransitionSpec | None = None
    luma_matte: LumaMatteSpec | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> ImageClipSpec:
        sources = sum(x is not None for x in (self.upload_id, self.solid_color, self.provider))
        if sources != 1:
            raise ValueError("set exactly one of upload_id, solid_color, or provider")
        return self


class AudioClipSpec(_ClipTiming):
    """An audio clip from a tenant upload, deterministic tone, silence, or inline provider (TTS/music)."""

    kind: Literal["audio"] = "audio"
    upload_id: uuid.UUID | None = None
    tone_hz: float | None = Field(default=None, ge=20.0, le=20000.0)
    silence: bool = False
    sha256: Sha256 | None = None
    provider: ProviderRef | None = None
    gain_db: float = Field(default=0.0, ge=-60.0, le=24.0)
    fade_in_ms: int = Field(default=0, ge=0)
    fade_out_ms: int = Field(default=0, ge=0)
    speed: float = Field(default=1.0, ge=0.25, le=4.0)

    @model_validator(mode="after")
    def _validate_source(self) -> AudioClipSpec:
        sources = sum(
            (
                self.upload_id is not None,
                self.tone_hz is not None,
                self.silence,
                self.provider is not None,
            )
        )
        if sources != 1:
            raise ValueError("set exactly one of upload_id, tone_hz, silence=true, or provider")
        if self.fade_in_ms + self.fade_out_ms > self.effective_duration_ms:
            raise ValueError("fade_in_ms + fade_out_ms exceeds clip duration")
        return self


class CaptionClipSpec(_ClipTiming):
    """A caption cue adapting ``video_studio.timeline.Caption``."""

    kind: Literal["caption"] = "caption"
    text: str = Field(min_length=1, max_length=200)
    words: list[CaptionWord] | None = None


class TextClipSpec(_ClipTiming):
    """An on-screen text card adapting ``video_studio.timeline.Card``."""

    kind: Literal["text"] = "text"
    text: str = Field(min_length=1, max_length=200)
    role: Literal["text", "disclaimer", "sources"] = "text"
    lines: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=12)
    footer: str = Field(default="", max_length=120)
    style: CaptionStyle | None = None
    opacity: float = Field(default=1.0, gt=0.0, le=1.0)
    transform: TransformSpec | None = None
    filters: list[ClipFilterSpec] = Field(default_factory=list, max_length=MAX_FILTERS_PER_CLIP)
    transition_in: OverlayTransitionSpec | None = None
    transition_out: OverlayTransitionSpec | None = None


class ShapeClipSpec(_ClipTiming):
    """A deterministic vector shape clip (rect, circle, pill, or line) rendered via FFmpeg filter graph."""

    kind: Literal["shape"] = "shape"
    shape: ShapeKind = "rect"
    fill_color: Color = "#FFFFFF"
    stroke_color: Color | None = None
    stroke_width: int = Field(default=0, ge=0, le=64)
    corner_radius: int = Field(default=0, ge=0, le=512)
    width: int | None = Field(default=None, ge=2, le=4096)
    height: int | None = Field(default=None, ge=2, le=4096)
    line_start: tuple[int, int] | None = None
    line_end: tuple[int, int] | None = None
    line_width: int = Field(default=6, ge=1, le=128)
    opacity: float = Field(default=1.0, gt=0.0, le=1.0)
    transform: TransformSpec | None = None
    filters: list[ClipFilterSpec] = Field(default_factory=list, max_length=MAX_FILTERS_PER_CLIP)
    transition_in: OverlayTransitionSpec | None = None
    transition_out: OverlayTransitionSpec | None = None
    luma_matte: LumaMatteSpec | None = None


class LumaClipSpec(_ClipTiming):
    """A standalone luma matte clip targeting a clip by ``target_clip_id`` or the track beneath it."""

    kind: Literal["luma"] = "luma"
    upload_id: uuid.UUID | None = None
    sha256: Sha256 | None = None
    gradient: LumaGradient | None = None
    shape: LumaShape | None = None
    invert: bool = False
    feather_px: int = Field(default=0, ge=0, le=128)
    target_clip_id: Identifier | None = None
    transform: TransformSpec | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> LumaClipSpec:
        sources = sum(x is not None for x in (self.upload_id, self.gradient, self.shape))
        if sources != 1:
            raise ValueError("luma clip requires exactly one of upload_id, gradient, or shape")
        return self


class MotionClipSpec(_ClipTiming):
    """A keyframed motion graphic clip adapting ``video_studio.graphics.creative_spec.CreativeSpec``."""

    kind: Literal["motion"] = "motion"
    layers: tuple[Layer, ...] = Field(min_length=1, max_length=MAX_LAYERS)
    background: Color = "#00000000"
    variables: dict[Identifier, str] = Field(default_factory=dict)


ClipSpec = Annotated[
    VideoClipSpec
    | ImageClipSpec
    | AudioClipSpec
    | CaptionClipSpec
    | TextClipSpec
    | ShapeClipSpec
    | LumaClipSpec
    | MotionClipSpec,
    Field(discriminator="kind"),
]


class TrackSpec(_StrictModel):
    """One named track in a multi-track timeline."""

    id: Identifier
    kind: TrackKind
    z_index: int = Field(default=0, ge=-100, le=100)
    muted: bool = False
    filters: list[ClipFilterSpec] = Field(default_factory=list, max_length=MAX_FILTERS_PER_CLIP)
    clips: list[ClipSpec] = Field(min_length=1, max_length=MAX_CLIPS_PER_TRACK)


class TransitionSpec(_StrictModel):
    """An FFmpeg xfade transition adapting ``video_studio.timeline.CutFx``."""

    at_ms: int = Field(gt=0, description="Scene cut timestamp on the output timeline in milliseconds")
    name: Xfade = Field(default="fade", description="FFmpeg xfade transition name")
    duration_ms: int = Field(default=500, ge=100, le=2000, description="Transition duration in milliseconds")


class RenderSpec(_StrictModel):
    """Versioned declarative multi-track render specification (v1 / v2 additive)."""

    schema_version: SchemaVersion = Field(default=SCHEMA_VERSION, description="Render spec schema version ('1' or '2')")
    name: str | None = Field(default=None, min_length=1, max_length=200, description="Optional human-readable title")
    seed: int = Field(default=0, ge=0, le=2**31 - 1, description="Fixed seed for deterministic rendering")
    output: OutputSpec = Field(default_factory=OutputSpec)
    duration_ms: int | None = Field(
        default=None,
        gt=0,
        le=MAX_DURATION_MS,
        description="Optional explicit total duration in ms; defaults to the latest clip end_ms",
    )
    tracks: list[TrackSpec] = Field(min_length=1, max_length=MAX_TRACKS)
    transitions: list[TransitionSpec] = Field(default_factory=list, max_length=MAX_TRANSITIONS)
    caption_style: CaptionStyle | None = None
    caption_preset: CaptionPreset | None = None

    def effective_duration_ms(self) -> int:
        if self.duration_ms is not None:
            return self.duration_ms
        ends = [clip.end_ms for track in self.tracks for clip in track.clips]
        return max(ends) if ends else 0

    def frame_count(self) -> int:
        return max(1, round(self.effective_duration_ms() * self.output.fps / 1000))


class ValidationIssue(BaseModel):
    pointer: str
    code: str
    message: str


class RenderSpecSummary(BaseModel):
    duration_ms: int
    width: int
    height: int
    fps: int
    format: RenderOutputFormat
    frame_count: int
    track_count: int
    clip_count: int
    transition_count: int


class ValidationResult(BaseModel):
    valid: bool
    schema_version: SchemaVersion = SCHEMA_VERSION
    errors: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    summary: RenderSpecSummary | None = None


class ProviderCostItem(BaseModel):
    pointer: str
    provider: str
    kind: str
    unit: str
    quantity: float
    unit_price_usd: float | None
    cost_usd: float | None
    reason: str | None = None


class QuotaEstimate(BaseModel):
    plan: str
    duration_ms: int
    quota_duration_ms: int
    quota_seconds: int
    monthly_render_seconds: int
    render_seconds_used: int
    render_seconds_remaining: int
    max_video_seconds: int
    fits_quota: bool
    fits_max_video_seconds: bool


class RenderEstimateOut(BaseModel):
    schema_version: SchemaVersion = SCHEMA_VERSION
    duration_ms: int
    width: int
    height: int
    fps: int
    format: RenderOutputFormat
    frame_count: int
    quota_duration_ms: int
    quota: QuotaEstimate
    provider_cost_usd: float | None
    provider_cost_reason: str | None = None
    provider_cost_breakdown: list[ProviderCostItem]


# ---------- JSON Pointer helpers (RFC 6901) ----------


def json_pointer(*segments: str | int) -> str:
    """Build an RFC 6901 JSON pointer from path segments."""
    if not segments:
        return ""
    escaped = [str(seg).replace("~", "~0").replace("/", "~1") for seg in segments]
    return "/" + "/".join(escaped)


def _pydantic_loc_to_pointer(loc: tuple[str | int, ...]) -> str:
    """Convert a Pydantic error ``loc`` tuple into an RFC 6901 JSON pointer.

    Pydantic inserts union branch class names (e.g. ``'VideoClipSpec'`` or
    ``'video'``) in discriminated-union error locs. Filter union tag segments
    so pointers point cleanly at the caller's JSON document.
    """
    filtered: list[str | int] = []
    skip_next_union_tags = {
        "VideoClipSpec",
        "ImageClipSpec",
        "AudioClipSpec",
        "CaptionClipSpec",
        "TextClipSpec",
        "ShapeClipSpec",
        "LumaClipSpec",
        "MotionClipSpec",
        "RectangleLayer",
        "TextLayer",
        "ImageLayer",
        "PixelMagnifier",
    }
    for idx, seg in enumerate(loc):
        if isinstance(seg, str) and seg in skip_next_union_tags:
            continue
        # Discriminated union tag inserted right after an array index under clips/layers.
        if (
            idx >= 2
            and isinstance(loc[idx - 1], int)
            and loc[idx - 2] in ("clips", "layers")
            and isinstance(seg, str)
            and seg
            in (
                "video",
                "image",
                "audio",
                "caption",
                "text",
                "shape",
                "luma",
                "motion",
                "rectangle",
                "pixel_magnifier_v1",
            )
            and idx + 1 < len(loc)
        ):
            continue
        filtered.append(seg)
    return json_pointer(*filtered)


def render_spec_json_schema() -> dict[str, Any]:
    """Return the published JSON Schema (Draft 2020-12) for RenderSpec v1."""
    schema = RenderSpec.model_json_schema()
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://aividio.com/v1/schemas/render-spec/1",
        "schema_version": SCHEMA_VERSION,
        **schema,
    }


# ---------- CreativeSpec adaptation for motion clips ----------


def build_motion_creative_spec(spec: RenderSpec, clip: MotionClipSpec) -> CreativeSpec:
    """Adapt a single ``MotionClipSpec`` into a validated ``CreativeSpec``."""
    fps = spec.output.fps
    frame_count = max(1, round(clip.effective_duration_ms * fps / 1000))
    return CreativeSpec(
        version="1",
        width=spec.output.width,
        height=spec.output.height,
        fps=fps,
        frame_count=frame_count,
        background=clip.background,
        layers=clip.layers,
    )


def build_combined_motion_spec(
    spec: RenderSpec,
    motion_clips: list[MotionClipSpec],
) -> tuple[CreativeSpec, dict[str, str]]:
    """Combine all ``MotionClipSpec`` items on a timeline into one full-duration ``CreativeSpec``.

    Layer ``start_frame`` / ``end_frame`` are offset onto the output timeline clock
    and layer IDs are disambiguated so ``CreativeSpec`` validates the full composition.
    """
    fps = spec.output.fps
    total_frames = spec.frame_count()
    shifted_layers: list[Layer] = []
    combined_vars: dict[str, str] = {}
    for clip_idx, clip in enumerate(motion_clips):
        offset = round(clip.start_ms * fps / 1000)
        clip_frames = max(1, round(clip.effective_duration_ms * fps / 1000))
        prefix = f"m{clip_idx}_"
        for layer in clip.layers:
            data = layer.model_dump()
            data["id"] = f"{prefix}{layer.id}"[:64]
            data["start_frame"] = layer.start_frame + offset
            data["end_frame"] = min(total_frames, layer.end_frame + offset)
            if layer.end_frame > clip_frames:
                raise ValueError(f"motion clip {clip_idx} layer {layer.id!r} ends after clip duration")
            if data.get("variable") is not None:
                orig_var = data["variable"]
                new_var = f"{prefix}{orig_var}"[:64]
                if orig_var not in clip.variables:
                    raise ValueError(f"missing motion variable {orig_var!r}")
                data["variable"] = new_var
                combined_vars[new_var] = clip.variables[orig_var]
            shifted_layers.append(type(layer).model_validate(data))
    background = motion_clips[0].background if len(motion_clips) == 1 else "#00000000"
    creative = CreativeSpec(
        version="1",
        width=spec.output.width,
        height=spec.output.height,
        fps=fps,
        frame_count=total_frames,
        background=background,
        layers=tuple(shifted_layers),
    )
    return creative, combined_vars


# ---------- Full validation with RFC 6901 JSON pointers ----------


def _compatible_clip_kind(track_kind: TrackKind, clip_kind: str) -> bool:
    if track_kind == "video":
        return clip_kind in ("video", "image", "shape")
    if track_kind == "image":
        return clip_kind in ("image", "shape")
    return clip_kind == track_kind


def _validate_semantics(spec: RenderSpec) -> tuple[list[ValidationIssue], list[str]]:
    errors: list[ValidationIssue] = []
    warnings: list[str] = []

    total_clips = sum(len(t.clips) for t in spec.tracks)
    if total_clips > MAX_TOTAL_CLIPS:
        errors.append(
            ValidationIssue(
                pointer=json_pointer("tracks"),
                code="too_many_clips",
                message=f"total clip count {total_clips} exceeds maximum of {MAX_TOTAL_CLIPS}",
            )
        )

    total_duration = spec.effective_duration_ms()
    if total_duration <= 0:
        errors.append(
            ValidationIssue(
                pointer=json_pointer("duration_ms"),
                code="empty_duration",
                message="timeline duration must be positive",
            )
        )
    elif total_duration > MAX_DURATION_MS:
        errors.append(
            ValidationIssue(
                pointer=json_pointer("duration_ms"),
                code="duration_too_long",
                message=f"timeline duration {total_duration} ms exceeds maximum of {MAX_DURATION_MS} ms",
            )
        )

    if spec.caption_preset is not None and not is_known_style(spec.caption_preset.style):
        errors.append(
            ValidationIssue(
                pointer=json_pointer("caption_preset", "style"),
                code="unknown_caption_style",
                message=(
                    f"unknown caption style {spec.caption_preset.style!r}; "
                    f"choose one of {', '.join(row['id'] for row in caption_style_catalog())}"
                ),
            )
        )

    seen_track_ids: set[str] = set()
    seen_clip_ids: set[str] = set()
    visual_track_boundaries: set[int] = set()
    primary_visual_found = False

    for ti, track in enumerate(spec.tracks):
        if track.id in seen_track_ids:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("tracks", ti, "id"),
                    code="duplicate_track_id",
                    message=f"duplicate track id {track.id!r}",
                )
            )
        seen_track_ids.add(track.id)

        # Track clips on the same visual track cannot overlap in output time.
        indexed_visual_spans: list[tuple[int, int, int]] = []
        for ci, clip in enumerate(track.clips):
            if not _compatible_clip_kind(track.kind, clip.kind):
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("tracks", ti, "clips", ci, "kind"),
                        code="incompatible_clip_kind",
                        message=f"clip kind {clip.kind!r} is not allowed on a {track.kind!r} track",
                    )
                )
            if clip.id is not None:
                if clip.id in seen_clip_ids:
                    errors.append(
                        ValidationIssue(
                            pointer=json_pointer("tracks", ti, "clips", ci, "id"),
                            code="duplicate_clip_id",
                            message=f"duplicate clip id {clip.id!r}",
                        )
                    )
                seen_clip_ids.add(clip.id)

            if spec.duration_ms is not None and clip.end_ms > spec.duration_ms:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("tracks", ti, "clips", ci, "start_ms"),
                        code="clip_exceeds_duration",
                        message=f"clip ends at {clip.end_ms} ms, past explicit duration_ms {spec.duration_ms}",
                    )
                )

            if track.kind in ("video", "image"):
                indexed_visual_spans.append((clip.start_ms, clip.end_ms, ci))

            if isinstance(clip, CaptionClipSpec) and clip.words:
                for wi, word in enumerate(clip.words):
                    if word.end_ms <= word.start_ms:
                        errors.append(
                            ValidationIssue(
                                pointer=json_pointer("tracks", ti, "clips", ci, "words", wi, "end_ms"),
                                code="invalid_word_timing",
                                message="caption word end_ms must be greater than start_ms",
                            )
                        )

            if isinstance(clip, MotionClipSpec):
                try:
                    creative = build_motion_creative_spec(spec, clip)
                    expected_vars = {
                        layer.variable
                        for layer in creative.layers
                        if getattr(layer, "kind", None) == "text" and getattr(layer, "variable", None) is not None
                    }
                    if set(clip.variables) != expected_vars:
                        errors.append(
                            ValidationIssue(
                                pointer=json_pointer("tracks", ti, "clips", ci, "variables"),
                                code="motion_variables_mismatch",
                                message="motion variables must match declared text layer variables exactly",
                            )
                        )
                    elif not image_refs(creative):
                        # Dry-compile text/rect motion scenes to catch size/variable budget errors early.
                        compile_scene(creative, clip.variables)
                except (ValidationError, ValueError) as exc:
                    if isinstance(exc, ValidationError):
                        for err in exc.errors():
                            sub_ptr = _pydantic_loc_to_pointer(err["loc"])
                            errors.append(
                                ValidationIssue(
                                    pointer=json_pointer("tracks", ti, "clips", ci) + sub_ptr,
                                    code=str(err["type"]),
                                    message=str(err["msg"]),
                                )
                            )
                    else:
                        errors.append(
                            ValidationIssue(
                                pointer=json_pointer("tracks", ti, "clips", ci),
                                code="invalid_motion_spec",
                                message=str(exc),
                            )
                        )

        if indexed_visual_spans:
            ordered = sorted(indexed_visual_spans, key=lambda item: (item[0], item[1]))
            prev_end = -1
            for start_ms, end_ms, ci in ordered:
                if start_ms < prev_end:
                    errors.append(
                        ValidationIssue(
                            pointer=json_pointer("tracks", ti, "clips", ci, "start_ms"),
                            code="overlapping_visual_clips",
                            message=f"visual clip at {start_ms} ms overlaps previous clip ending at {prev_end} ms",
                        )
                    )
                prev_end = max(prev_end, end_ms)
            if not primary_visual_found:
                primary_visual_found = True
                for start_ms, _end_ms, _ci in ordered:
                    if start_ms > 0:
                        visual_track_boundaries.add(start_ms)

    seen_cut_times: set[int] = set()
    for idx, tr in enumerate(spec.transitions):
        if tr.at_ms >= total_duration:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("transitions", idx, "at_ms"),
                    code="transition_out_of_bounds",
                    message=f"transition at {tr.at_ms} ms is at or after timeline end {total_duration} ms",
                )
            )
        if tr.at_ms in seen_cut_times:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("transitions", idx, "at_ms"),
                    code="duplicate_transition",
                    message=f"duplicate transition at {tr.at_ms} ms",
                )
            )
        seen_cut_times.add(tr.at_ms)
        if primary_visual_found and tr.at_ms not in visual_track_boundaries:
            warnings.append(
                f"transition at {tr.at_ms} ms does not align with a primary visual clip start; it will be ignored"
            )

    return errors, warnings


def _validate_tenant_resources(
    spec: RenderSpec,
    *,
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    check_plan: bool = True,
) -> list[ValidationIssue]:
    """Validate upload/asset ownership, digests, media kinds, source bounds, and plan duration."""
    issues: list[ValidationIssue] = []

    upload_refs: list[tuple[str, str, uuid.UUID, str | None, int]] = []
    asset_refs: list[tuple[str, str]] = []
    for ti, track in enumerate(spec.tracks):
        for ci, clip in enumerate(track.clips):
            clip_ptr = json_pointer("tracks", ti, "clips", ci)
            if isinstance(clip, (VideoClipSpec, ImageClipSpec, AudioClipSpec)) and clip.upload_id is not None:
                upload_refs.append((clip_ptr, clip.kind, clip.upload_id, clip.sha256, clip.effective_out_ms))
            if isinstance(clip, (VideoClipSpec, ImageClipSpec, ShapeClipSpec)) and clip.luma_matte is not None:
                if clip.luma_matte.upload_id is not None:
                    upload_refs.append(
                        (clip_ptr + "/luma_matte", "image", clip.luma_matte.upload_id, clip.luma_matte.sha256, 0)
                    )
            if isinstance(clip, LumaClipSpec) and clip.upload_id is not None:
                upload_refs.append((clip_ptr, "image", clip.upload_id, clip.sha256, 0))
            if isinstance(clip, VideoClipSpec) and clip.asset_name is not None:
                asset_refs.append((clip_ptr, clip.asset_name))
            if isinstance(clip, MotionClipSpec):
                for li, layer in enumerate(clip.layers):
                    if hasattr(layer, "asset_id") and hasattr(layer, "asset_sha256"):
                        layer_ptr = json_pointer("tracks", ti, "clips", ci, "layers", li)
                        try:
                            uid = uuid.UUID(layer.asset_id)
                        except ValueError:
                            issues.append(
                                ValidationIssue(
                                    pointer=layer_ptr + "/asset_id",
                                    code="invalid_upload_id",
                                    message="motion image layer asset_id must be a valid upload UUID",
                                )
                            )
                            continue
                        upload_refs.append((layer_ptr, "image", uid, layer.asset_sha256, 0))

    if upload_refs:
        wanted_ids = {ref[2] for ref in upload_refs}
        rows = db.scalars(
            select(Upload).where(
                Upload.id.in_(wanted_ids),
                Upload.tenant_id == tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
        ).all()
        by_id = {row.id: row for row in rows}
        for ptr, expected_kind, uid, expected_sha, needed_out_ms in upload_refs:
            row = by_id.get(uid)
            if row is None:
                issues.append(
                    ValidationIssue(
                        pointer=ptr + ("/asset_id" if "/layers/" in ptr else "/upload_id"),
                        code="upload_not_found",
                        message="upload not found or not ready",
                    )
                )
                continue
            if expected_sha is not None and row.sha256 != expected_sha:
                issues.append(
                    ValidationIssue(
                        pointer=ptr + ("/asset_sha256" if "/layers/" in ptr else "/sha256"),
                        code="digest_mismatch",
                        message="upload sha256 does not match pinned digest",
                    )
                )
            actual_kind = upload_kind(row.filename)
            if expected_kind == "audio" and not is_audio(row.filename):
                issues.append(
                    ValidationIssue(
                        pointer=ptr + "/upload_id",
                        code="wrong_media_kind",
                        message="audio clip requires an audio upload",
                    )
                )
            elif expected_kind == "image" and (
                actual_kind != "image" or row.container not in IMAGE_EXTENSIONS.values()
            ):
                issues.append(
                    ValidationIssue(
                        pointer=ptr + ("/asset_id" if "/layers/" in ptr else "/upload_id"),
                        code="wrong_media_kind",
                        message="image clip requires a PNG, JPEG, or WebP upload",
                    )
                )
            elif expected_kind == "video" and actual_kind != "video":
                issues.append(
                    ValidationIssue(
                        pointer=ptr + "/upload_id",
                        code="wrong_media_kind",
                        message="video clip requires a video upload",
                    )
                )
            if (
                expected_kind in ("video", "audio")
                and row.duration_ms is not None
                and needed_out_ms > row.duration_ms + 50
            ):
                issues.append(
                    ValidationIssue(
                        pointer=ptr + "/out_ms",
                        code="out_exceeds_source",
                        message=f"out_ms ({needed_out_ms} ms) exceeds upload duration ({row.duration_ms} ms)",
                    )
                )

    if asset_refs:
        base_dir = library_dir(data_dir, tenant_id).resolve()
        for ptr, name in asset_refs:
            candidate = base_dir / name
            if (
                Path(name).suffix.lower() not in VIDEO_SUFFIXES
                or not candidate.is_file()
                or candidate.is_symlink()
                or candidate.resolve().parent != base_dir
            ):
                issues.append(
                    ValidationIssue(
                        pointer=ptr + "/asset_name",
                        code="asset_not_found",
                        message=f"tenant asset {name!r} not found",
                    )
                )

    if spec.output.destinations:
        wanted_dests = {ref.destination_id for ref in spec.output.destinations}
        dest_rows = db.scalars(
            select(TenantDestination).where(
                TenantDestination.id.in_(wanted_dests),
                TenantDestination.tenant_id == tenant_id,
                TenantDestination.deleted_at.is_(None),
            )
        ).all()
        dest_by_id = {row.id: row for row in dest_rows}
        for di, ref in enumerate(spec.output.destinations):
            row = dest_by_id.get(ref.destination_id)
            if row is None:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("output", "destinations", di, "destination_id"),
                        code="destination_not_found",
                        message="destination not found",
                    )
                )
            elif not row.enabled:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("output", "destinations", di, "destination_id"),
                        code="destination_disabled",
                        message="destination is disabled",
                    )
                )

    if check_plan:
        tenant = db.get(Tenant, tenant_id)
        if tenant is not None:
            plan = plan_for(tenant)
            total_ms = spec.effective_duration_ms()
            if total_ms > plan.max_video_seconds * 1000:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("duration_ms"),
                        code="exceeds_plan_duration",
                        message=(
                            f"render duration {total_ms} ms exceeds plan '{plan.name}' "
                            f"limit of {plan.max_video_seconds * 1000} ms"
                        ),
                    )
                )
            max_short = RESOLUTION_SHORT_SIDES[normalize_resolution(plan.max_export_resolution)]
            req_short = min(spec.output.width, spec.output.height)
            if req_short > max_short:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("output"),
                        code="exceeds_plan_resolution",
                        message=(
                            f"output resolution {spec.output.width}x{spec.output.height} exceeds plan "
                            f"'{plan.name}' limit of {plan.max_export_resolution} (short side <= {max_short}px)"
                        ),
                    )
                )

    if isinstance(db, Session):
        from video_studio.clip_sourcing_guardrails import validate_render_spec_clip_guardrails

        issues.extend(validate_render_spec_clip_guardrails(spec, db=db, tenant_id=tenant_id))

    return issues


def validate_spec_payload(
    raw: Any,
    *,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    data_dir: Path | None = None,
    check_plan: bool = True,
) -> tuple[RenderSpec | None, ValidationResult]:
    """Validate an untrusted JSON payload and collect every error with an RFC 6901 pointer."""
    if not isinstance(raw, Mapping):
        return None, ValidationResult(
            valid=False,
            errors=[ValidationIssue(pointer="", code="invalid_type", message="render spec must be a JSON object")],
        )

    schema_ver = raw.get("schema_version")
    if schema_ver is not None and schema_ver not in SUPPORTED_SCHEMA_VERSIONS:
        return None, ValidationResult(
            valid=False,
            errors=[
                ValidationIssue(
                    pointer="/schema_version",
                    code="unsupported_schema_version",
                    message=(
                        f"unsupported schema_version {schema_ver!r}; "
                        f"expected one of {sorted(SUPPORTED_SCHEMA_VERSIONS)}"
                    ),
                )
            ],
        )

    try:
        spec = RenderSpec.model_validate(raw)
    except ValidationError as exc:
        issues = [
            ValidationIssue(
                pointer=_pydantic_loc_to_pointer(err["loc"]),
                code=str(err["type"]),
                message=str(err["msg"]),
            )
            for err in exc.errors()
        ]
        return None, ValidationResult(valid=False, errors=issues)

    errors, warnings = _validate_semantics(spec)
    if db is not None and tenant_id is not None:
        root = data_dir if data_dir is not None else get_settings().data_dir
        errors.extend(
            _validate_tenant_resources(spec, db=db, tenant_id=tenant_id, data_dir=root, check_plan=check_plan)
        )

    summary = RenderSpecSummary(
        duration_ms=spec.effective_duration_ms(),
        width=spec.output.width,
        height=spec.output.height,
        fps=spec.output.fps,
        format=spec.output.format,
        frame_count=spec.frame_count(),
        track_count=len(spec.tracks),
        clip_count=sum(len(t.clips) for t in spec.tracks),
        transition_count=len(spec.transitions),
    )
    return spec, ValidationResult(
        valid=not errors,
        schema_version=spec.schema_version,
        errors=errors,
        warnings=warnings,
        summary=summary,
    )


# ---------- Cost & quota estimation ----------


def _clip_provider_cost(
    pointer: str,
    clip: ClipSpec,
    settings: Settings,
) -> ProviderCostItem:
    provider_ref = getattr(clip, "provider", None)
    if provider_ref is None:
        return ProviderCostItem(
            pointer=pointer,
            provider="local",
            kind=clip.kind,
            unit="local",
            quantity=1.0,
            unit_price_usd=0.0,
            cost_usd=0.0,
        )

    name = provider_ref.name
    if name in _FREE_PROVIDERS:
        return ProviderCostItem(
            pointer=pointer,
            provider=name,
            kind=clip.kind,
            unit="clip",
            quantity=1.0,
            unit_price_usd=0.0,
            cost_usd=0.0,
        )

    if name == "replicate":
        if clip.kind == "image":
            price = float(settings.replicate_image_price_usd)
            return ProviderCostItem(
                pointer=pointer,
                provider=name,
                kind=clip.kind,
                unit="image",
                quantity=1.0,
                unit_price_usd=price,
                cost_usd=round(price, 6),
            )
        if clip.kind == "video":
            price = float(settings.replicate_video_price_usd)
            return ProviderCostItem(
                pointer=pointer,
                provider=name,
                kind=clip.kind,
                unit="clip",
                quantity=1.0,
                unit_price_usd=price,
                cost_usd=round(price, 6),
            )
        return ProviderCostItem(
            pointer=pointer,
            provider=name,
            kind=clip.kind,
            unit="clip",
            quantity=1.0,
            unit_price_usd=None,
            cost_usd=None,
            reason=f"pricing unknown for provider '{name}' ({clip.kind})",
        )

    if name == "openrouter_image":
        if clip.kind == "image":
            price = float(settings.openrouter_image_max_usd_per_image)
            return ProviderCostItem(
                pointer=pointer,
                provider=name,
                kind=clip.kind,
                unit="image",
                quantity=1.0,
                unit_price_usd=price,
                cost_usd=round(price, 6),
            )
        return ProviderCostItem(
            pointer=pointer,
            provider=name,
            kind=clip.kind,
            unit="clip",
            quantity=1.0,
            unit_price_usd=None,
            cost_usd=None,
            reason=f"pricing unknown for provider '{name}' ({clip.kind})",
        )

    return ProviderCostItem(
        pointer=pointer,
        provider=name,
        kind=clip.kind,
        unit="clip",
        quantity=1.0,
        unit_price_usd=None,
        cost_usd=None,
        reason=f"pricing unknown for provider '{name}'",
    )


def estimate_render_spec(
    spec: RenderSpec,
    *,
    db: Session,
    tenant_id: uuid.UUID,
    settings: Settings | None = None,
) -> RenderEstimateOut:
    """Compute duration, quota impact, and provider cost dynamically from spec + server settings."""
    cfg = settings if settings is not None else get_settings()
    duration_ms = spec.effective_duration_ms()
    quota_duration_ms = max(1, duration_ms)
    quota_seconds = math.ceil(quota_duration_ms / 1000)

    tenant = db.get_one(Tenant, tenant_id)
    plan = plan_for(tenant)
    usage = current_usage(db, tenant, utcnow(), include_reserved=True)
    projected = charge(usage, quota_duration_ms)
    remaining = max(0, plan.monthly_render_seconds - usage.render_seconds_used)

    quota = QuotaEstimate(
        plan=plan.name,
        duration_ms=duration_ms,
        quota_duration_ms=quota_duration_ms,
        quota_seconds=quota_seconds,
        monthly_render_seconds=plan.monthly_render_seconds,
        render_seconds_used=usage.render_seconds_used,
        render_seconds_remaining=remaining,
        max_video_seconds=plan.max_video_seconds,
        fits_quota=projected.render_seconds_used <= plan.monthly_render_seconds,
        fits_max_video_seconds=duration_ms <= plan.max_video_seconds * 1000,
    )

    breakdown: list[ProviderCostItem] = []
    for ti, track in enumerate(spec.tracks):
        for ci, clip in enumerate(track.clips):
            breakdown.append(_clip_provider_cost(json_pointer("tracks", ti, "clips", ci), clip, cfg))

    unknown_reasons = list(dict.fromkeys(item.reason for item in breakdown if item.cost_usd is None and item.reason))
    if unknown_reasons:
        provider_cost_usd: float | None = None
        provider_cost_reason: str | None = "; ".join(unknown_reasons)
    else:
        provider_cost_usd = round(sum(item.cost_usd or 0.0 for item in breakdown), 6)
        provider_cost_reason = None

    return RenderEstimateOut(
        schema_version=spec.schema_version,
        duration_ms=duration_ms,
        width=spec.output.width,
        height=spec.output.height,
        fps=spec.output.fps,
        format=spec.output.format,
        frame_count=spec.frame_count(),
        quota_duration_ms=quota_duration_ms,
        quota=quota,
        provider_cost_usd=provider_cost_usd,
        provider_cost_reason=provider_cost_reason,
        provider_cost_breakdown=breakdown,
    )
