"""Canonical timeline: the single, versioned input to the renderer.

A render is a pure function of (timeline, referenced asset files). Nothing else.
"""

import math
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, Field, model_validator

TIMELINE_VERSION = "1"
REFERENCE_ANALYSIS_ONLY = "reference-analysis-only"
VERTICAL_CANVAS = (1080, 1920)
LANDSCAPE_CANVAS = (1920, 1080)
Orientation = Literal["vertical", "landscape", "square"]
CanvasDimension = Annotated[int, Field(ge=240, le=4096, multiple_of=2)]
Canvas = tuple[CanvasDimension, CanvasDimension]
Motion = Literal["none", "zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right", "parallax"]


def canvas_orientation(width: int, height: int) -> Orientation:
    """Return canonical orientation for pixel dimensions."""
    if width > height:
        return "landscape"
    if height > width:
        return "vertical"
    return "square"


def aspect_ratio_label(width: int, height: int) -> str:
    """Return simplified aspect ratio label such as '16:9', '9:16', '4:5', or '1:1'."""
    g = math.gcd(int(width), int(height)) or 1
    return f"{int(width) // g}:{int(height) // g}"


class Provenance(BaseModel):
    source: str
    license: str
    url: str | None = None
    author: str | None = None
    # Narration only: the TTS engine, voice id and speed that produced the audio.
    engine: str | None = None
    voice: str | None = None
    speed: float | None = None
    # Narration from a voiceover upload (engine "voiceover", source "upload"): that upload's id.
    upload_id: str | None = None
    # Inline ProviderRef materialization provenance (additive, optional for v1 timelines).
    provider: str | None = None
    model: str | None = None
    content_hash: str | None = None
    cached: bool | None = None
    reservation_id: str | None = None
    # Per-job visual style preset and fal.ai quality tier provenance (VS-08-012).
    visual_style: str | None = None
    quality_tier: str | None = None
    # Voice cloning / design provenance & watermarking (VS-10-006).
    ai_generated: bool | None = None
    watermark_id: str | None = None
    consent_attestation_sha256: str | None = None
    model_id: str | None = None

    def require_renderable(self) -> None:
        if REFERENCE_ANALYSIS_ONLY in (self.source, self.license):
            raise ValueError("reference-analysis-only assets cannot be rendered")


class Asset(BaseModel):
    id: str
    kind: Literal["image", "video", "audio"]
    path: str
    sha256: str
    provenance: Provenance


# A colour the renderer can draw. Refused here, because past this point a bad one only fails the job after it queued.
_COLOR = r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$"


class CaptionStyle(BaseModel):
    font_size: int = Field(default=68, ge=16, le=200)
    text_color: str = Field(default="#FFFFFF", pattern=_COLOR)
    stroke_color: str = Field(default="#000000", pattern=_COLOR)
    stroke_width: int = Field(default=6, ge=0, le=20)
    box_color: str | None = Field(default="#000000A0", pattern=_COLOR)
    max_width_ratio: float = Field(default=0.86, gt=0.2, le=1.0)
    y_ratio: float = Field(default=0.72, ge=0.0, le=1.0)


class VisualClip(BaseModel):
    type: Literal["visual"] = "visual"
    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    motion: Motion = "zoom_in"

    @model_validator(mode="before")
    @classmethod
    def _check_source_offset(cls, data: object) -> object:
        # The visual renderer reads from frame zero. Preserve the v1 payload for
        # an explicit zero, but never silently render a different part of a clip.
        if isinstance(data, Mapping):
            for field in ("source_start_ms", "source_offset_ms", "offset_ms"):
                if field in data and (type(data[field]) is not int or data[field] != 0):
                    raise ValueError(f"{field}: visual clips require a zero source offset")
        return data


class AudioClip(BaseModel):
    type: Literal["audio"] = "audio"
    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    gain_db: float = 0.0


class CaptionWord(BaseModel):
    """When one word of a caption is spoken, in output time."""

    text: str = Field(min_length=1, max_length=100)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)


class Caption(BaseModel):
    type: Literal["caption"] = "caption"
    text: str = Field(min_length=1, max_length=200)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    # Word timings from speech recognition; when absent a caption preset spreads the cue's time over its words.
    words: list[CaptionWord] | None = None


class Card(BaseModel):
    """A template-independent text card drawn over the video: the medical disclaimer, the closing sources list, or
    short on-screen text (the hook, a key number) placed by the director pipeline.

    Its look is fixed by the renderer (not the template's caption style) so every template shows it the same way.
    """

    type: Literal["card"] = "card"
    role: Literal["disclaimer", "sources", "text"]
    heading: str = Field(default="", max_length=80)
    lines: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=12)
    footer: str = Field(default="", max_length=120)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)

    def srt_text(self) -> str:
        body = f"{self.heading}: {', '.join(self.lines)}." if self.lines else self.heading
        return " ".join(p for p in (self.footer, body) if p).strip()


Item = Annotated[VisualClip | AudioClip | Caption | Card, Field(discriminator="type")]

Blend = Literal["screen", "multiply", "overlay", "alpha"]


class EffectAsset(BaseModel):
    """A file from the effects pack (VS_EFFECTS_DIR). `path` is relative to the pack root, not the job."""

    id: str
    kind: Literal["transition", "overlay", "sfx", "music", "lut", "font"]
    path: str
    sha256: str
    duration_ms: int | None = None
    provenance: Provenance


class TransitionFx(BaseModel):
    """A transition clip blended over the picture around a scene cut."""

    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    blend: Blend
    opacity: float = Field(default=1.0, gt=0, le=1)


class OverlayFx(BaseModel):
    """A texture (grain, dust, VHS noise, film frame) or timed graphic (e.g. lower third) over the video."""

    asset_id: str
    blend: Blend
    opacity: float = Field(gt=0, le=1)
    still: bool = False
    start_ms: int | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, gt=0)


class SfxFx(BaseModel):
    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    gain_db: float = 0.0


class MusicFx(BaseModel):
    """A music bed read from `offset_ms` into the track, under the narration."""

    asset_id: str
    offset_ms: int = Field(ge=0)
    gain_db: float = -18.0
    duck: bool = True


class LutFx(BaseModel):
    asset_id: str
    strength: float = Field(default=1.0, gt=0, le=1)


# Pack-free transitions. The motion presets compile to fixed FFmpeg xfade expressions at render time.
Xfade = Literal[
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
XFADE_TRANSITIONS: tuple[str, ...] = get_args(Xfade)


class CutFx(BaseModel):
    """A plain ffmpeg xfade between two scenes, centred on the scene cut at `at_ms`. Needs no effects pack.

    The renderer shortens it to fit short scenes and ignores a cut that is not at the start of a visual clip."""

    at_ms: int = Field(gt=0)
    name: Xfade
    duration_ms: int = Field(default=500, ge=100, le=2000)


class Effects(BaseModel):
    """Effects chosen for one job. Planned once (seeded by the job), stored in the timeline, rendered as-is."""

    seed: str
    assets: list[EffectAsset]
    transitions: list[TransitionFx] = []
    overlays: list[OverlayFx] = []
    sfx: list[SfxFx] = []
    music: MusicFx | None = None
    lut: LutFx | None = None
    caption_font: str | None = None
    # Opt-in (UPS-680): move scene cuts onto the beats of the music bed. Off by default; needs a music bed.
    beat_sync: bool = False

    def covers_cut(self, at_ms: int) -> bool:
        return any(t.start_ms <= at_ms < t.start_ms + t.duration_ms for t in self.transitions)

    @model_validator(mode="after")
    def _check_refs(self) -> "Effects":
        kinds = {a.id: a.kind for a in self.assets}
        if len(kinds) != len(self.assets):
            raise ValueError("duplicate effect asset id")
        refs = [
            *((t.asset_id, "transition") for t in self.transitions),
            *((o.asset_id, "overlay") for o in self.overlays),
            *((x.asset_id, "sfx") for x in self.sfx),
            *([(self.music.asset_id, "music")] if self.music else []),
            *([(self.lut.asset_id, "lut")] if self.lut else []),
            *([(self.caption_font, "font")] if self.caption_font else []),
        ]
        for asset_id, kind in refs:
            if kinds.get(asset_id) != kind:
                raise ValueError(f"effect {asset_id} is not a known {kind} asset")
        return self

    def asset(self, asset_id: str) -> EffectAsset:
        return next(a for a in self.assets if a.id == asset_id)


class CaptionFont(BaseModel):
    """A tenant's uploaded font, copied into the job directory (`path` is relative to it)."""

    id: str
    name: str
    path: str
    sha256: str


class CaptionPreset(BaseModel):
    """A named caption style (GET /v1/caption-styles) drawn instead of the template's static captions.

    `emoji` None keeps the style's own setting."""

    style: str = Field(pattern=r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
    emoji: bool | None = None


_SAFE_GRADE_FILTER_RE = re.compile(
    r"^eq=(?:(?:contrast|brightness|saturation|gamma)=-?\d+(?:\.\d+)?(?::(?:contrast|brightness|saturation|gamma)=-?\d+(?:\.\d+)?)*)"
    r"(?:,vignette=(?:PI/\d+(?:\.\d+)?|\d+(?:\.\d+)?))?$"
)


class Timeline(BaseModel):
    version: Literal["1"] = TIMELINE_VERSION
    width: int = Field(default=VERTICAL_CANVAS[0], ge=240, le=4096)
    height: int = Field(default=VERTICAL_CANVAS[1], ge=240, le=4096)
    fps: int = Field(default=30, ge=12, le=60)
    duration_ms: int = Field(gt=0)
    assets: list[Asset]
    items: list[Item]
    caption_style: CaptionStyle = CaptionStyle()
    effects: Effects | None = None
    cuts: list[CutFx] = []
    # Optional whole-video color grade (eq + vignette) applied underneath captions.
    grade_filter: str | None = None
    # Both None (the default) keep the template's static captions in the bundled or effects-pack font.
    caption_preset: CaptionPreset | None = None
    caption_font: CaptionFont | None = None
    # Cut manifest metadata populated for uploaded-video and transcript-cut jobs (VS-08-001, VS-08-002).
    before_duration_ms: int | None = None
    after_duration_ms: int | None = None
    removed_duration_ms: int | None = None
    cut_list: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check_refs(self) -> "Timeline":
        self.require_renderable()
        if self.grade_filter is not None and not _SAFE_GRADE_FILTER_RE.fullmatch(self.grade_filter):
            raise ValueError("grade_filter must be a safe eq/vignette FFmpeg filter expression")
        ids = {a.id for a in self.assets}
        if len(ids) != len(self.assets):
            raise ValueError("duplicate asset id")
        for item in self.items:
            if item.type in ("visual", "audio") and item.asset_id not in ids:
                raise ValueError(f"unknown asset id {item.asset_id}")
            if item.start_ms + item.duration_ms > self.duration_ms:
                raise ValueError(f"{item.type} item ends after timeline duration")
        if self.effects:
            for fx in (*self.effects.transitions, *self.effects.sfx):
                if fx.start_ms + fx.duration_ms > self.duration_ms:
                    raise ValueError("effect ends after timeline duration")
        if any(c.at_ms >= self.duration_ms for c in self.cuts):
            raise ValueError("transition cut is after the timeline end")
        if self.width % 2 or self.height % 2:
            raise ValueError("width and height must be even for yuv420p")
        return self

    def require_renderable(self) -> None:
        assets = self.assets if self.effects is None else [*self.assets, *self.effects.assets]
        for asset in assets:
            asset.provenance.require_renderable()

    def visuals(self) -> list[VisualClip]:
        return sorted((i for i in self.items if i.type == "visual"), key=lambda i: i.start_ms)

    def audio(self) -> list[AudioClip]:
        return [i for i in self.items if i.type == "audio"]

    def captions(self) -> list[Caption]:
        return sorted((i for i in self.items if i.type == "caption"), key=lambda i: i.start_ms)

    def cards(self) -> list[Card]:
        return sorted((i for i in self.items if i.type == "card"), key=lambda i: i.start_ms)

    def asset(self, asset_id: str) -> Asset:
        return next(a for a in self.assets if a.id == asset_id)

    @property
    def orientation(self) -> Orientation:
        return canvas_orientation(self.width, self.height)

    @property
    def aspect_ratio(self) -> str:
        return aspect_ratio_label(self.width, self.height)

    @property
    def is_landscape(self) -> bool:
        return self.width > self.height
