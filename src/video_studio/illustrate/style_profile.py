"""Fixed palette, typography, and motion presets for illustrated-explainer episodes (VS-15-002).

A ``StyleProfile`` separates visual identity from topic content so any script outline can reuse the
same 16:9 illustrated-explainer template without hardcoding colours, fonts, or camera moves inside
scene builders.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from video_studio.timeline import CaptionStyle, Motion

HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
StyleId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", min_length=1, max_length=64)]

LANDSCAPE_CANVAS: tuple[int, int] = (1920, 1080)


class StyleProfile(BaseModel):
    """Reusable visual identity (palette, ink, typography, camera pattern) for 16:9 explainers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: StyleId
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=280)
    canvas: tuple[int, int] = LANDSCAPE_CANVAS
    background_palette: tuple[HexColor, ...] = Field(min_length=3)
    paper_color: HexColor = "#f4f1ea"
    floor_color: HexColor = "#d9d6cf"
    dark_floor_color: HexColor = "#8f8f8f"
    ink_color: HexColor = "#1d1d1d"
    accent_colors: tuple[HexColor, ...] = Field(min_length=3)
    card_background: HexColor = "#f4f1ea"
    card_accent: HexColor = "#d49a5a"
    stamp_background: HexColor = "#ffd95a"
    stamp_text_color: HexColor = "#1d1d1d"
    stroke_width_min: float = Field(default=6.0, gt=0)
    stroke_width_max: float = Field(default=8.0, gt=0)
    title_font: str = Field(default='"Patrick Hand", "Comic Neue", "DejaVu Sans", cursive', min_length=1)
    body_font: str = Field(default='"Patrick Hand", "DejaVu Sans", sans-serif', min_length=1)
    stamp_font: str = Field(default='"DejaVu Sans Mono", "Courier New", monospace', min_length=1)
    camera_pattern: tuple[Motion, ...] = Field(default=("push_in", "pull_out", "parallax"), min_length=1, max_length=8)
    caption_style: CaptionStyle = Field(
        default_factory=lambda: CaptionStyle(
            font_size=46,
            text_color="#1D1D1D",
            stroke_color="#F4F1EA",
            stroke_width=5,
            box_color="#F4F1EAD9",
            max_width_ratio=0.78,
            y_ratio=0.88,
        )
    )

    def background_for(self, index: int) -> str:
        """Pick a varied background colour for beat ``index`` without repeating neighbours."""
        return self.background_palette[index % len(self.background_palette)]

    def accent_for(self, index: int) -> str:
        """Pick an accent colour for emphasis callouts, bars, or icons."""
        return self.accent_colors[index % len(self.accent_colors)]

    def floor_for(self, background: str) -> str:
        """Return the floor band colour matched to ``background``."""
        return self.floor_color if background.lower() == self.paper_color.lower() else self.dark_floor_color

    def motion_for(self, index: int) -> Motion:
        """Cycle slow push/pull/parallax camera moves across beats."""
        return self.camera_pattern[index % len(self.camera_pattern)]


STYLE_PROFILES: dict[str, StyleProfile] = {
    profile.id: profile
    for profile in (
        StyleProfile(
            id="editorial-ink",
            name="Editorial Ink",
            description=(
                "Original sketchbook-paper look: matte pastel panels, thick charcoal marker outlines, "
                "amber year stamps, hand-lettered section cards, and gentle push/pull/parallax motion."
            ),
            background_palette=(
                "#f4f1ea",
                "#a8dcc4",
                "#f4c19c",
                "#b9a6dc",
                "#9fbf9a",
                "#d49a5a",
                "#c98d92",
            ),
            paper_color="#f4f1ea",
            floor_color="#d9d6cf",
            dark_floor_color="#8f8f8f",
            ink_color="#1d1d1d",
            accent_colors=("#7fa7e0", "#ffd95a", "#e0857a", "#8fc79a", "#f08a9b", "#e0525e"),
            card_background="#f4f1ea",
            card_accent="#d49a5a",
            stamp_background="#ffd95a",
            stamp_text_color="#1d1d1d",
            camera_pattern=("push_in", "pull_out", "parallax", "push_in"),
        ),
        StyleProfile(
            id="warm-fieldnotes",
            name="Warm Fieldnotes",
            description=(
                "Archival field-journal palette: oatmeal cream, sage, terracotta, and slate accents "
                "for history, science, and documentary explainers."
            ),
            background_palette=(
                "#f4f1ea",
                "#9fbf9a",
                "#f4c19c",
                "#a3a3a3",
                "#d49a5a",
                "#a8dcc4",
            ),
            paper_color="#f4f1ea",
            floor_color="#d9d6cf",
            dark_floor_color="#8f8f8f",
            ink_color="#1d1d1d",
            accent_colors=("#e0857a", "#7fa7e0", "#ffd95a", "#8fc79a", "#c98d92"),
            card_background="#f4f1ea",
            card_accent="#9fbf9a",
            stamp_background="#f4c19c",
            stamp_text_color="#1d1d1d",
            camera_pattern=("parallax", "push_in", "pull_out"),
        ),
        StyleProfile(
            id="studio-pastel",
            name="Studio Pastel",
            description=(
                "Crisp pastel studio boards with cobalt and coral accents, balanced for psychology, "
                "economics, and product explainers."
            ),
            background_palette=(
                "#f4f1ea",
                "#b9a6dc",
                "#a8dcc4",
                "#c98d92",
                "#f4c19c",
                "#9fbf9a",
            ),
            paper_color="#f4f1ea",
            floor_color="#d9d6cf",
            dark_floor_color="#8f8f8f",
            ink_color="#1d1d1d",
            accent_colors=("#7fa7e0", "#f08a9b", "#ffd95a", "#8fc79a", "#e0525e"),
            card_background="#f4f1ea",
            card_accent="#7fa7e0",
            stamp_background="#ffd95a",
            stamp_text_color="#1d1d1d",
            camera_pattern=("push_in", "parallax", "pull_out"),
        ),
    )
}

DEFAULT_STYLE_PROFILE = "editorial-ink"


def default_style_profile() -> StyleProfile:
    """Return the canonical built-in style profile for illustrated explainers."""
    return STYLE_PROFILES[DEFAULT_STYLE_PROFILE]


def get_style_profile(style_id: str) -> StyleProfile:
    """Look up a built-in style profile by id."""
    try:
        return STYLE_PROFILES[style_id]
    except KeyError:
        valid = ", ".join(sorted(STYLE_PROFILES))
        raise KeyError(f"unknown style profile {style_id!r}; valid ids: {valid}") from None


def list_style_profiles() -> list[dict]:
    """Return JSON-serializable summaries of all built-in style profiles."""
    return [profile.model_dump(mode="json") for profile in STYLE_PROFILES.values()]
