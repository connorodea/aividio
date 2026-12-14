"""Video templates: frozen presets that seed caption look, motion and pacing.

A template contributes defaults to the script/timeline builder; every value can still
be overridden per render. Pacing fields drive segmentation: a caption holds for
(word_count / tts_words_per_minute * 60s) + tail_ms.
"""

from pydantic import BaseModel, Field, field_validator, model_validator

from video_studio.effects import EffectsSpec, OverlayLayer
from video_studio.timeline import (
    VERTICAL_CANVAS,
    XFADE_TRANSITIONS,
    Canvas,
    CaptionStyle,
    Motion,
    Orientation,
    Xfade,
    aspect_ratio_label,
    canvas_orientation,
)


class Template(BaseModel, frozen=True):
    """An immutable, validated preset. See TEMPLATES for the built-ins."""

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=280)
    caption_style: CaptionStyle
    canvas: Canvas = VERTICAL_CANVAS
    motion_pattern: list[Motion] = Field(min_length=1, max_length=4, description="Cycled across visual scenes")
    words_per_caption: int = Field(ge=2, le=6)
    tts_words_per_minute: int = Field(ge=130, le=200, description="Narration speed used to time captions")
    tail_ms: int = Field(ge=300, le=1500, description="Extra hold time appended to each caption")
    director_max_narration_s: int | None = Field(
        default=None,
        ge=75,
        le=180,
        description=(
            "Opt-in director narration ceiling; still bounded by the existing plan. None keeps the short default."
        ),
    )
    allows_longform: bool = Field(
        default=False,
        description="Whether this template declares support for multi-minute long-form jobs.",
    )
    max_duration_s: int | None = Field(
        default=None,
        ge=10,
        le=7200,
        description=(
            "Optional template-declared maximum video duration in seconds; always bounded by the tenant plan's "
            "max_video_seconds. None inherits the plan limit."
        ),
    )
    effects: EffectsSpec | None = Field(
        default=None,
        description="FilmFusion effects (transitions, textures, grade, font, SFX, music); need VS_EFFECTS_DIR",
    )
    transition: Xfade = Field(
        default="fade",
        description="Plain ffmpeg transition at scene cuts when the pack's transitions are not used or not available",
    )
    voice: str | None = Field(
        default=None,
        pattern=r"^[a-z][fm]_[a-z0-9]+$",
        description="Kokoro voice that fits the template's tone; None or not installed means the server voice",
    )

    def motion_for(self, scene_index: int) -> Motion:
        """Motion for the n-th visual clip; the pattern cycles over scenes."""
        return self.motion_pattern[scene_index % len(self.motion_pattern)]

    @property
    def orientation(self) -> Orientation:
        """Canvas orientation ('vertical', 'landscape', or 'square')."""
        return canvas_orientation(self.canvas[0], self.canvas[1])

    @property
    def aspect_ratio(self) -> str:
        """Simplified canvas aspect ratio label ('9:16', '16:9', etc.)."""
        return aspect_ratio_label(self.canvas[0], self.canvas[1])

    @property
    def is_landscape(self) -> bool:
        return self.canvas[0] > self.canvas[1]


# Effect presets use ids from the FilmFusion pack manifest (src/video_studio/assets/effects-manifest.json).
# FG_Transition_01_D and GE_Transition_02_D are left out: every frame is black (max luma 16), so with the
# pack's screen blend they never show and the cut looks like a hard cut.
_FILM_FLASHES = [
    "transition-encoded-filmburndarkened-2k",
    "transition-film-burn-transition-2",
    "transition-fg-transition-04-d",
    "transition-fg-transition-04-s",
    "transition-fg-transition-05-s",
    "transition-resized-60fps-transition-sfx",
]
_FILM_GATES = [
    "transition-fg-transition-02-m",
    "transition-fg-transition-03-m",
    "transition-fg-transition-04-m",
    "transition-fg-transition-06-m",
]
_GLITCHES = [
    "transition-ge-transition-01-s-top",
    "transition-ge-transition-03-s-top",
    "transition-ge-transition-05-n",
    "transition-ge-transition-05-s-top",
]
_CLICK = ["sfx-light-switch-tap-2585"]
_WHOOSH = ["sfx-resized-60fps-transition-sfx"]
_MUSIC = ["music-dark-meditations"]
_GRAIN = ["overlay-16mm-film-grain", "overlay-real-grain-scratch"]
_CINEMATIC_LUTS = [f"lut-pgs-cinematic-tones-{i:02d}" for i in range(1, 16)]
_VINTAGE_LUTS = [f"lut-vintage-lut-{i:02d}" for i in (1, 6, 10, 11)]
_VHS_LUTS = [f"lut-vintage-lut-{i:02d}" for i in (3, 8)]
_PASTEL_LUTS = [f"lut-pastel-color-grade-{i:02d}" for i in (1, 4, 8, 10, 14, 17, 20, 24, 26)]

TEMPLATES: dict[str, Template] = {
    template.id: template
    for template in (
        Template(
            id="bold",
            name="Bold",
            description=(
                "High-impact default. Large white captions with a heavy black stroke "
                "over a dark box, steady zoom, brisk 165 wpm narration."
            ),
            # equals the canonical CaptionStyle defaults (white 68px, dark box, y 0.72)
            caption_style=CaptionStyle(),
            motion_pattern=["zoom_in"],
            words_per_caption=4,
            tts_words_per_minute=165,
            tail_ms=500,
            # Light: film-flash cuts with a whoosh, a soft cinematic grade and fine grain. Captions stay DejaVu.
            effects=EffectsSpec(
                transitions=_FILM_FLASHES,
                transition_opacity=0.8,
                transition_sfx=_WHOOSH,
                sfx_gain_db=-14.0,
                overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.18)],
                luts=_CINEMATIC_LUTS,
                lut_strength=0.4,
            ),
            transition="smoothup",
        ),
        Template(
            id="minimal",
            voice="af_sky",
            name="Minimal",
            description=(
                "Clean and quiet. Smaller thin-stroked captions without a box, near-static visuals, unhurried pacing."
            ),
            caption_style=CaptionStyle(
                font_size=54,
                stroke_width=2,
                box_color=None,
                y_ratio=0.82,
            ),
            motion_pattern=["none", "none", "zoom_in"],
            words_per_caption=5,
            tts_words_per_minute=160,
            tail_ms=900,
            # Light: a soft cinematic grade and fine grain, nothing that moves.
            effects=EffectsSpec(
                transitions=_FILM_FLASHES,
                transition_opacity=0.5,
                luts=_CINEMATIC_LUTS,
                lut_strength=0.5,
                overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.2)],
            ),
            transition="fade",
        ),
        Template(
            id="karaoke",
            voice="af_bella",
            name="Karaoke",
            description=(
                "Word-by-word emphasis. Big yellow captions centred mid-frame with "
                "a thick outline, quick rhythmic pacing."
            ),
            caption_style=CaptionStyle(
                font_size=96,
                text_color="#FFE600",
                stroke_width=12,
                box_color=None,
                y_ratio=0.5,
            ),
            motion_pattern=["zoom_in", "zoom_in", "zoom_out"],
            words_per_caption=2,
            tts_words_per_minute=170,
            tail_ms=400,
            # Light: glitch cuts with a whoosh, a faded retro grade and a little scratch texture.
            effects=EffectsSpec(
                transitions=_GLITCHES,
                transition_opacity=0.9,
                transition_sfx=_WHOOSH,
                sfx_gain_db=-12.0,
                overlays=[OverlayLayer(choices=["overlay-real-grain-scratch"], opacity=0.2)],
                luts=_VHS_LUTS,
                lut_strength=0.4,
            ),
            transition="pixelize",
        ),
        Template(
            id="calm",
            voice="af_nicole",
            name="Calm",
            description=(
                "Soft and measured. Off-white captions on a translucent box, slow "
                "alternating zoom, relaxed 145 wpm narration."
            ),
            caption_style=CaptionStyle(
                font_size=60,
                text_color="#F5F5F0",
                stroke_width=4,
                box_color="#00000066",
                y_ratio=0.78,
            ),
            motion_pattern=["zoom_in", "zoom_out"],
            words_per_caption=5,
            tts_words_per_minute=145,
            tail_ms=1200,
            # Light: a pastel grade, fine grain and a quiet ducked music bed.
            effects=EffectsSpec(
                transitions=_FILM_FLASHES,
                transition_opacity=0.45,
                luts=_PASTEL_LUTS,
                lut_strength=0.6,
                overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.25)],
                fonts=["font-caviardreamsbold"],
                music=_MUSIC,
                music_gain_db=-24.0,
            ),
            transition="fade",
        ),
        Template(
            id="vintage-film",
            voice="bm_george",
            name="Vintage Film",
            description=(
                "Hand-made 16mm look. Warm faded grade, film grain and dust, film-burn and gate-slip "
                "transitions with a projector click, cream serif-style captions over a soft music bed."
            ),
            caption_style=CaptionStyle(
                font_size=72,
                text_color="#F4E9D0",
                stroke_color="#2A1A0E",
                stroke_width=7,
                box_color=None,
                y_ratio=0.74,
            ),
            motion_pattern=["zoom_in", "none", "zoom_out"],
            words_per_caption=4,
            tts_words_per_minute=155,
            tail_ms=1000,
            effects=EffectsSpec(
                transitions=_FILM_FLASHES + _FILM_GATES,
                transition_sfx=_CLICK,
                sfx_gain_db=-12.0,
                intro_sfx=_CLICK,
                overlays=[
                    OverlayLayer(choices=_GRAIN, opacity=0.55),
                    OverlayLayer(choices=["overlay-dirt-vintage-film", "overlay-damaged-film"], opacity=0.7),
                    OverlayLayer(choices=["overlay-8mm-film-frame-overlay", "overlay-8mm"], opacity=0.6),
                ],
                luts=_VINTAGE_LUTS,
                lut_strength=0.8,
                fonts=["font-juliettbold", "font-timeburnerbold"],
                music=_MUSIC,
                music_gain_db=-20.0,
            ),
            transition="fadewhite",
        ),
        Template(
            id="vhs",
            voice="am_puck",
            name="VHS Tape",
            description=(
                "Home-video nostalgia. Tape noise and grain, glitch cuts with a whoosh, a faded "
                "retro grade and chunky hot-pink captions."
            ),
            caption_style=CaptionStyle(
                font_size=96,
                text_color="#FF4FD8",
                stroke_color="#14001F",
                stroke_width=8,
                box_color=None,
                y_ratio=0.68,
            ),
            motion_pattern=["zoom_in", "zoom_in", "none"],
            words_per_caption=3,
            tts_words_per_minute=170,
            tail_ms=600,
            effects=EffectsSpec(
                transitions=_GLITCHES,
                transition_sfx=_WHOOSH,
                sfx_gain_db=-9.0,
                overlays=[
                    OverlayLayer(choices=["overlay-nostalgic-vhs-still-frame-noise"], opacity=0.5),
                    OverlayLayer(choices=["overlay-real-grain-scratch"], opacity=0.25),
                ],
                luts=_VHS_LUTS,
                lut_strength=0.5,
                fonts=["font-jumbo", "font-comicy", "font-luckiestguy"],
                music=_MUSIC,
                music_gain_db=-22.0,
            ),
            transition="hblur",
        ),
        Template(
            id="cinematic",
            voice="am_michael",
            name="Cinematic",
            description=(
                "Trailer energy. Teal-and-orange cinematic grade, fine grain, light-leak and film-flash "
                "transitions with a whoosh, bold clean captions and a ducked score."
            ),
            caption_style=CaptionStyle(
                font_size=70,
                text_color="#FFFFFF",
                stroke_color="#000000",
                stroke_width=4,
                box_color="#00000055",
                y_ratio=0.76,
            ),
            motion_pattern=["zoom_in", "zoom_out", "zoom_in", "none"],
            words_per_caption=4,
            tts_words_per_minute=160,
            tail_ms=900,
            effects=EffectsSpec(
                transitions=_FILM_FLASHES,
                transition_opacity=0.85,
                transition_sfx=_WHOOSH,
                sfx_gain_db=-11.0,
                intro_sfx=_WHOOSH,
                overlays=[OverlayLayer(choices=_GRAIN, opacity=0.3)],
                luts=_CINEMATIC_LUTS,
                fonts=["font-ralewayblack", "font-gilabold", "font-nevisbold"],
                music=_MUSIC,
                music_gain_db=-18.0,
            ),
            transition="dissolve",
        ),
    )
}

DEFAULT_TEMPLATE = "bold"
SHORT_GAP_MS = 100
LONG_FORM_GAP_MS = 250
CINEMATIC_SHORT_SPEED = 1.08


def is_short_form(template: Template) -> bool:
    """True for vertical (9:16) short-form templates without an extended narration ceiling."""
    canvas = getattr(template, "canvas", None)
    if not canvas:
        return False
    return canvas[1] > canvas[0] and getattr(template, "director_max_narration_s", None) is None


def narration_speed(template: Template, *, speed_override: float | None = None) -> float:
    """TTS speed multiplier for neural engines: brisk (~150-165 wpm) for 9:16 cinematic shorts, slower for long-form."""
    if speed_override is not None:
        return float(speed_override)
    if template.id == "cinematic" and is_short_form(template):
        return CINEMATIC_SHORT_SPEED
    return round(template.tts_words_per_minute / 165, 3)


def narration_gap_ms(template: Template | None) -> int:
    """Inter-sentence silence gap: crisp 100 ms for 9:16 shorts, relaxed 250 ms for long-form."""
    tpl = template or get_template(DEFAULT_TEMPLATE)
    return SHORT_GAP_MS if is_short_form(tpl) else LONG_FORM_GAP_MS


def get_template(template_id: str) -> Template:
    """Return the template with `template_id`; KeyError lists the valid ids."""
    try:
        return TEMPLATES[template_id]
    except KeyError:
        raise KeyError(f"unknown template id {template_id!r}; valid ids: {', '.join(sorted(TEMPLATES))}") from None


# Per-job `transition` names. "auto" = the template's own; pack families need the effects pack (and effects on).
PACK_TRANSITIONS: dict[str, list[str]] = {"film-burn": _FILM_FLASHES, "film-gate": _FILM_GATES, "glitch": _GLITCHES}
TRANSITIONS: tuple[str, ...] = ("auto", "none", *PACK_TRANSITIONS, *XFADE_TRANSITIONS)


class Look(BaseModel, frozen=True):
    """Per-job look options on top of the template (POST /v1/jobs `transition`, `effects`, `music`)."""

    transition: str = "auto"
    effects: bool = True
    music: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")

    @field_validator("transition")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in TRANSITIONS:
            raise ValueError(f"unknown transition; choose one of {', '.join(TRANSITIONS)}")
        return v

    @model_validator(mode="after")
    def _pack_needs_effects(self) -> "Look":
        if self.transition in PACK_TRANSITIONS and not self.effects:
            raise ValueError("this transition comes from the effects pack; it needs effects on")
        return self

    def is_default(self) -> bool:
        return self == Look()


def resolve_look(template: Template, look: Look | None = None) -> tuple[EffectsSpec | None, str | None]:
    """The effects spec to plan from the pack, and the xfade name for cuts the pack does not cover (None = cut)."""
    look = look or Look()
    spec = template.effects if look.effects else None
    if look.music == "none":
        spec = spec.model_copy(update={"music": []}) if spec else None
    elif look.music is not None and look.effects:
        base = spec or EffectsSpec()
        spec = base.model_copy(update={"music": [look.music]})
    if look.transition == "none":
        return (spec.model_copy(update={"transitions": []}) if spec else None), None
    if look.transition in PACK_TRANSITIONS:
        base = spec or EffectsSpec()
        return base.model_copy(update={"transitions": PACK_TRANSITIONS[look.transition]}), template.transition
    if look.transition != "auto":  # a plain xfade name: the pack's transitions are not used
        return (spec.model_copy(update={"transitions": []}) if spec else None), look.transition
    return spec, template.transition


def transition_catalog() -> list[dict]:
    """Transition names for the API, the dashboard and the TUI."""
    kinds = {"auto": "template", "none": "none", **dict.fromkeys(PACK_TRANSITIONS, "pack")}
    labels = {
        "auto": "Template default",
        "none": "Hard cuts",
        "motion-dissolve": "Claude Motion · eased dissolve",
        "motion-iris": "Claude Motion · feathered iris",
        "film-burn": "Film burn (pack)",
        "film-gate": "Film gate (pack)",
        "glitch": "Glitch (pack)",
    }
    return [{"id": t, "kind": kinds.get(t, "xfade"), "name": labels.get(t, t)} for t in TRANSITIONS]


def catalog() -> list[dict]:
    """Template metadata for API listing endpoints."""
    return [
        {
            "id": template.id,
            "name": template.name,
            "description": template.description,
            "caption_style": template.caption_style.model_dump(),
            "voice": template.voice,
        }
        for template in TEMPLATES.values()
    ]


__all__ = [
    "CINEMATIC_SHORT_SPEED",
    "LONG_FORM_GAP_MS",
    "Look",
    "PACK_TRANSITIONS",
    "SHORT_GAP_MS",
    "TRANSITIONS",
    "is_short_form",
    "narration_gap_ms",
    "narration_speed",
    "resolve_look",
    "transition_catalog",
    "Motion",
    "Template",
    "TEMPLATES",
    "DEFAULT_TEMPLATE",
    "get_template",
    "catalog",
]
