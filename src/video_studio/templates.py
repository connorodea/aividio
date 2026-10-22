"""Video templates: frozen presets that seed caption look, motion and pacing.

A template contributes defaults to the script/timeline builder; every value can still
be overridden per render. Pacing fields drive segmentation: a caption holds for
(word_count / tts_words_per_minute * 60s) + tail_ms.
"""

from typing import Literal

from pydantic import BaseModel, Field

from video_studio.timeline import CaptionStyle

Motion = Literal["zoom_in", "zoom_out", "none"]


class Template(BaseModel, frozen=True):
    """An immutable, validated preset. See TEMPLATES for the built-ins."""

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=280)
    caption_style: CaptionStyle
    motion_pattern: list[Motion] = Field(
        min_length=1, max_length=4, description="Cycled across visual scenes"
    )
    words_per_caption: int = Field(ge=2, le=6)
    tts_words_per_minute: int = Field(
        ge=130, le=200, description="Narration speed used to time captions"
    )
    tail_ms: int = Field(
        ge=300, le=1500, description="Extra hold time appended to each caption"
    )

    def motion_for(self, scene_index: int) -> Motion:
        """Motion for the n-th visual clip; the pattern cycles over scenes."""
        return self.motion_pattern[scene_index % len(self.motion_pattern)]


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
            name="Minimal",
            description=(
                "Clean and quiet. Smaller thin-stroked captions without a box, "
                "near-static visuals, unhurried pacing."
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
        ),
        Template(
            id="karaoke",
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
        ),
    )
}

DEFAULT_TEMPLATE = "bold"


def get_template(template_id: str) -> Template:
    """Return the template with `template_id`; KeyError lists the valid ids."""
    try:
        return TEMPLATES[template_id]
    except KeyError:
        raise KeyError(
            f"unknown template id {template_id!r}; valid ids: {', '.join(sorted(TEMPLATES))}"
        ) from None


def catalog() -> list[dict]:
    """Template metadata for API listing endpoints."""
    return [
        {
            "id": template.id,
            "name": template.name,
            "description": template.description,
            "caption_style": template.caption_style.model_dump(),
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
