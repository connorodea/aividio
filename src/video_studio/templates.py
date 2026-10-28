"""Video templates: frozen presets that seed caption look, motion and pacing.

A template contributes defaults to the script/timeline builder; every value can still
be overridden per render. Pacing fields drive segmentation: a caption holds for
(word_count / tts_words_per_minute * 60s) + tail_ms.
"""

from typing import Literal

from pydantic import BaseModel, Field

from video_studio.effects import EffectsSpec, OverlayLayer
from video_studio.timeline import CaptionStyle

Motion = Literal["zoom_in", "zoom_out", "none"]


class Template(BaseModel, frozen=True):
    """An immutable, validated preset. See TEMPLATES for the built-ins."""

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=280)
    caption_style: CaptionStyle
    motion_pattern: list[Motion] = Field(min_length=1, max_length=4, description="Cycled across visual scenes")
    words_per_caption: int = Field(ge=2, le=6)
    tts_words_per_minute: int = Field(ge=130, le=200, description="Narration speed used to time captions")
    tail_ms: int = Field(ge=300, le=1500, description="Extra hold time appended to each caption")
    effects: EffectsSpec | None = Field(
        default=None,
        description="FilmFusion effects (transitions, textures, grade, font, SFX, music); need VS_EFFECTS_DIR",
    )
    voice: str | None = Field(
        default=None,
        pattern=r"^[a-z][fm]_[a-z0-9]+$",
        description="Kokoro voice that fits the template's tone; None or not installed means the server voice",
    )

    def motion_for(self, scene_index: int) -> Motion:
        """Motion for the n-th visual clip; the pattern cycles over scenes."""
        return self.motion_pattern[scene_index % len(self.motion_pattern)]


# Effect presets use ids from the FilmFusion pack manifest (src/video_studio/assets/effects-manifest.json).
_FILM_FLASHES = [
    "transition-encoded-filmburndarkened-2k",
    "transition-film-burn-transition-2",
    "transition-fg-transition-01-d",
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
    "transition-ge-transition-02-d",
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
                luts=_CINEMATIC_LUTS,
                lut_strength=0.5,
                overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.2)],
            ),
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
                luts=_PASTEL_LUTS,
                lut_strength=0.6,
                overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.25)],
                fonts=["font-caviardreamsbold"],
                music=_MUSIC,
                music_gain_db=-24.0,
            ),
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
        ),
    )
}

DEFAULT_TEMPLATE = "bold"


def get_template(template_id: str) -> Template:
    """Return the template with `template_id`; KeyError lists the valid ids."""
    try:
        return TEMPLATES[template_id]
    except KeyError:
        raise KeyError(f"unknown template id {template_id!r}; valid ids: {', '.join(sorted(TEMPLATES))}") from None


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
    "Motion",
    "Template",
    "TEMPLATES",
    "DEFAULT_TEMPLATE",
    "get_template",
    "catalog",
]
