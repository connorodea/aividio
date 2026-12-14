"""Storyboard / Production Timeline planning layer (schema_version: "1").

Provides a versioned pre-production scene-table model that sits ON TOP of the
canonical ``video_studio.timeline.Timeline`` and ``video_studio.render_spec.RenderSpec``
v1 contracts without adding a renderer or parallel timeline model:

- Strict Pydantic v2 models + published Draft 2020-12 JSON Schema
- Full validation with RFC 6901 JSON pointers (contiguous scenes, target duration,
  in-scene SFX/overlay bounds, tenant asset/rights/provenance checks, speaker
  consistency, real-person likeness/voice consent attestation, safe-zone text fit,
  and nearest-supported suggestions for unknown transitions/overlays/SFX/captions)
- Deterministic compiler ``Storyboard -> RenderSpec`` v1 (visual/split/PiP tracks,
  text/motion overlay tracks, word-timed caption track, narration/ducked music/SFX
  audio tracks, and canonical ``Xfade`` / ``CutFx`` transitions)
- Exact 7-column Markdown and CSV scene-table import/export
- Draft-tier planner from brief/script reusing ``video_studio.script_text``
"""

from __future__ import annotations

import csv
import difflib
import io
import math
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import asset_library, media_library, script_text
from video_studio.caption_styles import SAFE_BOTTOM, SAFE_TOP
from video_studio.caption_styles import STYLES as CAPTION_STYLE_SPECS
from video_studio.config import get_settings
from video_studio.db import Tenant, Upload, UploadStatus
from video_studio.dubbing import ConsentAttestation
from video_studio.film_sfx import SFX_ALIASES, SFX_DEFAULT_DURATION_S, SFX_DEFAULT_PITCH_HZ, SFX_NAMES
from video_studio.graphics.creative_spec import Color, Keyframe, RectangleLayer, Sha256, TextLayer
from video_studio.ingest import IMAGE_EXTENSIONS, is_audio, upload_kind
from video_studio.quotas import RESOLUTION_SHORT_SIDES, normalize_resolution
from video_studio.render_spec import (
    MAX_DURATION_MS,
    AudioClipSpec,
    CaptionClipSpec,
    ImageClipSpec,
    MotionClipSpec,
    OutputSpec,
    ProviderRef,
    RenderSpec,
    TextClipSpec,
    TrackSpec,
    TransitionSpec,
    ValidationIssue,
    VideoClipSpec,
    json_pointer,
)
from video_studio.render_transforms import AnchorName, CropSpec, TransformSpec
from video_studio.timeline import (
    VERTICAL_CANVAS,
    XFADE_TRANSITIONS,
    CanvasDimension,
    CaptionPreset,
    CaptionStyle,
    CaptionWord,
    Motion,
    Provenance,
    Xfade,
)
from video_studio.usage import plan_for

SCHEMA_VERSION: Literal["1"] = "1"
MAX_STORYBOARD_BYTES = 256 * 1024
MAX_SCENES = 64
MAX_OVERLAYS_PER_SCENE = 12
MAX_SFX_PER_SCENE = 16

TABLE_COLUMNS: tuple[str, ...] = (
    "Scene ID",
    "Timecode",
    "Exact narration / dialogue",
    "Visual asset & movement",
    "On-screen text & badges",
    "Audio & SFX",
    "Transition",
)

OverlayType = Literal["banner", "callout", "stat", "accent_tag", "cta", "lower_third"]
OVERLAY_TYPES: tuple[str, ...] = get_args(OverlayType)

OverlayPosition = Literal[
    "top",
    "top_left",
    "top_center",
    "top_right",
    "center",
    "middle",
    "bottom",
    "bottom_left",
    "bottom_center",
    "bottom_right",
    "lower_third",
]
OVERLAY_POSITIONS: tuple[str, ...] = get_args(OverlayPosition)

VisualLayout = Literal["full", "split_left_right", "picture_in_picture"]
VISUAL_LAYOUTS: tuple[str, ...] = get_args(VisualLayout)

DialogueKind = Literal["dialogue", "voiceover"]

# Friendly storyboard transition names + canonical Xfade names.
STORYBOARD_TRANSITION_MAP: dict[str, Xfade | None] = {
    "hard_cut": None,
    "cross_fade": "fade",
    "fade_to_black": "fadeblack",
    "fade_to_white": "fadewhite",
    "whip_pan": "slideleft",
    "whip_pan_left": "slideleft",
    "whip_pan_up": "slideup",
    "quick_zoom_out": "zoomin",
    **{name: name for name in XFADE_TRANSITIONS},  # type: ignore[misc]
}

STORYBOARD_TRANSITION_ALIASES: dict[str, str] = {
    "cut": "hard_cut",
    "hard cut": "hard_cut",
    "hard-cut": "hard_cut",
    "none": "hard_cut",
    "crossfade": "cross_fade",
    "cross fade": "cross_fade",
    "cross-fade": "cross_fade",
    "fade to black": "fade_to_black",
    "fade-to-black": "fade_to_black",
    "fade to white": "fade_to_white",
    "fade-to-white": "fade_to_white",
    "whip pan": "whip_pan",
    "whip-pan": "whip_pan",
    "whip pan left": "whip_pan_left",
    "whip pan up": "whip_pan_up",
    "quick zoom out": "quick_zoom_out",
    "quick-zoom-out": "quick_zoom_out",
    "zoom out": "quick_zoom_out",
    "zoom-out": "quick_zoom_out",
}

StoryboardTransitionType = Literal[
    "hard_cut",
    "cross_fade",
    "fade_to_black",
    "fade_to_white",
    "whip_pan",
    "whip_pan_left",
    "whip_pan_up",
    "quick_zoom_out",
    "fade",
    "dissolve",
    "fadeblack",
    "fadewhite",
    "wipeleft",
    "wipeup",
    "slideleft",
    "slideup",
    "smoothleft",
    "smoothup",
    "circleopen",
    "radial",
    "pixelize",
    "hblur",
    "zoomin",
    "motion-dissolve",
    "motion-iris",
]
SUPPORTED_TRANSITIONS: tuple[str, ...] = get_args(StoryboardTransitionType)

# Supported SFX names (canonical film_sfx names + storyboard aliases like shutter_click).
STORYBOARD_SFX_ALIASES: dict[str, str] = {
    **SFX_ALIASES,
    "shutter": "ui_click",
    "shutter_click": "ui_click",
    "shutter_clicks": "ui_click",
    "camera_shutter": "ui_click",
    "camera_click": "ui_click",
    "ding": "pop",
    "chime": "pop",
    "boom": "hit",
    "thud": "hit",
    "slam": "hit",
}
SUPPORTED_SFX_NAMES: tuple[str, ...] = tuple(sorted({*SFX_NAMES, "shutter_click", "impact", "click", "swoosh"}))

# Caption style friendly aliases -> canonical caption_styles.STYLES ids.
CAPTION_STYLE_ALIASES: dict[str, str] = {
    "bouncing": "bounce",
    "bouncing_word": "bounce",
    "bouncing_words": "bounce",
    "bouncing word": "bounce",
    "bouncing word captions": "bounce",
    "word_bounce": "bounce",
    "karaoke": "sweep",
    "karaoke_sweep": "sweep",
    "static": "classic",
    "subtitles": "classic",
    "none": "classic",
}

# Overlay type friendly aliases (for Markdown/CSV table parsing).
OVERLAY_TYPE_ALIASES: dict[str, OverlayType] = {
    "banner": "banner",
    "top_banner": "banner",
    "top banner": "banner",
    "header": "banner",
    "callout": "callout",
    "callout_box": "callout",
    "callout box": "callout",
    "stat": "stat",
    "stat_box": "stat",
    "stat box": "stat",
    "metric": "stat",
    "accent_tag": "accent_tag",
    "accent tag": "accent_tag",
    "tag": "accent_tag",
    "badge": "accent_tag",
    "cta": "cta",
    "call_to_action": "cta",
    "call to action": "cta",
    "call-to-action": "cta",
    "lower_third": "lower_third",
    "lower third": "lower_third",
    "lower-third": "lower_third",
}

# Max characters per overlay type at 1080px reference width so text stays comfortably inside safe zones.
_OVERLAY_MAX_CHARS: dict[OverlayType, int] = {
    "banner": 72,
    "callout": 140,
    "stat": 48,
    "accent_tag": 36,
    "cta": 64,
    "lower_third": 90,
}

# Safe-zone Y ratios (fraction of canvas height) for overlay positions, strictly within SAFE_TOP..SAFE_BOTTOM.
_POSITION_TO_ANCHOR_Y: dict[str, tuple[AnchorName, float]] = {
    "top": ("top_center", 0.14),
    "top_left": ("top_left", 0.14),
    "top_center": ("top_center", 0.14),
    "top_right": ("top_right", 0.14),
    "center": ("center", 0.45),
    "middle": ("center", 0.45),
    "bottom": ("bottom_center", 0.74),
    "bottom_left": ("bottom_left", 0.74),
    "bottom_center": ("bottom_center", 0.74),
    "bottom_right": ("bottom_right", 0.74),
    "lower_third": ("bottom_left", 0.72),
}

_SAFE_HORIZONTAL_MARGIN_RATIO = 0.05
_SAFE_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SCENE_ID_RE = re.compile(r"^SC-\d{2,3}$")
_MOTION_TYPES: tuple[str, ...] = get_args(Motion)


def _nearest(value: str, candidates: tuple[str, ...] | list[str]) -> str:
    """Return the closest supported option name for helpful validation error messages."""
    norm = value.strip().lower().replace("-", "_").replace(" ", "_")
    matches = difflib.get_close_matches(norm, list(candidates), n=1, cutoff=0.35)
    if matches:
        return matches[0]
    # Substring fallback before defaulting to first candidate.
    for cand in candidates:
        if norm in cand or cand in norm:
            return cand
    return candidates[0]


def normalize_transition_name(raw: str) -> str | None:
    """Normalize a transition name/alias to a supported ``StoryboardTransitionType``, or ``None`` if unsupported."""
    key = raw.strip().lower()
    if key in STORYBOARD_TRANSITION_MAP:
        return key
    underscored = key.replace("-", "_").replace(" ", "_")
    if underscored in STORYBOARD_TRANSITION_MAP:
        return underscored
    if key in STORYBOARD_TRANSITION_ALIASES:
        return STORYBOARD_TRANSITION_ALIASES[key]
    if underscored in STORYBOARD_TRANSITION_ALIASES:
        return STORYBOARD_TRANSITION_ALIASES[underscored]
    return None


def normalize_overlay_type(raw: str) -> OverlayType | None:
    """Normalize an overlay type/alias to a supported ``OverlayType``, or ``None`` if unsupported."""
    key = raw.strip().lower()
    if key in OVERLAY_TYPE_ALIASES:
        return OVERLAY_TYPE_ALIASES[key]
    underscored = key.replace("-", "_").replace(" ", "_")
    if underscored in OVERLAY_TYPE_ALIASES:
        return OVERLAY_TYPE_ALIASES[underscored]
    return None


def normalize_caption_style(raw: str) -> str | None:
    """Normalize a caption style name/alias to a canonical ``caption_styles.STYLES`` ID, or ``None``."""
    key = raw.strip().lower()
    if key in CAPTION_STYLE_SPECS:
        return key
    if key in CAPTION_STYLE_ALIASES:
        return CAPTION_STYLE_ALIASES[key]
    underscored = key.replace("-", "_").replace(" ", "_")
    if underscored in CAPTION_STYLE_ALIASES:
        return CAPTION_STYLE_ALIASES[underscored]
    hyphenated = key.replace("_", "-").replace(" ", "-")
    if hyphenated in CAPTION_STYLE_SPECS:
        return hyphenated
    return None


def normalize_storyboard_sfx(raw: str) -> str | None:
    """Resolve a storyboard SFX cue name to a canonical ``film_sfx`` cue name, or ``None`` if unsupported."""
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if key in SFX_NAMES:
        return key
    if key in STORYBOARD_SFX_ALIASES:
        return STORYBOARD_SFX_ALIASES[key]
    return None


def _even(value: float, minimum: int = 2) -> int:
    return max(minimum, (int(round(value)) // 2) * 2)


# ---------- Pydantic Models (schema_version: "1") ----------


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class StoryboardProvenance(_StrictModel):
    """Rights and authoring provenance for the storyboard."""

    source: str = Field(default="storyboard", min_length=1, max_length=120)
    license: str = Field(default="tenant-owned", min_length=1, max_length=160)
    author: str | None = Field(default=None, max_length=160)
    url: str | None = Field(default=None, max_length=512)
    generator: str | None = Field(default=None, max_length=120)
    rights_attested: bool = Field(
        default=False,
        description="True when the tenant explicitly attested rights for all referenced assets.",
    )
    notes: str | None = Field(default=None, max_length=500)


class SpeakerProfile(_StrictModel):
    """Declared speaker metadata for consistency and real-person voice consent checks."""

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    real_person: bool = Field(
        default=False,
        description=(
            "True when this speaker represents a real person's voice or likeness (requires consent_attestation)."
        ),
    )
    consent_attestation: ConsentAttestation | None = None


class MusicBed(_StrictModel):
    """Background music bed referenced by one or more scenes."""

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    file: str | None = Field(default=None, min_length=1, max_length=200)
    upload_id: uuid.UUID | None = None
    media_id: uuid.UUID | None = None
    bpm: float | None = Field(default=None, ge=40.0, le=240.0)
    gain_db: float = Field(default=-14.0, ge=-48.0, le=6.0)
    tone_hz: float | None = Field(default=None, ge=40.0, le=4000.0)
    rights_attestation: str | None = Field(default=None, min_length=3, max_length=500)
    provenance: Provenance | None = None


class DialogueLine(_StrictModel):
    """One speaker-attributed narration or dialogue line within a scene."""

    speaker: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=500)
    kind: DialogueKind = "voiceover"
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    real_person_voice: bool = Field(
        default=False,
        description="True when using a real person's voice/clone (requires consent_attestation).",
    )
    consent_attestation: ConsentAttestation | None = None


class AssetRef(_StrictModel):
    """Visual asset reference: tenant upload, media library item, tenant asset, generation prompt, or solid color."""

    upload_id: uuid.UUID | None = None
    media_id: uuid.UUID | None = None
    sourced_clip_id: uuid.UUID | None = Field(
        default=None,
        description="Optional SourcedClip ID when this visual references an internet-sourced clip.",
    )
    asset_name: str | None = Field(default=None, min_length=1, max_length=128)
    generate_prompt: str | None = Field(default=None, min_length=1, max_length=1000)
    solid_color: Color | None = None
    kind: Literal["video", "image"] | None = None
    sha256: Sha256 | None = None
    # Optional secondary visual for split_left_right or picture_in_picture layouts.
    secondary_upload_id: uuid.UUID | None = None
    secondary_asset_name: str | None = Field(default=None, min_length=1, max_length=128)
    secondary_generate_prompt: str | None = Field(default=None, min_length=1, max_length=1000)
    secondary_solid_color: Color | None = None
    rights_attestation: str | None = Field(default=None, min_length=3, max_length=500)
    real_person_likeness: bool = Field(
        default=False,
        description="True when this visual depicts a real person's likeness (requires consent_attestation).",
    )
    consent_attestation: ConsentAttestation | None = None
    provenance: Provenance | None = None

    @model_validator(mode="after")
    def _validate_primary_source(self) -> AssetRef:
        primary_sources = sum(
            x is not None
            for x in (self.upload_id, self.media_id, self.asset_name, self.generate_prompt, self.solid_color)
        )
        if primary_sources != 1:
            raise ValueError("set exactly one of upload_id, media_id, asset_name, generate_prompt, or solid_color")
        if self.asset_name is not None and not _SAFE_ASSET_NAME.fullmatch(self.asset_name):
            raise ValueError("asset_name must be a safe basename without path separators")
        if self.secondary_asset_name is not None and not _SAFE_ASSET_NAME.fullmatch(self.secondary_asset_name):
            raise ValueError("secondary_asset_name must be a safe basename without path separators")
        return self


class MotionSpec(_StrictModel):
    """Camera/Ken Burns motion parameters for a scene's visual."""

    type: Motion = "none"
    from_scale: float = Field(default=1.0, ge=0.5, le=3.0)
    to_scale: float = Field(default=1.0, ge=0.5, le=3.0)


class VisualSpec(_StrictModel):
    """Visual asset, framing layout, optional crop, and camera motion for a scene."""

    asset_ref: AssetRef
    layout: VisualLayout = "full"
    crop: CropSpec | None = None
    motion: MotionSpec = Field(default_factory=MotionSpec)


class OverlayStyle(_StrictModel):
    """Optional visual styling overrides for a typed on-screen overlay."""

    text_color: Color | None = None
    bg_color: Color | None = None
    accent_color: Color | None = None
    font_size: int | None = Field(default=None, ge=16, le=180)
    use_motion: bool = Field(
        default=False,
        description="When true, compile this overlay to a CreativeSpec MotionClipSpec track instead of TextClipSpec.",
    )


class OverlaySpec(_StrictModel):
    """Typed on-screen text or badge placed within safe zones during a scene."""

    type: OverlayType
    text: str = Field(min_length=1, max_length=200)
    position: OverlayPosition = "top"
    style: OverlayStyle | None = None
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, gt=0)


class SceneCaptions(_StrictModel):
    """Caption presentation settings for a scene."""

    style: str = Field(default="bounce", min_length=1, max_length=64)
    enabled: bool = True
    emoji: bool | None = None


class SfxCue(_StrictModel):
    """One sound-effect cue at an absolute output timeline timestamp (ms)."""

    name: str = Field(min_length=1, max_length=64)
    at_ms: int = Field(ge=0, description="Absolute timeline timestamp in milliseconds")
    gain_db: float = Field(default=-6.0, ge=-48.0, le=12.0)
    duration_ms: int | None = Field(default=None, ge=30, le=5000)
    upload_id: uuid.UUID | None = None


class SceneAudio(_StrictModel):
    """Audio bed reference, speech ducking percentage, and absolute-timed SFX cues for a scene."""

    music_bed_ref: str | None = Field(default=None, min_length=1, max_length=64)
    duck_to_pct: float = Field(
        default=30.0,
        ge=0.0,
        le=100.0,
        description="Music bed level percentage during speech (e.g. 25 = duck music to 25% under voice).",
    )
    sfx: list[SfxCue] = Field(default_factory=list, max_length=MAX_SFX_PER_SCENE)


class TransitionOut(_StrictModel):
    """Transition leaving this scene into the next scene."""

    type: StoryboardTransitionType = "hard_cut"
    duration_ms: int = Field(default=0, ge=0, le=2000)


class Scene(_StrictModel):
    """One scene row in a Storyboard / Production Timeline."""

    scene_id: str = Field(pattern=r"^SC-\d{2,3}$", description="Scene identifier, e.g. SC-01")
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    dialogue: list[DialogueLine] = Field(default_factory=list, max_length=24)
    visual: VisualSpec
    overlays: list[OverlaySpec] = Field(default_factory=list, max_length=MAX_OVERLAYS_PER_SCENE)
    captions: SceneCaptions = Field(default_factory=SceneCaptions)
    audio: SceneAudio = Field(default_factory=SceneAudio)
    transition_out: TransitionOut = Field(default_factory=TransitionOut)

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


class Storyboard(_StrictModel):
    """Versioned Storyboard / Production Timeline planning document (schema_version: '1')."""

    schema_version: Literal["1"] = Field(default=SCHEMA_VERSION, description="Storyboard schema version ('1')")
    id: str | None = Field(default=None, min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    canvas: tuple[CanvasDimension, CanvasDimension] = Field(
        default=VERTICAL_CANVAS,
        description="Output canvas (width, height) in pixels; even dimensions 240..4096",
    )
    fps: int = Field(default=30, ge=12, le=60)
    target_duration_ms: int = Field(gt=0, le=MAX_DURATION_MS)
    scenes: list[Scene] = Field(min_length=1, max_length=MAX_SCENES)
    music_beds: list[MusicBed] = Field(default_factory=list, max_length=16)
    speakers: list[SpeakerProfile] = Field(default_factory=list, max_length=16)
    provenance: StoryboardProvenance = Field(default_factory=StoryboardProvenance)


class StoryboardSummary(BaseModel):
    title: str
    width: int
    height: int
    fps: int
    target_duration_ms: int
    scene_count: int
    dialogue_line_count: int
    overlay_count: int
    sfx_count: int
    music_bed_count: int
    speaker_count: int


class StoryboardValidationResult(BaseModel):
    valid: bool
    schema_version: Literal["1"] = SCHEMA_VERSION
    errors: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    summary: StoryboardSummary | None = None


def storyboard_json_schema() -> dict[str, Any]:
    """Return the published Draft 2020-12 JSON Schema for Storyboard v1."""
    schema = Storyboard.model_json_schema()
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://aividio.com/v1/schemas/storyboard/1",
        "schema_version": SCHEMA_VERSION,
        **schema,
    }


# ---------- Validation with RFC 6901 JSON Pointers ----------


def _prescan_raw_choices(raw: Mapping[str, Any]) -> list[ValidationIssue]:
    """Inspect raw scenes for unsupported transition/overlay types and report nearest supported options."""
    issues: list[ValidationIssue] = []
    scenes = raw.get("scenes")
    if not isinstance(scenes, list):
        return issues
    for si, scene in enumerate(scenes):
        if not isinstance(scene, Mapping):
            continue
        overlays = scene.get("overlays")
        if isinstance(overlays, list):
            for oi, ov in enumerate(overlays):
                if isinstance(ov, Mapping):
                    otype = ov.get("type")
                    if isinstance(otype, str) and otype not in OVERLAY_TYPES:
                        hint = OVERLAY_TYPE_ALIASES.get(
                            otype.strip().lower().replace("-", "_"),
                            _nearest(otype, OVERLAY_TYPES),
                        )
                        issues.append(
                            ValidationIssue(
                                pointer=json_pointer("scenes", si, "overlays", oi, "type"),
                                code="unsupported_overlay_type",
                                message=(
                                    f"unsupported overlay type {otype!r}; nearest supported option is {hint!r} "
                                    f"(supported: {', '.join(OVERLAY_TYPES)})"
                                ),
                            )
                        )
                    pos = ov.get("position")
                    if isinstance(pos, str) and pos not in OVERLAY_POSITIONS:
                        hint = _nearest(pos, OVERLAY_POSITIONS)
                        issues.append(
                            ValidationIssue(
                                pointer=json_pointer("scenes", si, "overlays", oi, "position"),
                                code="unsupported_overlay_position",
                                message=(
                                    f"unsupported overlay position {pos!r}; nearest supported option is {hint!r} "
                                    f"(supported: {', '.join(OVERLAY_POSITIONS)})"
                                ),
                            )
                        )
        tr = scene.get("transition_out")
        if isinstance(tr, Mapping):
            ttype = tr.get("type")
            if isinstance(ttype, str) and ttype not in SUPPORTED_TRANSITIONS:
                norm = normalize_transition_name(ttype)
                hint = norm if norm is not None else _nearest(ttype, SUPPORTED_TRANSITIONS)
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "transition_out", "type"),
                        code="unsupported_transition",
                        message=(
                            f"unsupported transition {ttype!r}; nearest supported option is {hint!r} "
                            f"(supported: {', '.join(SUPPORTED_TRANSITIONS)})"
                        ),
                    )
                )
        vis = scene.get("visual")
        if isinstance(vis, Mapping):
            motion = vis.get("motion")
            if isinstance(motion, Mapping):
                mtype = motion.get("type")
                if isinstance(mtype, str) and mtype not in _MOTION_TYPES:
                    hint = _nearest(mtype, _MOTION_TYPES)
                    issues.append(
                        ValidationIssue(
                            pointer=json_pointer("scenes", si, "visual", "motion", "type"),
                            code="unsupported_motion",
                            message=(
                                f"unsupported motion {mtype!r}; nearest supported option is {hint!r} "
                                f"(supported: {', '.join(_MOTION_TYPES)})"
                            ),
                        )
                    )
            layout = vis.get("layout")
            if isinstance(layout, str) and layout not in VISUAL_LAYOUTS:
                hint = _nearest(layout, VISUAL_LAYOUTS)
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "visual", "layout"),
                        code="unsupported_layout",
                        message=(
                            f"unsupported visual layout {layout!r}; nearest supported option is {hint!r} "
                            f"(supported: {', '.join(VISUAL_LAYOUTS)})"
                        ),
                    )
                )
    return issues


def _has_valid_consent(consent: ConsentAttestation | None) -> bool:
    return consent is not None and bool(consent.attested)


def _validate_semantics(sb: Storyboard) -> tuple[list[ValidationIssue], list[str]]:
    errors: list[ValidationIssue] = []
    warnings: list[str] = []

    width, height = sb.canvas
    width_scale = min(1.0, width / 1080.0)

    # Music bed IDs must be unique.
    bed_ids: set[str] = set()
    for bi, bed in enumerate(sb.music_beds):
        if bed.id in bed_ids:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("music_beds", bi, "id"),
                    code="duplicate_music_bed_id",
                    message=f"duplicate music bed id {bed.id!r}",
                )
            )
        bed_ids.add(bed.id)

    # Declared speakers: unique IDs, consent if real_person=True.
    declared_speakers_by_key: dict[str, SpeakerProfile] = {}
    seen_speaker_ids: set[str] = set()
    for sp_i, sp in enumerate(sb.speakers):
        if sp.id in seen_speaker_ids:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("speakers", sp_i, "id"),
                    code="duplicate_speaker_id",
                    message=f"duplicate speaker id {sp.id!r}",
                )
            )
        seen_speaker_ids.add(sp.id)
        declared_speakers_by_key[sp.id.lower()] = sp
        declared_speakers_by_key[sp.name.lower()] = sp
        if sp.real_person and not _has_valid_consent(sp.consent_attestation):
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("speakers", sp_i, "consent_attestation"),
                    code="missing_consent_attestation",
                    message=(
                        f"speaker {sp.name!r} uses a real person's voice/likeness and requires "
                        "consent_attestation with attested=true"
                    ),
                )
            )

    seen_scene_ids: set[str] = set()
    speaker_voices: dict[str, str] = {}
    prev_end_ms = 0

    for si, scene in enumerate(sb.scenes):
        if scene.scene_id in seen_scene_ids:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "scene_id"),
                    code="duplicate_scene_id",
                    message=f"duplicate scene_id {scene.scene_id!r}",
                )
            )
        seen_scene_ids.add(scene.scene_id)

        if scene.end_ms <= scene.start_ms:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "end_ms"),
                    code="invalid_scene_duration",
                    message=(
                        f"scene {scene.scene_id} end_ms ({scene.end_ms}) must be greater than "
                        f"start_ms ({scene.start_ms})"
                    ),
                )
            )

        if si == 0 and scene.start_ms != 0:
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "start_ms"),
                    code="scene_gap",
                    message=f"first scene {scene.scene_id} must start at 0 ms (got {scene.start_ms} ms)",
                )
            )
        elif si > 0:
            if scene.start_ms < prev_end_ms:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "start_ms"),
                        code="overlapping_scenes",
                        message=(
                            f"scene {scene.scene_id} starts at {scene.start_ms} ms, overlapping previous scene "
                            f"ending at {prev_end_ms} ms"
                        ),
                    )
                )
            elif scene.start_ms > prev_end_ms:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "start_ms"),
                        code="scene_gap",
                        message=(
                            f"gap between previous scene end ({prev_end_ms} ms) and scene {scene.scene_id} "
                            f"start ({scene.start_ms} ms); scenes must be contiguous"
                        ),
                    )
                )
        prev_end_ms = max(prev_end_ms, scene.end_ms)

        # Visual real-person likeness consent check.
        aref = scene.visual.asset_ref
        if aref.real_person_likeness and not _has_valid_consent(aref.consent_attestation):
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "visual", "asset_ref", "consent_attestation"),
                    code="missing_consent_attestation",
                    message=(
                        f"scene {scene.scene_id} visual depicts a real person's likeness and requires "
                        "consent_attestation with attested=true"
                    ),
                )
            )

        # Dialogue speaker consistency + real-person voice consent checks.
        for di, line in enumerate(scene.dialogue):
            sp_key = line.speaker.strip().lower()
            declared = declared_speakers_by_key.get(sp_key)
            if sb.speakers and declared is None:
                known = [s.name for s in sb.speakers]
                hint = _nearest(line.speaker, known)
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "dialogue", di, "speaker"),
                        code="undeclared_speaker",
                        message=(
                            f"speaker {line.speaker!r} is not declared in speakers[]; "
                            f"nearest declared speaker is {hint!r}"
                        ),
                    )
                )
            if line.voice is not None:
                prev_voice = speaker_voices.get(sp_key)
                if prev_voice is not None and prev_voice != line.voice:
                    errors.append(
                        ValidationIssue(
                            pointer=json_pointer("scenes", si, "dialogue", di, "voice"),
                            code="inconsistent_speaker_voice",
                            message=(
                                f"speaker {line.speaker!r} uses voice {line.voice!r} in {scene.scene_id} "
                                f"but used {prev_voice!r} earlier"
                            ),
                        )
                    )
                speaker_voices[sp_key] = line.voice
                if declared is not None and declared.voice is not None and declared.voice != line.voice:
                    errors.append(
                        ValidationIssue(
                            pointer=json_pointer("scenes", si, "dialogue", di, "voice"),
                            code="inconsistent_speaker_voice",
                            message=(
                                f"speaker {line.speaker!r} line voice {line.voice!r} conflicts with declared "
                                f"profile voice {declared.voice!r}"
                            ),
                        )
                    )
            uses_cloned_voice = bool(line.voice and line.voice.startswith("voicebox:"))
            needs_voice_consent = line.real_person_voice or uses_cloned_voice
            if needs_voice_consent:
                has_line_consent = _has_valid_consent(line.consent_attestation)
                has_profile_consent = declared is not None and _has_valid_consent(declared.consent_attestation)
                if not (has_line_consent or has_profile_consent):
                    errors.append(
                        ValidationIssue(
                            pointer=json_pointer("scenes", si, "dialogue", di, "consent_attestation"),
                            code="missing_consent_attestation",
                            message=(
                                f"scene {scene.scene_id} dialogue for {line.speaker!r} uses a real person's voice "
                                "and requires consent_attestation with attested=true"
                            ),
                        )
                    )

        # Caption style check.
        if scene.captions.enabled and normalize_caption_style(scene.captions.style) is None:
            hint = _nearest(scene.captions.style, sorted(CAPTION_STYLE_SPECS))
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "captions", "style"),
                    code="unknown_caption_style",
                    message=(
                        f"unknown caption style {scene.captions.style!r}; nearest supported option is {hint!r} "
                        f"(supported: {', '.join(sorted(CAPTION_STYLE_SPECS))})"
                    ),
                )
            )

        # Overlay timing bounds & safe-zone text fit.
        for oi, ov in enumerate(scene.overlays):
            ov_start = ov.start_ms if ov.start_ms is not None else scene.start_ms
            ov_end = ov.end_ms if ov.end_ms is not None else scene.end_ms
            if ov_start < scene.start_ms or ov_start >= scene.end_ms:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "overlays", oi, "start_ms"),
                        code="overlay_out_of_scene",
                        message=(
                            f"overlay start_ms ({ov_start} ms) must fall within scene {scene.scene_id} "
                            f"[{scene.start_ms}, {scene.end_ms})"
                        ),
                    )
                )
            if ov_end <= ov_start or ov_end > scene.end_ms:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "overlays", oi, "end_ms"),
                        code="overlay_out_of_scene",
                        message=(
                            f"overlay end_ms ({ov_end} ms) must be > start_ms ({ov_start} ms) and "
                            f"<= scene {scene.scene_id} end_ms ({scene.end_ms} ms)"
                        ),
                    )
                )
            _, y_ratio = _POSITION_TO_ANCHOR_Y[ov.position]
            if not (SAFE_TOP <= y_ratio <= SAFE_BOTTOM):
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "overlays", oi, "position"),
                        code="overlay_outside_safe_zone",
                        message=(
                            f"overlay position {ov.position!r} falls outside vertical safe zone "
                            f"({SAFE_TOP:.0%}..{SAFE_BOTTOM:.0%})"
                        ),
                    )
                )
            max_chars = max(16, int(round(_OVERLAY_MAX_CHARS[ov.type] * width_scale)))
            if ov.style and ov.style.font_size and ov.style.font_size > 96:
                max_chars = max(12, int(round(max_chars * (96.0 / ov.style.font_size))))
            if len(ov.text.strip()) > max_chars:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "overlays", oi, "text"),
                        code="text_exceeds_safe_zone",
                        message=(
                            f"{ov.type} overlay text ({len(ov.text.strip())} chars) exceeds safe-zone fit limit of "
                            f"{max_chars} chars for {width}x{height} canvas"
                        ),
                    )
                )

        # Music bed reference check.
        if scene.audio.music_bed_ref is not None and scene.audio.music_bed_ref not in bed_ids:
            if bed_ids:
                hint = _nearest(scene.audio.music_bed_ref, sorted(bed_ids))
                msg = f"unknown music_bed_ref {scene.audio.music_bed_ref!r}; nearest declared music bed is {hint!r}"
            else:
                msg = f"unknown music_bed_ref {scene.audio.music_bed_ref!r}; no music_beds[] declared"
            errors.append(
                ValidationIssue(
                    pointer=json_pointer("scenes", si, "audio", "music_bed_ref"),
                    code="unknown_music_bed",
                    message=msg,
                )
            )

        # SFX cues must lie inside their scene and use a supported SFX name or upload_id.
        for xi, sfx in enumerate(scene.audio.sfx):
            if not (scene.start_ms <= sfx.at_ms < scene.end_ms):
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "audio", "sfx", xi, "at_ms"),
                        code="sfx_out_of_scene",
                        message=(
                            f"SFX {sfx.name!r} at {sfx.at_ms} ms is outside scene {scene.scene_id} "
                            f"[{scene.start_ms}, {scene.end_ms})"
                        ),
                    )
                )
            if sfx.upload_id is None and normalize_storyboard_sfx(sfx.name) is None:
                hint = _nearest(sfx.name, SUPPORTED_SFX_NAMES)
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "audio", "sfx", xi, "name"),
                        code="unsupported_sfx",
                        message=(
                            f"unsupported SFX {sfx.name!r}; nearest supported option is {hint!r} "
                            f"(supported: {', '.join(SUPPORTED_SFX_NAMES)})"
                        ),
                    )
                )

        # Transition duration sanity for non-hard-cut transitions.
        tr = scene.transition_out
        if tr.type != "hard_cut":
            if si == len(sb.scenes) - 1:
                warnings.append(
                    f"scene {scene.scene_id} specifies transition_out {tr.type!r} on the final scene; "
                    "only fade_to_black/fade_to_white apply visually at end-of-video"
                )
            elif tr.duration_ms != 0 and tr.duration_ms < 100:
                errors.append(
                    ValidationIssue(
                        pointer=json_pointer("scenes", si, "transition_out", "duration_ms"),
                        code="transition_too_short",
                        message="non-hard_cut transition duration_ms must be 0 (default) or between 100 and 2000 ms",
                    )
                )

    # Scenes must cover target_duration_ms exactly.
    if sb.scenes and sb.scenes[-1].end_ms != sb.target_duration_ms:
        errors.append(
            ValidationIssue(
                pointer=json_pointer("target_duration_ms"),
                code="duration_mismatch",
                message=(
                    f"scenes end at {sb.scenes[-1].end_ms} ms, which does not match "
                    f"target_duration_ms ({sb.target_duration_ms} ms)"
                ),
            )
        )

    return errors, warnings


def _validate_tenant_resources(
    sb: Storyboard,
    *,
    db: Session,
    tenant_id: uuid.UUID,
    data_dir: Path,
    check_plan: bool = True,
) -> list[ValidationIssue]:
    """Verify tenant uploads, media library items, asset library clips, rights/provenance, and plan caps."""
    issues: list[ValidationIssue] = []

    upload_checks: list[tuple[str, str, uuid.UUID, str | None, bool]] = []
    media_checks: list[tuple[str, set[str], uuid.UUID]] = []
    asset_checks: list[tuple[str, str, bool]] = []

    has_storyboard_rights = bool(sb.provenance.rights_attested)

    for bi, bed in enumerate(sb.music_beds):
        bed_has_rights = bool(
            has_storyboard_rights or bed.rights_attestation or (bed.provenance and bed.provenance.license)
        )
        if bed.upload_id is not None:
            upload_checks.append(
                (json_pointer("music_beds", bi, "upload_id"), "audio", bed.upload_id, None, bed_has_rights)
            )
        if bed.media_id is not None:
            media_checks.append((json_pointer("music_beds", bi, "media_id"), {"music"}, bed.media_id))

    for si, scene in enumerate(sb.scenes):
        aref = scene.visual.asset_ref
        scene_has_rights = bool(
            has_storyboard_rights or aref.rights_attestation or (aref.provenance and aref.provenance.license)
        )
        base_ptr = json_pointer("scenes", si, "visual", "asset_ref")
        if aref.upload_id is not None:
            upload_checks.append(
                (base_ptr + "/upload_id", aref.kind or "visual", aref.upload_id, aref.sha256, scene_has_rights)
            )
        if aref.media_id is not None:
            media_checks.append((base_ptr + "/media_id", {"image", "clip", "logo"}, aref.media_id))
        if aref.asset_name is not None:
            asset_checks.append((base_ptr + "/asset_name", aref.asset_name, scene_has_rights))
        if aref.secondary_upload_id is not None:
            upload_checks.append(
                (base_ptr + "/secondary_upload_id", "visual", aref.secondary_upload_id, None, scene_has_rights)
            )
        if aref.secondary_asset_name is not None:
            asset_checks.append((base_ptr + "/secondary_asset_name", aref.secondary_asset_name, scene_has_rights))
        for xi, sfx in enumerate(scene.audio.sfx):
            if sfx.upload_id is not None:
                upload_checks.append(
                    (
                        json_pointer("scenes", si, "audio", "sfx", xi, "upload_id"),
                        "audio",
                        sfx.upload_id,
                        None,
                        has_storyboard_rights or scene_has_rights,
                    )
                )

    if upload_checks:
        wanted = {uid for _, _, uid, _, _ in upload_checks}
        rows = db.scalars(
            select(Upload).where(
                Upload.id.in_(wanted),
                Upload.tenant_id == tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
        ).all()
        by_id = {row.id: row for row in rows}
        for ptr, expected_kind, uid, expected_sha, has_rights in upload_checks:
            row = by_id.get(uid)
            if row is None:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="upload_not_found",
                        message="referenced upload not found or not ready for this tenant",
                    )
                )
                continue
            if expected_sha is not None and row.sha256 != expected_sha:
                issues.append(
                    ValidationIssue(
                        pointer=ptr.rsplit("/", 1)[0] + "/sha256",
                        code="digest_mismatch",
                        message="upload sha256 does not match pinned digest",
                    )
                )
            actual = upload_kind(row.filename)
            if expected_kind == "audio" and not is_audio(row.filename):
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="wrong_media_kind",
                        message="audio reference requires an audio upload",
                    )
                )
            elif expected_kind == "image" and (actual != "image" or row.container not in IMAGE_EXTENSIONS.values()):
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="wrong_media_kind",
                        message="image reference requires a PNG, JPEG, or WebP upload",
                    )
                )
            elif expected_kind == "video" and actual != "video":
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="wrong_media_kind",
                        message="video reference requires a video upload",
                    )
                )
            elif expected_kind == "visual" and actual not in ("video", "image"):
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="wrong_media_kind",
                        message="visual reference requires a video or image upload",
                    )
                )
            if not has_rights:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="missing_rights_attestation",
                        message=("referenced upload requires rights_attestation (or provenance.rights_attested=true)"),
                    )
                )

    if media_checks:
        for ptr, allowed_cats, mid in media_checks:
            try:
                item = media_library.get_item(data_dir, tenant_id, str(mid))
            except media_library.MediaLibraryError:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="media_not_found",
                        message="referenced tenant media library item not found",
                    )
                )
                continue
            if item.category not in allowed_cats:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="wrong_media_kind",
                        message=(
                            f"media library item has category {item.category!r}; "
                            f"expected one of {', '.join(sorted(allowed_cats))}"
                        ),
                    )
                )
            if not item.attestation or not item.attestation.license_basis:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="missing_rights_attestation",
                        message="media library item lacks a valid rights attestation",
                    )
                )

    if asset_checks:
        base_dir = asset_library.library_dir(data_dir, tenant_id).resolve()
        for ptr, name, has_rights in asset_checks:
            candidate = base_dir / name
            if (
                Path(name).suffix.lower() not in asset_library.VIDEO_SUFFIXES
                or not candidate.is_file()
                or candidate.is_symlink()
                or candidate.resolve().parent != base_dir
            ):
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="asset_not_found",
                        message=f"tenant asset {name!r} not found",
                    )
                )
                continue
            meta = asset_library._sidecar(candidate)
            sidecar_license = meta.get("license")
            if not has_rights and not sidecar_license:
                issues.append(
                    ValidationIssue(
                        pointer=ptr,
                        code="missing_rights_attestation",
                        message=(
                            f"tenant asset {name!r} has no sidecar license; provide rights_attestation "
                            "or set provenance.rights_attested=true"
                        ),
                    )
                )

    if check_plan:
        tenant = db.get(Tenant, tenant_id)
        if tenant is not None:
            plan = plan_for(tenant)
            if sb.target_duration_ms > plan.max_video_seconds * 1000:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("target_duration_ms"),
                        code="exceeds_plan_duration",
                        message=(
                            f"storyboard duration {sb.target_duration_ms} ms exceeds plan '{plan.name}' "
                            f"limit of {plan.max_video_seconds * 1000} ms"
                        ),
                    )
                )
            max_short = RESOLUTION_SHORT_SIDES[normalize_resolution(plan.max_export_resolution)]
            req_short = min(sb.canvas[0], sb.canvas[1])
            if req_short > max_short:
                issues.append(
                    ValidationIssue(
                        pointer=json_pointer("canvas"),
                        code="exceeds_plan_resolution",
                        message=(
                            f"canvas {sb.canvas[0]}x{sb.canvas[1]} exceeds plan '{plan.name}' "
                            f"limit of {plan.max_export_resolution} (short side <= {max_short}px)"
                        ),
                    )
                )

    return issues


def _summarize(sb: Storyboard) -> StoryboardSummary:
    speakers = {line.speaker.strip().lower() for sc in sb.scenes for line in sc.dialogue} | {
        sp.name.strip().lower() for sp in sb.speakers
    }
    return StoryboardSummary(
        title=sb.title,
        width=sb.canvas[0],
        height=sb.canvas[1],
        fps=sb.fps,
        target_duration_ms=sb.target_duration_ms,
        scene_count=len(sb.scenes),
        dialogue_line_count=sum(len(sc.dialogue) for sc in sb.scenes),
        overlay_count=sum(len(sc.overlays) for sc in sb.scenes),
        sfx_count=sum(len(sc.audio.sfx) for sc in sb.scenes),
        music_bed_count=len(sb.music_beds),
        speaker_count=len(speakers),
    )


def validate_storyboard_payload(
    raw: Any,
    *,
    db: Session | None = None,
    tenant_id: uuid.UUID | None = None,
    data_dir: Path | None = None,
    check_plan: bool = True,
) -> tuple[Storyboard | None, StoryboardValidationResult]:
    """Validate an untrusted storyboard payload and return every issue with an RFC 6901 JSON pointer."""
    if not isinstance(raw, Mapping):
        return None, StoryboardValidationResult(
            valid=False,
            errors=[ValidationIssue(pointer="", code="invalid_type", message="storyboard must be a JSON object")],
        )

    sv = raw.get("schema_version")
    if sv is not None and sv != SCHEMA_VERSION:
        return None, StoryboardValidationResult(
            valid=False,
            errors=[
                ValidationIssue(
                    pointer="/schema_version",
                    code="unsupported_schema_version",
                    message=f"unsupported schema_version {sv!r}; expected {SCHEMA_VERSION!r}",
                )
            ],
        )

    prescan_issues = _prescan_raw_choices(raw)
    prescan_ptrs = {issue.pointer for issue in prescan_issues}

    try:
        sb = Storyboard.model_validate(raw)
    except ValidationError as exc:
        issues: list[ValidationIssue] = list(prescan_issues)
        for err in exc.errors():
            ptr = json_pointer(*err["loc"])
            if ptr in prescan_ptrs:
                continue
            issues.append(ValidationIssue(pointer=ptr, code=str(err["type"]), message=str(err["msg"])))
        return None, StoryboardValidationResult(valid=False, errors=issues)

    errors, warnings = _validate_semantics(sb)
    if db is not None and tenant_id is not None:
        root = data_dir if data_dir is not None else get_settings().data_dir
        errors.extend(_validate_tenant_resources(sb, db=db, tenant_id=tenant_id, data_dir=root, check_plan=check_plan))

    return sb, StoryboardValidationResult(
        valid=not errors,
        schema_version=sb.schema_version,
        errors=errors,
        warnings=warnings,
        summary=_summarize(sb),
    )


# ---------- Deterministic Compiler: Storyboard -> RenderSpec v1 ----------


def _overlay_defaults(ov_type: OverlayType) -> tuple[CaptionStyle, str]:
    """Return canonical Pillow CaptionStyle defaults and accent color for each overlay type."""
    if ov_type == "banner":
        return (
            CaptionStyle(
                font_size=56,
                text_color="#FFFFFF",
                stroke_color="#0B1020",
                stroke_width=4,
                box_color="#0F172AE0",
                max_width_ratio=0.88,
                y_ratio=0.14,
            ),
            "#38BDF8",
        )
    if ov_type == "stat":
        return (
            CaptionStyle(
                font_size=72,
                text_color="#FFE14D",
                stroke_color="#0B1020",
                stroke_width=6,
                box_color="#111827E6",
                max_width_ratio=0.82,
                y_ratio=0.42,
            ),
            "#FFE14D",
        )
    if ov_type == "accent_tag":
        return (
            CaptionStyle(
                font_size=40,
                text_color="#0B1020",
                stroke_color="#0B1020",
                stroke_width=0,
                box_color="#38BDF8F0",
                max_width_ratio=0.60,
                y_ratio=0.22,
            ),
            "#38BDF8",
        )
    if ov_type == "cta":
        return (
            CaptionStyle(
                font_size=58,
                text_color="#FFFFFF",
                stroke_color="#0B1020",
                stroke_width=4,
                box_color="#E11D48EB",
                max_width_ratio=0.84,
                y_ratio=0.76,
            ),
            "#E11D48",
        )
    if ov_type == "lower_third":
        return (
            CaptionStyle(
                font_size=44,
                text_color="#F8FAFC",
                stroke_color="#0B1020",
                stroke_width=3,
                box_color="#0F172AD8",
                max_width_ratio=0.84,
                y_ratio=0.73,
            ),
            "#22C55E",
        )
    # callout
    return (
        CaptionStyle(
            font_size=50,
            text_color="#FFFFFF",
            stroke_color="#0B1020",
            stroke_width=4,
            box_color="#1E293BE0",
            max_width_ratio=0.84,
            y_ratio=0.32,
        ),
        "#F59E0B",
    )


def _overlay_transform(position: OverlayPosition, width: int, height: int) -> TransformSpec:
    anchor, y_ratio = _POSITION_TO_ANCHOR_Y[position]
    margin_x = round(width * _SAFE_HORIZONTAL_MARGIN_RATIO)
    vert = anchor.split("_", 1)[0] if "_" in anchor else anchor
    horiz = anchor.split("_", 1)[1] if "_" in anchor else anchor

    dx = float(margin_x) if horiz == "left" else (-float(margin_x) if horiz == "right" else 0.0)
    if vert == "top":
        dy = float(round(height * y_ratio))
    elif vert == "bottom":
        dy = -float(round(height * (1.0 - y_ratio)))
    else:
        dy = 0.0
    return TransformSpec(anchor=anchor, x=dx, y=dy)


def _scene_motion(motion: MotionSpec) -> Motion:
    if motion.type != "none":
        return motion.type
    if motion.to_scale > motion.from_scale + 1e-3:
        return "push_in"
    if motion.to_scale < motion.from_scale - 1e-3:
        return "pull_out"
    return "none"


def _build_word_timings(text: str, start_ms: int, end_ms: int) -> list[CaptionWord]:
    words = [w for w in text.split() if w]
    if not words:
        return []
    span = max(1, end_ms - start_ms)
    weights = [max(1, len(re.sub(r"\W+", "", w)) or len(w)) for w in words]
    total_weight = sum(weights)
    out: list[CaptionWord] = []
    cursor = start_ms
    for idx, (word, wt) in enumerate(zip(words, weights, strict=True)):
        if idx == len(words) - 1:
            w_end = max(cursor + 1, end_ms)
        else:
            share = max(1, round(span * wt / total_weight))
            remaining_words = len(words) - idx - 1
            w_end = min(end_ms - remaining_words, cursor + share)
            w_end = max(cursor + 1, w_end)
        out.append(CaptionWord(text=word[:100], start_ms=cursor, end_ms=w_end))
        cursor = w_end
    return out


def _duck_gain_db(base_gain_db: float, duck_to_pct: float, *, speech_active: bool) -> float:
    if not speech_active or duck_to_pct >= 99.9:
        return round(max(-60.0, min(24.0, base_gain_db)), 3)
    if duck_to_pct <= 0.1:
        return -60.0
    duck_delta = 20.0 * math.log10(duck_to_pct / 100.0)
    return round(max(-60.0, min(24.0, base_gain_db + duck_delta)), 3)


def _visual_clip_from_ref(
    clip_id: str,
    aref: AssetRef,
    *,
    start_ms: int,
    duration_ms: int,
    motion: Motion,
    transform: TransformSpec | None,
    upload_kinds: Mapping[uuid.UUID, str] | None = None,
) -> VideoClipSpec | ImageClipSpec:
    if aref.upload_id is not None:
        inferred = aref.kind or (upload_kinds.get(aref.upload_id) if upload_kinds else None) or "video"
        if inferred == "image":
            return ImageClipSpec(
                id=clip_id,
                upload_id=aref.upload_id,
                sha256=aref.sha256,
                start_ms=start_ms,
                in_ms=0,
                out_ms=duration_ms,
                motion=motion,
                transform=transform,
            )
        return VideoClipSpec(
            id=clip_id,
            upload_id=aref.upload_id,
            sha256=aref.sha256,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            motion=motion,
            transform=transform,
        )
    if aref.asset_name is not None:
        return VideoClipSpec(
            id=clip_id,
            asset_name=aref.asset_name,
            sha256=aref.sha256,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            motion=motion,
            transform=transform,
        )
    if aref.solid_color is not None:
        return ImageClipSpec(
            id=clip_id,
            solid_color=aref.solid_color,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            motion=motion,
            transform=transform,
        )
    # generate_prompt (or media_id resolved via procedural draft fallback when no upload_id bound)
    prompt = aref.generate_prompt or f"media:{aref.media_id}"
    return ImageClipSpec(
        id=clip_id,
        provider=ProviderRef(name="procedural", kind="image", prompt=prompt[:1000]),
        start_ms=start_ms,
        in_ms=0,
        out_ms=duration_ms,
        motion=motion,
        transform=transform,
    )


def _secondary_clip_from_ref(
    clip_id: str,
    aref: AssetRef,
    *,
    start_ms: int,
    duration_ms: int,
    transform: TransformSpec,
) -> VideoClipSpec | ImageClipSpec:
    if aref.secondary_upload_id is not None:
        return VideoClipSpec(
            id=clip_id,
            upload_id=aref.secondary_upload_id,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            transform=transform,
        )
    if aref.secondary_asset_name is not None:
        return VideoClipSpec(
            id=clip_id,
            asset_name=aref.secondary_asset_name,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            transform=transform,
        )
    if aref.secondary_solid_color is not None:
        return ImageClipSpec(
            id=clip_id,
            solid_color=aref.secondary_solid_color,
            start_ms=start_ms,
            in_ms=0,
            out_ms=duration_ms,
            transform=transform,
        )
    prompt = aref.secondary_generate_prompt or aref.generate_prompt or "secondary panel"
    return ImageClipSpec(
        id=clip_id,
        provider=ProviderRef(name="procedural", kind="image", prompt=prompt[:1000]),
        start_ms=start_ms,
        in_ms=0,
        out_ms=duration_ms,
        transform=transform,
    )


def _build_motion_overlay_clip(
    clip_id: str,
    ov: OverlaySpec,
    *,
    start_ms: int,
    duration_ms: int,
    width: int,
    height: int,
    fps: int,
) -> MotionClipSpec:
    frames = max(1, round(duration_ms * fps / 1000))
    _, y_ratio = _POSITION_TO_ANCHOR_Y[ov.position]
    box_w = _even(width * 0.84)
    box_h = _even(max(96, height * 0.08))
    box_x = float(round((width - box_w) / 2))
    box_y = float(round(height * y_ratio - box_h / 2))
    default_style, _accent = _overlay_defaults(ov.type)
    bg_color = (ov.style.bg_color if ov.style and ov.style.bg_color else None) or default_style.box_color or "#0F172AE0"
    fg_color = (
        (ov.style.text_color if ov.style and ov.style.text_color else None) or default_style.text_color or "#FFFFFF"
    )
    font_size = (ov.style.font_size if ov.style and ov.style.font_size else None) or default_style.font_size

    rect_layer = RectangleLayer(
        id=f"{clip_id}_bg"[:64],
        kind="rectangle",
        start_frame=0,
        end_frame=frames,
        width=box_w,
        height=box_h,
        color=bg_color,
        keyframes=(Keyframe(frame=0, x=box_x, y=box_y, opacity=1.0),),
    )
    txt_layer = TextLayer(
        id=f"{clip_id}_txt"[:64],
        kind="text",
        start_frame=0,
        end_frame=frames,
        width=max(2, box_w - 32),
        height=max(2, box_h - 16),
        color=fg_color,
        font_size=font_size,
        text=ov.text,
        keyframes=(Keyframe(frame=0, x=box_x + 16.0, y=box_y + 8.0, opacity=1.0),),
    )
    return MotionClipSpec(
        id=clip_id,
        start_ms=start_ms,
        in_ms=0,
        out_ms=duration_ms,
        background="#00000000",
        layers=(rect_layer, txt_layer),
    )


def compile_storyboard_to_render_spec(
    storyboard: Storyboard,
    *,
    seed: int = 0,
    narration_mode: Literal["espeak", "tone", "silent"] = "espeak",
    upload_kinds: Mapping[uuid.UUID, str] | None = None,
) -> RenderSpec:
    """Deterministically compile a validated ``Storyboard`` into a canonical ``RenderSpec`` v1.

    Raises ``ValueError`` if the storyboard fails semantic validation (naming nearest
    supported options for unsupported transitions, overlays, captions, or SFX).
    """
    _, validation = validate_storyboard_payload(storyboard.model_dump(mode="json"))
    if not validation.valid:
        msgs = "; ".join(f"{e.pointer or '/'}: {e.message}" for e in validation.errors)
        raise ValueError(f"storyboard validation failed: {msgs}")

    w, h = storyboard.canvas
    fps = storyboard.fps
    beds_by_id = {b.id: b for b in storyboard.music_beds}
    speakers_by_key: dict[str, SpeakerProfile] = {}
    for sp in storyboard.speakers:
        speakers_by_key[sp.id.lower()] = sp
        speakers_by_key[sp.name.lower()] = sp

    primary_visual_clips: list[VideoClipSpec | ImageClipSpec] = []
    secondary_visual_clips: list[VideoClipSpec | ImageClipSpec] = []
    text_overlay_clips: list[TextClipSpec] = []
    motion_overlay_clips: list[MotionClipSpec] = []
    caption_clips: list[CaptionClipSpec] = []
    narration_clips: list[AudioClipSpec] = []
    music_clips: list[AudioClipSpec] = []
    sfx_clips: list[AudioClipSpec] = []
    transitions: list[TransitionSpec] = []

    chosen_caption_preset: CaptionPreset | None = None

    for si, scene in enumerate(storyboard.scenes):
        sc_tag = f"sc{si + 1:02d}"
        dur = scene.duration_ms
        motion = _scene_motion(scene.visual.motion)

        # Layout & crop transforms for primary + optional secondary visual tracks.
        crop = scene.visual.crop
        if scene.visual.layout == "split_left_right":
            half_w = _even(w / 2)
            primary_tf: TransformSpec | None = TransformSpec(width=half_w, height=h, anchor="center_left", crop=crop)
            secondary_tf = TransformSpec(width=w - half_w, height=h, anchor="center_right")
            secondary_visual_clips.append(
                _secondary_clip_from_ref(
                    f"{sc_tag}_split_r",
                    scene.visual.asset_ref,
                    start_ms=scene.start_ms,
                    duration_ms=dur,
                    transform=secondary_tf,
                )
            )
        elif scene.visual.layout == "picture_in_picture":
            primary_tf = TransformSpec(crop=crop) if crop is not None else None
            pip_w = _even(w * 0.36)
            pip_h = _even(h * 0.24)
            pip_tf = TransformSpec(
                width=pip_w,
                height=pip_h,
                anchor="top_right",
                x=-float(round(w * _SAFE_HORIZONTAL_MARGIN_RATIO)),
                y=float(round(h * (SAFE_TOP + 0.04))),
            )
            secondary_visual_clips.append(
                _secondary_clip_from_ref(
                    f"{sc_tag}_pip",
                    scene.visual.asset_ref,
                    start_ms=scene.start_ms,
                    duration_ms=dur,
                    transform=pip_tf,
                )
            )
        else:
            primary_tf = TransformSpec(crop=crop) if crop is not None else None

        primary_visual_clips.append(
            _visual_clip_from_ref(
                f"{sc_tag}_vis",
                scene.visual.asset_ref,
                start_ms=scene.start_ms,
                duration_ms=dur,
                motion=motion,
                transform=primary_tf,
                upload_kinds=upload_kinds,
            )
        )

        # Overlays -> TextClipSpec (default) or MotionClipSpec (when style.use_motion=True).
        for oi, ov in enumerate(scene.overlays):
            ov_start = ov.start_ms if ov.start_ms is not None else scene.start_ms
            ov_end = ov.end_ms if ov.end_ms is not None else scene.end_ms
            ov_dur = ov_end - ov_start
            ov_id = f"{sc_tag}_ov{oi + 1}"
            if ov.style and ov.style.use_motion:
                motion_overlay_clips.append(
                    _build_motion_overlay_clip(
                        ov_id, ov, start_ms=ov_start, duration_ms=ov_dur, width=w, height=h, fps=fps
                    )
                )
            else:
                base_style, _accent = _overlay_defaults(ov.type)
                _, y_ratio = _POSITION_TO_ANCHOR_Y[ov.position]
                updates: dict[str, Any] = {"y_ratio": y_ratio}
                if ov.style is not None:
                    if ov.style.text_color is not None:
                        updates["text_color"] = ov.style.text_color
                    if ov.style.bg_color is not None:
                        updates["box_color"] = ov.style.bg_color
                    if ov.style.font_size is not None:
                        updates["font_size"] = ov.style.font_size
                text_style = base_style.model_copy(update=updates)
                text_overlay_clips.append(
                    TextClipSpec(
                        id=ov_id,
                        text=ov.text,
                        role="text",
                        style=text_style,
                        transform=_overlay_transform(ov.position, w, h),
                        start_ms=ov_start,
                        in_ms=0,
                        out_ms=ov_dur,
                    )
                )

        # Dialogue -> word-timed CaptionClipSpec + narration AudioClipSpec.
        if scene.dialogue:
            if scene.captions.enabled and chosen_caption_preset is None:
                cstyle = normalize_caption_style(scene.captions.style) or "bounce"
                chosen_caption_preset = CaptionPreset(style=cstyle, emoji=scene.captions.emoji)

            weights = [max(1, len(line.text.split())) for line in scene.dialogue]
            total_w = sum(weights)
            cursor = scene.start_ms
            for di, (line, wt) in enumerate(zip(scene.dialogue, weights, strict=True)):
                if di == len(scene.dialogue) - 1:
                    line_end = scene.end_ms
                else:
                    share = max(1, round(dur * wt / total_w))
                    remaining = len(scene.dialogue) - di - 1
                    line_end = max(cursor + 1, min(scene.end_ms - remaining, cursor + share))
                line_dur = max(1, line_end - cursor)

                if scene.captions.enabled:
                    cap_text = line.text[:200]
                    caption_clips.append(
                        CaptionClipSpec(
                            id=f"{sc_tag}_cap{di + 1}",
                            text=cap_text,
                            words=_build_word_timings(cap_text, cursor, line_end),
                            start_ms=cursor,
                            in_ms=0,
                            out_ms=line_dur,
                        )
                    )

                sp = speakers_by_key.get(line.speaker.strip().lower())
                voice = line.voice or (sp.voice if sp else None) or "en-us"
                if narration_mode == "espeak":
                    narration_clips.append(
                        AudioClipSpec(
                            id=f"{sc_tag}_vo{di + 1}",
                            provider=ProviderRef(
                                name="espeak",
                                kind="tts",
                                prompt=line.text[:1000],
                                voice=voice,
                            ),
                            start_ms=cursor,
                            in_ms=0,
                            out_ms=line_dur,
                            gain_db=0.0,
                        )
                    )
                elif narration_mode == "tone":
                    narration_clips.append(
                        AudioClipSpec(
                            id=f"{sc_tag}_vo{di + 1}",
                            tone_hz=330.0 + (di % 4) * 35.0,
                            start_ms=cursor,
                            in_ms=0,
                            out_ms=line_dur,
                            gain_db=-10.0,
                            fade_in_ms=min(20, line_dur // 4),
                            fade_out_ms=min(20, line_dur // 4),
                        )
                    )
                else:
                    narration_clips.append(
                        AudioClipSpec(
                            id=f"{sc_tag}_vo{di + 1}",
                            silence=True,
                            start_ms=cursor,
                            in_ms=0,
                            out_ms=line_dur,
                        )
                    )
                cursor = line_end

        # Music bed slice for this scene with deterministic speech ducking.
        if scene.audio.music_bed_ref is not None:
            bed = beds_by_id[scene.audio.music_bed_ref]
            speech_active = bool(scene.dialogue)
            effective_gain = _duck_gain_db(bed.gain_db, scene.audio.duck_to_pct, speech_active=speech_active)
            fade = min(40, dur // 6)
            if bed.upload_id is not None:
                music_clips.append(
                    AudioClipSpec(
                        id=f"{sc_tag}_bed",
                        upload_id=bed.upload_id,
                        start_ms=scene.start_ms,
                        in_ms=scene.start_ms,
                        out_ms=scene.end_ms,
                        gain_db=effective_gain,
                        fade_in_ms=fade,
                        fade_out_ms=fade,
                    )
                )
            elif bed.tone_hz is not None:
                music_clips.append(
                    AudioClipSpec(
                        id=f"{sc_tag}_bed",
                        tone_hz=bed.tone_hz,
                        start_ms=scene.start_ms,
                        in_ms=0,
                        out_ms=dur,
                        gain_db=effective_gain,
                        fade_in_ms=fade,
                        fade_out_ms=fade,
                    )
                )
            else:
                music_clips.append(
                    AudioClipSpec(
                        id=f"{sc_tag}_bed",
                        provider=ProviderRef(
                            name="procedural",
                            kind="music",
                            prompt=bed.file or bed.id,
                            params={"bpm": bed.bpm} if bed.bpm is not None else {},
                        ),
                        start_ms=scene.start_ms,
                        in_ms=0,
                        out_ms=dur,
                        gain_db=effective_gain,
                        fade_in_ms=fade,
                        fade_out_ms=fade,
                    )
                )

        # SFX cues at exact absolute timestamps.
        for xi, sfx in enumerate(scene.audio.sfx):
            canon_sfx = normalize_storyboard_sfx(sfx.name) or "ui_click"
            default_dur_ms = int(round(SFX_DEFAULT_DURATION_S.get(canon_sfx, 0.25) * 1000))
            requested_dur = sfx.duration_ms if sfx.duration_ms is not None else default_dur_ms
            avail_ms = max(40, storyboard.target_duration_ms - sfx.at_ms)
            sfx_dur = min(requested_dur, avail_ms)
            sfx_fade = min(15, sfx_dur // 4)
            if sfx.upload_id is not None:
                sfx_clips.append(
                    AudioClipSpec(
                        id=f"{sc_tag}_sfx{xi + 1}",
                        upload_id=sfx.upload_id,
                        start_ms=sfx.at_ms,
                        in_ms=0,
                        out_ms=sfx_dur,
                        gain_db=sfx.gain_db,
                        fade_in_ms=sfx_fade,
                        fade_out_ms=sfx_fade,
                    )
                )
            else:
                # Deterministic frequency-tagged impulse matching film_sfx.SFX_DEFAULT_PITCH_HZ.
                pitch_hz = float(
                    SFX_DEFAULT_PITCH_HZ.get(sfx.name.lower(), SFX_DEFAULT_PITCH_HZ.get(canon_sfx, 1200.0))
                )
                sfx_clips.append(
                    AudioClipSpec(
                        id=f"{sc_tag}_sfx{xi + 1}",
                        tone_hz=pitch_hz,
                        start_ms=sfx.at_ms,
                        in_ms=0,
                        out_ms=sfx_dur,
                        gain_db=sfx.gain_db,
                        fade_in_ms=min(5, sfx_dur // 6),
                        fade_out_ms=sfx_fade,
                    )
                )

        # Transition to next scene mapped to canonical Xfade / CutFx.
        if si < len(storyboard.scenes) - 1:
            tr = scene.transition_out
            xfade_name = STORYBOARD_TRANSITION_MAP.get(tr.type)
            if xfade_name is not None:
                next_dur = storyboard.scenes[si + 1].duration_ms
                max_safe = max(100, min(2000, dur // 2, next_dur // 2))
                req_ms = tr.duration_ms if tr.duration_ms >= 100 else 400
                tr_ms = max(100, min(req_ms, max_safe))
                transitions.append(TransitionSpec(at_ms=scene.end_ms, name=xfade_name, duration_ms=tr_ms))

    tracks: list[TrackSpec] = [TrackSpec(id="visuals", kind="video", z_index=0, clips=primary_visual_clips)]
    if secondary_visual_clips:
        tracks.append(TrackSpec(id="visuals_secondary", kind="video", z_index=2, clips=secondary_visual_clips))
    if text_overlay_clips:
        tracks.append(TrackSpec(id="overlays", kind="text", z_index=20, clips=text_overlay_clips))
    if motion_overlay_clips:
        tracks.append(TrackSpec(id="overlays_motion", kind="motion", z_index=22, clips=motion_overlay_clips))
    if caption_clips:
        tracks.append(TrackSpec(id="captions", kind="caption", z_index=30, clips=caption_clips))
    if narration_clips:
        tracks.append(TrackSpec(id="narration", kind="audio", z_index=0, clips=narration_clips))
    if music_clips:
        tracks.append(TrackSpec(id="music_bed", kind="audio", z_index=0, clips=music_clips))
    if sfx_clips:
        tracks.append(TrackSpec(id="sfx", kind="audio", z_index=0, clips=sfx_clips))

    # Guarantee an audio track so rendered MP4 always carries an AAC stream.
    if not (narration_clips or music_clips or sfx_clips):
        tracks.append(
            TrackSpec(
                id="audio_silence",
                kind="audio",
                z_index=0,
                clips=[
                    AudioClipSpec(
                        id="silence_bed",
                        silence=True,
                        start_ms=0,
                        in_ms=0,
                        out_ms=storyboard.target_duration_ms,
                    )
                ],
            )
        )

    return RenderSpec(
        schema_version="1",
        name=storyboard.title,
        seed=seed,
        output=OutputSpec(
            width=w,
            height=h,
            fps=fps,
            format="mp4",
            background="#0B1020",
            audio_sample_rate=44100,
            audio_channels=2,
        ),
        duration_ms=storyboard.target_duration_ms,
        tracks=tracks,
        transitions=transitions,
        caption_preset=chosen_caption_preset,
    )


# ---------- Markdown & CSV Scene-Table Import / Export ----------


def format_timecode(ms: int) -> str:
    """Format milliseconds as ``M:SS`` or ``M:SS.s`` (up to ms precision when non-zero)."""
    total_s, rem_ms = divmod(max(0, ms), 1000)
    minutes, seconds = divmod(total_s, 60)
    if rem_ms == 0:
        return f"{minutes}:{seconds:02d}"
    frac = f"{rem_ms:03d}".rstrip("0")
    return f"{minutes}:{seconds:02d}.{frac}"


_TIMECODE_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?$|^(?:(\d+):)?(\d{1,2})(?:\.(\d{1,3}))?$")


def parse_timecode_ms(text: str) -> int:
    """Parse ``M:SS``, ``M:SS.s``, ``HH:MM:SS.mmm``, or seconds ``12.5s`` into milliseconds."""
    s = text.strip().rstrip("sS")
    parts = s.split(":")
    try:
        if len(parts) == 1:
            return round(float(parts[0]) * 1000)
        if len(parts) == 2:
            return round((int(parts[0]) * 60 + float(parts[1])) * 1000)
        if len(parts) == 3:
            return round((int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])) * 1000)
    except ValueError as exc:
        raise ValueError(f"invalid timecode {text!r}") from exc
    raise ValueError(f"invalid timecode {text!r}")


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", "<br>")


def _unescape_md_cell(text: str) -> str:
    return text.replace("<br>", "\n").replace("\\|", "|").strip()


def _format_dialogue_cell(lines: list[DialogueLine]) -> str:
    if not lines:
        return "—"
    parts = []
    for line in lines:
        tag = "VO" if line.kind == "voiceover" else "DLG"
        parts.append(f"{line.speaker} ({tag}): {line.text}")
    return "; ".join(parts)


def _format_visual_cell(visual: VisualSpec) -> str:
    ref = visual.asset_ref
    if ref.upload_id is not None:
        src = f"upload:{ref.upload_id}"
    elif ref.media_id is not None:
        src = f"media:{ref.media_id}"
    elif ref.asset_name is not None:
        src = f"asset:{ref.asset_name}"
    elif ref.solid_color is not None:
        src = f"color:{ref.solid_color}"
    else:
        src = f"prompt:{ref.generate_prompt}"

    layout_label = {
        "full": "full-frame",
        "split_left_right": "split-screen",
        "picture_in_picture": "pip",
    }[visual.layout]

    parts = [src, layout_label]
    if visual.crop is not None:
        c = visual.crop
        if c.width is not None and c.height is not None:
            parts.append(f"crop:{c.x or 0},{c.y or 0},{c.width}x{c.height}")
        else:
            parts.append(f"crop:{c.top or 0:.2f},{c.bottom or 0:.2f},{c.left or 0:.2f},{c.right or 0:.2f}")
    m = visual.motion
    if m.type != "none" or abs(m.from_scale - 1.0) > 1e-3 or abs(m.to_scale - 1.0) > 1e-3:
        m_label = m.type.replace("_", "-")
        parts.append(f"{m_label} {m.from_scale:.2f}x->{m.to_scale:.2f}x")
    return "; ".join(parts)


def _format_overlays_cell(scene: Scene) -> str:
    parts: list[str] = []
    for ov in scene.overlays:
        timing = ""
        if ov.start_ms is not None or ov.end_ms is not None:
            s = format_timecode(ov.start_ms if ov.start_ms is not None else scene.start_ms)
            e = format_timecode(ov.end_ms if ov.end_ms is not None else scene.end_ms)
            timing = f" ({s}-{e})"
        parts.append(f"[{ov.type}@{ov.position}{timing}] {ov.text}")
    if scene.captions.enabled:
        parts.append(f"captions:{scene.captions.style}")
    else:
        parts.append("captions:off")
    return "; ".join(parts)


def _format_audio_cell(scene: Scene, beds: Mapping[str, MusicBed]) -> str:
    parts: list[str] = []
    if scene.audio.music_bed_ref and scene.audio.music_bed_ref in beds:
        bed = beds[scene.audio.music_bed_ref]
        label = bed.file or bed.id
        bpm_s = f", {bed.bpm:g} BPM" if bed.bpm is not None else ""
        parts.append(f"music:{bed.id}={label}{bpm_s}, duck {scene.audio.duck_to_pct:g}%")
    for sfx in scene.audio.sfx:
        gain_s = f" ({sfx.gain_db:g}dB)" if abs(sfx.gain_db - (-6.0)) > 1e-3 else ""
        parts.append(f"sfx:{sfx.name}@{format_timecode(sfx.at_ms)}{gain_s}")
    return "; ".join(parts) if parts else "—"


def _format_transition_cell(tr: TransitionOut) -> str:
    label = tr.type.replace("_", " ")
    if tr.type == "hard_cut" or tr.duration_ms == 0:
        return label
    return f"{label} ({tr.duration_ms}ms)"


def storyboard_to_rows(sb: Storyboard) -> list[list[str]]:
    beds = {b.id: b for b in sb.music_beds}
    rows: list[list[str]] = []
    for sc in sb.scenes:
        tc = f"{format_timecode(sc.start_ms)}-{format_timecode(sc.end_ms)}"
        rows.append(
            [
                sc.scene_id,
                tc,
                _format_dialogue_cell(sc.dialogue),
                _format_visual_cell(sc.visual),
                _format_overlays_cell(sc),
                _format_audio_cell(sc, beds),
                _format_transition_cell(sc.transition_out),
            ]
        )
    return rows


def export_storyboard_markdown(sb: Storyboard) -> str:
    """Export a ``Storyboard`` as the owner's 7-column Markdown production table."""
    lines = [
        f"# {sb.title}",
        "",
        (
            f"<!-- storyboard: canvas={sb.canvas[0]}x{sb.canvas[1]} fps={sb.fps} "
            f"target_duration_ms={sb.target_duration_ms} -->"
        ),
        "",
        "| " + " | ".join(TABLE_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in TABLE_COLUMNS) + " |",
    ]
    for row in storyboard_to_rows(sb):
        lines.append("| " + " | ".join(_escape_md_cell(cell) for cell in row) + " |")
    return "\n".join(lines) + "\n"


def export_storyboard_csv(sb: Storyboard) -> str:
    """Export a ``Storyboard`` as the owner's 7-column CSV production table."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(TABLE_COLUMNS)
    for row in storyboard_to_rows(sb):
        writer.writerow(row)
    return buf.getvalue()


def _split_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in stripped:
        if escaped:
            cur.append("\\" + ch if ch != "|" else "|")
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append(_unescape_md_cell("".join(cur)))
            cur = []
        else:
            cur.append(ch)
    cells.append(_unescape_md_cell("".join(cur)))
    return cells


def _parse_dialogue_cell(cell: str) -> list[DialogueLine]:
    raw = cell.strip()
    if not raw or raw in ("-", "—", "none", "None", "(none)"):
        return []
    out: list[DialogueLine] = []
    for seg in re.split(r";|\n", raw):
        seg = seg.strip()
        if not seg:
            continue
        m = re.match(
            r"^(?:\[(VO|DLG|VOICEOVER|DIALOGUE)\]\s*)?([^:()]{1,80}?)(?:\s*\((VO|DLG|voiceover|dialogue)\))?\s*:\s*(.+)$",
            seg,
            re.I,
        )
        if m:
            tag = (m.group(1) or m.group(3) or "VO").upper()
            kind: DialogueKind = "dialogue" if tag in ("DLG", "DIALOGUE") else "voiceover"
            speaker = m.group(2).strip()
            text = m.group(4).strip().strip('"').strip("'")
            if text:
                out.append(DialogueLine(speaker=speaker, text=text, kind=kind))
        else:
            out.append(DialogueLine(speaker="Narrator", text=seg.strip('"').strip("'"), kind="voiceover"))
    return out


def _parse_visual_cell(cell: str) -> VisualSpec:
    parts = [p.strip() for p in re.split(r";|\n", cell.strip()) if p.strip()]
    layout: VisualLayout = "full"
    crop: CropSpec | None = None
    motion = MotionSpec()
    asset_kwargs: dict[str, Any] = {}
    prompt_fallback: list[str] = []

    for part in parts:
        low = part.lower()
        if low.startswith("upload:"):
            asset_kwargs["upload_id"] = uuid.UUID(part.split(":", 1)[1].strip())
        elif low.startswith("media:"):
            asset_kwargs["media_id"] = uuid.UUID(part.split(":", 1)[1].strip())
        elif low.startswith("asset:"):
            asset_kwargs["asset_name"] = part.split(":", 1)[1].strip()
        elif low.startswith("color:"):
            asset_kwargs["solid_color"] = part.split(":", 1)[1].strip()
        elif low.startswith("prompt:"):
            asset_kwargs["generate_prompt"] = part.split(":", 1)[1].strip()
        elif low in ("split-screen", "split_screen", "split_left_right", "split screen"):
            layout = "split_left_right"
        elif low in ("pip", "picture-in-picture", "picture_in_picture", "picture in picture"):
            layout = "picture_in_picture"
        elif low in ("full", "full-frame", "full frame"):
            layout = "full"
        elif low.startswith("crop:"):
            cval = part.split(":", 1)[1].strip()
            nums = [x.strip() for x in cval.split(",")]
            if len(nums) == 3 and "x" in nums[2].lower():
                cw, ch = nums[2].lower().split("x", 1)
                crop = CropSpec(x=int(nums[0]), y=int(nums[1]), width=int(cw), height=int(ch))
            elif len(nums) == 4:
                crop = CropSpec(top=float(nums[0]), bottom=float(nums[1]), left=float(nums[2]), right=float(nums[3]))
        else:
            # Check motion pattern e.g. "push-in 1.0x->1.12x" or "zoom_in 1.0->1.15" or "pan-left"
            mm = re.match(
                r"^(push[-_ ]?in|pull[-_ ]?out|zoom[-_ ]?in|zoom[-_ ]?out|pan[-_ ]?left|pan[-_ ]?right|parallax|none)"
                r"(?:\s+(\d+(?:\.\d+)?)x?\s*(?:->|to)\s*(\d+(?:\.\d+)?)x?)?$",
                low,
            )
            if mm:
                mtype_norm = mm.group(1).replace("-", "_").replace(" ", "_")
                f_sc = float(mm.group(2)) if mm.group(2) else 1.0
                t_sc = float(mm.group(3)) if mm.group(3) else (1.12 if mtype_norm in ("push_in", "zoom_in") else 1.0)
                motion = MotionSpec(type=mtype_norm, from_scale=f_sc, to_scale=t_sc)  # type: ignore[arg-type]
            else:
                prompt_fallback.append(part)

    if not asset_kwargs:
        prompt_text = "; ".join(prompt_fallback).strip() or "studio visual"
        asset_kwargs["generate_prompt"] = prompt_text

    return VisualSpec(asset_ref=AssetRef(**asset_kwargs), layout=layout, crop=crop, motion=motion)


def _parse_overlays_cell(cell: str) -> tuple[list[OverlaySpec], SceneCaptions]:
    overlays: list[OverlaySpec] = []
    captions = SceneCaptions(style="bounce", enabled=True)
    raw = cell.strip()
    if not raw or raw in ("-", "—", "none"):
        return overlays, captions

    for seg in re.split(r";|\n", raw):
        seg = seg.strip()
        if not seg:
            continue
        low = seg.lower()
        if low.startswith("captions:") or low.startswith("caption:"):
            val = seg.split(":", 1)[1].strip()
            if val.lower() in ("off", "none", "false"):
                captions = SceneCaptions(style="classic", enabled=False)
            else:
                norm = normalize_caption_style(val) or val.lower()
                captions = SceneCaptions(style=norm, enabled=True)
            continue
        if "bouncing word" in low and not seg.startswith("["):
            captions = SceneCaptions(style="bounce", enabled=True)
            continue
        m = re.match(
            r"^\[([^\]@()]+?)(?:@([a-z_ -]+))?(?:\s*\(([^)]+)\))?\]\s*(.+)$",
            seg,
            re.I,
        )
        if m:
            raw_type = m.group(1).strip()
            otype = normalize_overlay_type(raw_type)
            if otype is None:
                hint = _nearest(raw_type, OVERLAY_TYPES)
                raise ValueError(f"unsupported overlay type {raw_type!r}; nearest supported option is {hint!r}")
            pos_raw = (m.group(2) or "").strip().lower().replace("-", "_").replace(" ", "_")
            if not pos_raw:
                pos_raw = "lower_third" if otype == "lower_third" else ("bottom" if otype == "cta" else "top")
            if pos_raw not in OVERLAY_POSITIONS:
                hint = _nearest(pos_raw, OVERLAY_POSITIONS)
                raise ValueError(f"unsupported overlay position {pos_raw!r}; nearest supported option is {hint!r}")
            ov_start: int | None = None
            ov_end: int | None = None
            if m.group(3):
                t_parts = [p.strip() for p in re.split(r"\s*[-–]\s*", m.group(3).strip(), maxsplit=1)]
                if len(t_parts) == 2:
                    ov_start = parse_timecode_ms(t_parts[0])
                    ov_end = parse_timecode_ms(t_parts[1])
            overlays.append(
                OverlaySpec(
                    type=otype,
                    text=m.group(4).strip(),
                    position=pos_raw,  # type: ignore[arg-type]
                    start_ms=ov_start,
                    end_ms=ov_end,
                )
            )
        else:
            # Plain fallback: e.g. "top banner: LAUNCH DAY"
            colon = seg.split(":", 1)
            if len(colon) == 2:
                otype = normalize_overlay_type(colon[0].strip())
                if otype is not None:
                    pos: OverlayPosition = (
                        "lower_third" if otype == "lower_third" else ("bottom" if otype == "cta" else "top")
                    )
                    overlays.append(OverlaySpec(type=otype, text=colon[1].strip(), position=pos))
                    continue
            overlays.append(OverlaySpec(type="callout", text=seg[:140], position="center"))

    return overlays, captions


def _parse_audio_cell(
    cell: str,
    beds_by_id: dict[str, MusicBed],
) -> SceneAudio:
    raw = cell.strip()
    if not raw or raw in ("-", "—", "none"):
        return SceneAudio()

    bed_ref: str | None = None
    duck_pct = 30.0
    sfx_list: list[SfxCue] = []

    for seg in re.split(r";|\n", raw):
        seg = seg.strip()
        if not seg:
            continue
        low = seg.lower()
        if low.startswith("music:") or low.startswith("bed:"):
            body = seg.split(":", 1)[1].strip()
            # Format: "<id>=<file>, 118 BPM, duck 25%" or "<file> (118 BPM, duck 25%)"
            bpm_m = re.search(r"(\d+(?:\.\d+)?)\s*bpm", body, re.I)
            bpm = float(bpm_m.group(1)) if bpm_m else None
            duck_m = re.search(r"duck(?:ing|ed)?(?:\s+to)?\s*(\d+(?:\.\d+)?)\s*%", body, re.I)
            if duck_m:
                duck_pct = float(duck_m.group(1))
            head = re.split(r"[,(]", body, maxsplit=1)[0].strip()
            if "=" in head:
                bid, bfile = [x.strip() for x in head.split("=", 1)]
            else:
                bfile = head
                bid = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(head).stem or "bed").strip("_") or "bed_1"
            bed_ref = bid
            if bid not in beds_by_id:
                beds_by_id[bid] = MusicBed(id=bid, file=bfile, bpm=bpm)
            elif bpm is not None and beds_by_id[bid].bpm is None:
                beds_by_id[bid] = beds_by_id[bid].model_copy(update={"bpm": bpm})
        elif low.startswith("sfx:"):
            body = seg.split(":", 1)[1].strip()
            for item in body.split(","):
                item = item.strip()
                if not item:
                    continue
                m = re.match(
                    r"^([A-Za-z0-9_ -]+?)(?:@|\s+)(\d+:\d{2}(?:\.\d{1,3})?|\d+(?:\.\d+)?s?)"
                    r"(?:\s*\(([+-]?\d+(?:\.\d+)?)\s*dB\))?$",
                    item,
                    re.I,
                )
                if m:
                    name = m.group(1).strip().lower().replace(" ", "_")
                    at_ms = parse_timecode_ms(m.group(2))
                    gain = float(m.group(3)) if m.group(3) else -6.0
                    sfx_list.append(SfxCue(name=name, at_ms=at_ms, gain_db=gain))
        else:
            # Natural shorthand like "shutter clicks 0:16.5" or "duck 25%"
            duck_m = re.search(r"duck(?:ing|ed)?(?:\s+to)?\s*(\d+(?:\.\d+)?)\s*%", seg, re.I)
            if duck_m:
                duck_pct = float(duck_m.group(1))
            m = re.match(r"^([A-Za-z0-9_ -]+?)\s+(\d+:\d{2}(?:\.\d{1,3})?)$", seg)
            if m:
                sfx_list.append(
                    SfxCue(name=m.group(1).strip().lower().replace(" ", "_"), at_ms=parse_timecode_ms(m.group(2)))
                )

    return SceneAudio(music_bed_ref=bed_ref, duck_to_pct=duck_pct, sfx=sfx_list)


def _parse_transition_cell(cell: str) -> TransitionOut:
    raw = cell.strip()
    if not raw or raw in ("-", "—"):
        return TransitionOut(type="hard_cut", duration_ms=0)
    dur_m = re.search(r"\((\d+)\s*ms\)", raw, re.I)
    dur_ms = int(dur_m.group(1)) if dur_m else 0
    name_part = re.sub(r"\(\d+\s*ms\)", "", raw, flags=re.I).strip()
    norm = normalize_transition_name(name_part)
    if norm is None:
        hint = _nearest(name_part, SUPPORTED_TRANSITIONS)
        raise ValueError(f"unsupported transition {name_part!r}; nearest supported option is {hint!r}")
    if norm == "hard_cut":
        return TransitionOut(type="hard_cut", duration_ms=0)
    return TransitionOut(type=norm, duration_ms=dur_ms or 400)  # type: ignore[arg-type]


def _rows_to_storyboard(
    rows: list[list[str]],
    *,
    title: str = "Imported Storyboard",
    canvas: tuple[int, int] = VERTICAL_CANVAS,
    fps: int = 30,
) -> Storyboard:
    if not rows:
        raise ValueError("table contains no scene rows")
    beds_by_id: dict[str, MusicBed] = {}
    scenes: list[Scene] = []
    for idx, row in enumerate(rows):
        if len(row) < 7:
            raise ValueError(f"row {idx + 1}: expected 7 columns ({', '.join(TABLE_COLUMNS)}), got {len(row)}")
        scene_id = row[0].strip().upper()
        if not _SCENE_ID_RE.fullmatch(scene_id):
            scene_id = f"SC-{idx + 1:02d}"
        tc_parts = [p.strip() for p in re.split(r"\s*[-–]\s*", row[1].strip(), maxsplit=1)]
        if len(tc_parts) != 2:
            raise ValueError(f"row {idx + 1} ({scene_id}): invalid Timecode range {row[1]!r}; expected start-end")
        start_ms = parse_timecode_ms(tc_parts[0])
        end_ms = parse_timecode_ms(tc_parts[1])
        dialogue = _parse_dialogue_cell(row[2])
        visual = _parse_visual_cell(row[3])
        overlays, captions = _parse_overlays_cell(row[4])
        audio = _parse_audio_cell(row[5], beds_by_id)
        transition_out = _parse_transition_cell(row[6])
        scenes.append(
            Scene(
                scene_id=scene_id,
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=dialogue,
                visual=visual,
                overlays=overlays,
                captions=captions,
                audio=audio,
                transition_out=transition_out,
            )
        )
    target_duration_ms = max(sc.end_ms for sc in scenes)
    return Storyboard(
        schema_version="1",
        title=title,
        canvas=canvas,
        fps=fps,
        target_duration_ms=target_duration_ms,
        scenes=scenes,
        music_beds=list(beds_by_id.values()),
        provenance=StoryboardProvenance(source="table_import", license="tenant-owned"),
    )


def import_storyboard_markdown(
    markdown: str,
    *,
    title: str | None = None,
    canvas: tuple[int, int] | None = None,
    fps: int | None = None,
) -> Storyboard:
    """Parse a 7-column Markdown production table into a ``Storyboard``."""
    detected_title = title
    detected_canvas = canvas or VERTICAL_CANVAS
    detected_fps = fps or 30
    table_lines: list[str] = []

    for line in markdown.splitlines():
        s = line.strip()
        if detected_title is None and s.startswith("# "):
            detected_title = s[2:].strip()
        meta_m = re.search(r"<!--\s*storyboard:\s*canvas=(\d+)x(\d+)\s+fps=(\d+)", s)
        if meta_m:
            if canvas is None:
                detected_canvas = (int(meta_m.group(1)), int(meta_m.group(2)))
            if fps is None:
                detected_fps = int(meta_m.group(3))
        if s.startswith("|") and s.endswith("|"):
            table_lines.append(s)

    if len(table_lines) < 3:
        raise ValueError("markdown input must contain a 7-column header, separator row, and at least one scene row")

    header = _split_md_row(table_lines[0])
    if len(header) < 7:
        raise ValueError(f"markdown table header must have 7 columns; got {len(header)}")

    rows: list[list[str]] = []
    for raw_line in table_lines[1:]:
        cells = _split_md_row(raw_line)
        if all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in cells if c.strip()):
            continue
        rows.append(cells)

    return _rows_to_storyboard(
        rows,
        title=detected_title or "Imported Storyboard",
        canvas=detected_canvas,
        fps=detected_fps,
    )


def import_storyboard_csv(
    csv_text: str,
    *,
    title: str = "Imported Storyboard",
    canvas: tuple[int, int] = VERTICAL_CANVAS,
    fps: int = 30,
) -> Storyboard:
    """Parse a 7-column CSV production table into a ``Storyboard``."""
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    all_rows = [row for row in reader if any(cell.strip() for cell in row)]
    if len(all_rows) < 2:
        raise ValueError("CSV input must contain a header row and at least one scene row")
    header = [c.strip().lower() for c in all_rows[0]]
    if len(header) < 7 or "scene" not in header[0]:
        raise ValueError(f"CSV header must match the 7 storyboard columns: {', '.join(TABLE_COLUMNS)}")
    return _rows_to_storyboard(all_rows[1:], title=title, canvas=canvas, fps=fps)


# ---------- Draft-Tier Agent / Script Planner (Zero Paid Calls) ----------


def draft_storyboard_from_brief(
    *,
    title: str,
    brief: str | None = None,
    script: str | None = None,
    canvas: tuple[int, int] = VERTICAL_CANVAS,
    fps: int = 30,
    target_duration_ms: int | None = None,
    speaker: str = "Narrator",
    caption_style: str = "bounce",
    music_bpm: float = 116.0,
    duck_to_pct: float = 25.0,
) -> Storyboard:
    """Draft a complete, valid ``Storyboard`` from a brief or script using deterministic offline logic.

    Reuses ``video_studio.script_text`` for scene/note/sentence parsing and makes ZERO paid model calls.
    """
    if not (brief and brief.strip()) and not (script and script.strip()):
        raise ValueError("provide either brief or script to draft a storyboard")

    cstyle = normalize_caption_style(caption_style)
    if cstyle is None:
        hint = _nearest(caption_style, sorted(CAPTION_STYLE_SPECS))
        raise ValueError(f"unknown caption style {caption_style!r}; nearest supported option is {hint!r}")

    scene_blocks: list[tuple[list[str], str]] = []
    if script and script.strip():
        parsed = script_text.parse_script(script)
        grouped: dict[int, list[str]] = {}
        for line in parsed.lines:
            grouped.setdefault(line.scene, []).append(line.text)
        for sc_idx in sorted(grouped):
            note = parsed.notes[sc_idx] if sc_idx < len(parsed.notes) else ""
            scene_blocks.append((grouped[sc_idx], note))
    else:
        assert brief is not None
        sentences = script_text.split_sentences(brief.strip())
        if not sentences:
            sentences = [brief.strip()[:200]]
        for sent in sentences[:12]:
            scene_blocks.append(([sent], f"Cinematic studio shot illustrating: {sent[:120]}"))

    if not scene_blocks:
        raise ValueError("could not extract any scenes from brief/script")

    # Compute deterministic per-scene durations from word counts (~150 wpm, min 2000ms per scene).
    raw_durs = [max(2000, round(sum(len(s.split()) for s in sents) * 400)) for sents, _ in scene_blocks]
    total_ms = target_duration_ms if target_duration_ms is not None else sum(raw_durs)
    if total_ms < len(scene_blocks) * 1000:
        total_ms = len(scene_blocks) * 1000

    # Scale raw durations proportionally to sum cleanly to target_duration_ms.
    raw_sum = sum(raw_durs)
    scaled_durs: list[int] = []
    assigned = 0
    for idx, d in enumerate(raw_durs):
        if idx == len(raw_durs) - 1:
            scaled_durs.append(max(500, total_ms - assigned))
        else:
            part = max(500, round(total_ms * d / raw_sum))
            remaining_min = (len(raw_durs) - idx - 1) * 500
            part = min(part, total_ms - assigned - remaining_min)
            scaled_durs.append(part)
            assigned += part

    bed_id = "bed_main"
    music_beds = [
        MusicBed(
            id=bed_id,
            file="procedural-bed.wav",
            bpm=music_bpm,
            gain_db=-14.0,
            provenance=Provenance(source="procedural", license="original work (generated)"),
        )
    ]

    motions: tuple[Motion, ...] = ("push_in", "pan_right", "zoom_in", "pull_out", "pan_left")
    transitions: tuple[StoryboardTransitionType, ...] = ("whip_pan", "cross_fade", "quick_zoom_out", "hard_cut")

    scenes: list[Scene] = []
    cursor = 0
    for idx, ((sents, note), dur) in enumerate(zip(scene_blocks, scaled_durs, strict=True)):
        start_ms = cursor
        end_ms = cursor + dur
        cursor = end_ms
        sc_id = f"SC-{idx + 1:02d}"
        m_type = motions[idx % len(motions)]
        from_sc, to_sc = (
            (1.0, 1.12) if m_type in ("push_in", "zoom_in") else ((1.12, 1.0) if m_type == "pull_out" else (1.0, 1.0))
        )
        overlays: list[OverlaySpec] = []
        if idx == 0:
            overlays.append(OverlaySpec(type="banner", text=title[:60].upper(), position="top"))
        elif idx == len(scene_blocks) - 1:
            overlays.append(OverlaySpec(type="cta", text="TRY IT TODAY", position="bottom"))
        else:
            overlays.append(OverlaySpec(type="accent_tag", text=f"STEP {idx + 1}", position="top_left"))

        sfx_cues: list[SfxCue] = []
        if idx == 0:
            sfx_cues.append(SfxCue(name="pop", at_ms=start_ms + min(200, dur // 4), gain_db=-6.0))
        elif idx == len(scene_blocks) - 1:
            sfx_cues.append(SfxCue(name="impact", at_ms=start_ms + min(150, dur // 4), gain_db=-4.0))
        else:
            sfx_cues.append(SfxCue(name="whoosh", at_ms=max(start_ms, end_ms - min(300, dur // 4)), gain_db=-7.0))

        tr_out = (
            TransitionOut(type="fade_to_black", duration_ms=min(400, dur // 3))
            if idx == len(scene_blocks) - 1
            else TransitionOut(
                type=transitions[idx % len(transitions)],
                duration_ms=0 if transitions[idx % len(transitions)] == "hard_cut" else min(350, dur // 3),
            )
        )
        visual_prompt = note or f"{title}: scene {idx + 1}"
        scenes.append(
            Scene(
                scene_id=sc_id,
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=[DialogueLine(speaker=speaker, text=s, kind="voiceover") for s in sents],
                visual=VisualSpec(
                    asset_ref=AssetRef(
                        generate_prompt=visual_prompt[:500],
                        provenance=Provenance(source="procedural", license="original work (generated)"),
                    ),
                    layout="full",
                    motion=MotionSpec(type=m_type, from_scale=from_sc, to_scale=to_sc),
                ),
                overlays=overlays,
                captions=SceneCaptions(style=cstyle, enabled=True),
                audio=SceneAudio(music_bed_ref=bed_id, duck_to_pct=duck_to_pct, sfx=sfx_cues),
                transition_out=tr_out,
            )
        )

    return Storyboard(
        schema_version="1",
        title=title,
        canvas=canvas,
        fps=fps,
        target_duration_ms=cursor,
        scenes=scenes,
        music_beds=music_beds,
        speakers=[SpeakerProfile(id="narrator", name=speaker, voice="en-us", real_person=False)],
        provenance=StoryboardProvenance(
            source="draft_planner",
            license="original work (generated)",
            generator="video_studio.storyboard.draft_storyboard_from_brief",
            rights_attested=True,
        ),
    )
