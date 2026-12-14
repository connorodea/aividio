"""Ordered script section templates with per-section duration bounds (G87).

Defines the seven structural video blueprints ported from Aividio, kept intentionally
separate from visual styles (``video_studio.visual_styles``) and render templates
(``video_studio.templates``):

- ``listicle_dark``
- ``educational_clean``
- ``storytelling_cinematic``
- ``shorts_viral``
- ``meditation_calm``
- ``finance_serious``
- ``tech_modern``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SectionType = Literal["hook", "content", "cta", "intro", "outro", "transition"]
SectionFormat = Literal["landscape", "portrait", "short"]
Pacing = Literal["fast", "medium", "slow"]


class SectionSpec(BaseModel):
    """One ordered structural section with minimum and maximum duration bounds (seconds)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    section_type: SectionType
    min_duration_s: float = Field(gt=0.0)
    max_duration_s: float = Field(gt=0.0)
    visual_style: str = "b_roll"
    caption_style: str = "bold_centered"
    description: str = ""

    @model_validator(mode="after")
    def _bounds_valid(self) -> SectionSpec:
        if self.max_duration_s < self.min_duration_s:
            raise ValueError("max_duration_s must be >= min_duration_s")
        return self

    @property
    def duration_range(self) -> tuple[float, float]:
        return (self.min_duration_s, self.max_duration_s)


class SectionTemplate(BaseModel):
    """Structural blueprint of ordered sections, pacing, and total duration bounds."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    format: SectionFormat = "landscape"
    sections: tuple[SectionSpec, ...] = Field(min_length=1)
    transition_style: str = "crossfade"
    music_genre: str = "ambient"
    caption_preset: str = "bold_centered"
    color_scheme: dict[str, str] = Field(default_factory=dict)
    pacing: Pacing = "medium"
    target_duration_min_s: float = Field(default=480.0, gt=0.0)
    target_duration_max_s: float = Field(default=900.0, gt=0.0)
    tags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _target_valid(self) -> SectionTemplate:
        if self.target_duration_max_s < self.target_duration_min_s:
            raise ValueError("target_duration_max_s must be >= target_duration_min_s")
        return self

    @property
    def total_min_duration_s(self) -> float:
        return sum(s.min_duration_s for s in self.sections)

    @property
    def total_max_duration_s(self) -> float:
        return sum(s.max_duration_s for s in self.sections)

    @property
    def target_duration_range(self) -> tuple[float, float]:
        return (self.target_duration_min_s, self.target_duration_max_s)

    @property
    def section_count(self) -> int:
        return len(self.sections)

    def get_sections_by_type(self, section_type: SectionType) -> list[SectionSpec]:
        return [s for s in self.sections if s.section_type == section_type]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "format": self.format,
            "sections": [
                {
                    "section_type": s.section_type,
                    "duration_range": [s.min_duration_s, s.max_duration_s],
                    "visual_style": s.visual_style,
                    "caption_style": s.caption_style,
                    "description": s.description,
                }
                for s in self.sections
            ],
            "transition_style": self.transition_style,
            "music_genre": self.music_genre,
            "caption_preset": self.caption_preset,
            "color_scheme": dict(self.color_scheme),
            "pacing": self.pacing,
            "target_duration_range": [self.target_duration_min_s, self.target_duration_max_s],
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SectionTemplate:
        sections = tuple(
            SectionSpec(
                section_type=s["section_type"],
                min_duration_s=float(s["duration_range"][0])
                if "duration_range" in s
                else float(s.get("min_duration_s", 5.0)),
                max_duration_s=float(s["duration_range"][1])
                if "duration_range" in s
                else float(s.get("max_duration_s", 15.0)),
                visual_style=str(s.get("visual_style", "b_roll")),
                caption_style=str(s.get("caption_style", "bold_centered")),
                description=str(s.get("description", "")),
            )
            for s in data.get("sections", ())
        )
        dur = data.get("target_duration_range", (480.0, 900.0))
        fmt = str(data.get("format", "landscape"))
        if fmt not in ("landscape", "portrait", "short"):
            fmt = "landscape"
        return cls(
            name=str(data["name"]),
            description=str(data.get("description", "")),
            format=fmt,  # type: ignore[arg-type]
            sections=sections,
            transition_style=str(data.get("transition_style", "crossfade")),
            music_genre=str(data.get("music_genre", "ambient")),
            caption_preset=str(data.get("caption_preset", "bold_centered")),
            color_scheme=dict(data.get("color_scheme") or {}),
            pacing=data.get("pacing", "medium"),
            target_duration_min_s=float(dur[0]),
            target_duration_max_s=float(dur[1]),
            tags=tuple(str(t) for t in data.get("tags", ())),
        )


class AllocatedSection(BaseModel):
    """Concrete section slot allocated from a ``SectionTemplate``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    section_type: SectionType
    duration_s: float
    min_duration_s: float
    max_duration_s: float
    visual_style: str
    caption_style: str
    description: str


class SectionBoundsViolation(BaseModel):
    """One ordering or duration-bound mismatch against a ``SectionTemplate``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    code: str
    message: str


SECTION_TEMPLATES: dict[str, SectionTemplate] = {
    "listicle_dark": SectionTemplate(
        name="listicle_dark",
        description=(
            "Dark-themed listicle with numbered sections, bold captions, and dramatic transitions. "
            "Ideal for top-10 / ranked content."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=5.0,
                max_duration_s=10.0,
                visual_style="dramatic_zoom",
                caption_style="bold_centered",
                description="Attention-grabbing hook with bold question or statement",
            ),
            *(
                SectionSpec(
                    section_type="content",
                    min_duration_s=30.0,
                    max_duration_s=60.0,
                    visual_style="numbered_overlay",
                    caption_style="bold_centered",
                    description="Numbered list item with B-roll and text overlay",
                )
                for _ in range(5)
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="subscribe_prompt",
                caption_style="bold_centered",
                description="Call to action: subscribe, like, comment",
            ),
        ),
        transition_style="crossfade",
        music_genre="dark_cinematic",
        caption_preset="bold_centered",
        color_scheme={
            "primary": "#FF4444",
            "secondary": "#1A1A2E",
            "accent": "#E94560",
            "background": "#0F0F23",
            "text": "#FFFFFF",
            "number_highlight": "#FF4444",
        },
        pacing="medium",
        target_duration_min_s=480.0,
        target_duration_max_s=900.0,
        tags=("listicle", "top10", "ranked", "dark"),
    ),
    "educational_clean": SectionTemplate(
        name="educational_clean",
        description=(
            "Clean, professional educational style with a light palette, diagram-style visuals, "
            "and subtle bottom captions."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=5.0,
                max_duration_s=10.0,
                visual_style="question_card",
                caption_style="subtitle_bottom",
                description="Opening question or curiosity hook",
            ),
            SectionSpec(
                section_type="intro",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="topic_overview",
                caption_style="subtitle_bottom",
                description="Brief overview of what will be covered",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="diagram_explanation",
                caption_style="subtitle_bottom",
                description="Main educational content with visual aids",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="diagram_explanation",
                caption_style="subtitle_bottom",
                description="Deeper dive into the topic",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=30.0,
                max_duration_s=60.0,
                visual_style="example_showcase",
                caption_style="subtitle_bottom",
                description="Real-world example or case study",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=15.0,
                visual_style="summary_card",
                caption_style="subtitle_bottom",
                description="Summary and gentle call to action",
            ),
        ),
        transition_style="crossfade",
        music_genre="soft_piano",
        caption_preset="subtitle_bottom",
        color_scheme={
            "primary": "#2196F3",
            "secondary": "#F5F5F5",
            "accent": "#4CAF50",
            "background": "#FFFFFF",
            "text": "#333333",
            "diagram_accent": "#FF9800",
        },
        pacing="medium",
        target_duration_min_s=480.0,
        target_duration_max_s=900.0,
        tags=("educational", "clean", "explainer", "tutorial"),
    ),
    "storytelling_cinematic": SectionTemplate(
        name="storytelling_cinematic",
        description=(
            "Cinematic widescreen storytelling with dramatic music, film grain, and letterbox bars. "
            "Perfect for narrative and documentary content."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=8.0,
                max_duration_s=15.0,
                visual_style="cinematic_opening",
                caption_style="subtitle_bottom",
                description="Atmospheric opening shot with dramatic narration",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="cinematic_b_roll",
                caption_style="subtitle_bottom",
                description="Story setup and context building",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=90.0,
                max_duration_s=180.0,
                visual_style="cinematic_b_roll",
                caption_style="subtitle_bottom",
                description="Rising action / main narrative arc",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="cinematic_b_roll",
                caption_style="subtitle_bottom",
                description="Climax and resolution",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="cinematic_closing",
                caption_style="subtitle_bottom",
                description="Reflective outro with soft call to action",
            ),
        ),
        transition_style="fade_black",
        music_genre="cinematic_orchestral",
        caption_preset="subtitle_bottom",
        color_scheme={
            "primary": "#D4AF37",
            "secondary": "#1C1C1C",
            "accent": "#8B7355",
            "background": "#0A0A0A",
            "text": "#E8E8E8",
            "film_grain": "light",
        },
        pacing="slow",
        target_duration_min_s=600.0,
        target_duration_max_s=1200.0,
        tags=("storytelling", "cinematic", "documentary", "narrative"),
    ),
    "shorts_viral": SectionTemplate(
        name="shorts_viral",
        description=(
            "Rapid-fire vertical format for YouTube Shorts / TikTok / Reels. "
            "Fast cuts, huge text, maximum engagement under 60 seconds."
        ),
        format="short",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=2.0,
                max_duration_s=4.0,
                visual_style="big_text_reveal",
                caption_style="bold_centered",
                description="Immediate hook -- bold text or shocking statement",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=8.0,
                max_duration_s=15.0,
                visual_style="fast_cut_montage",
                caption_style="bold_centered",
                description="Quick-fire content delivery with rapid transitions",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=8.0,
                max_duration_s=15.0,
                visual_style="fast_cut_montage",
                caption_style="bold_centered",
                description="Continuation with visual variety",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=8.0,
                max_duration_s=15.0,
                visual_style="fast_cut_montage",
                caption_style="bold_centered",
                description="Payoff or reveal",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=3.0,
                max_duration_s=5.0,
                visual_style="follow_prompt",
                caption_style="bold_centered",
                description="Quick follow / like prompt",
            ),
        ),
        transition_style="cut",
        music_genre="trending_pop",
        caption_preset="bold_centered",
        color_scheme={
            "primary": "#FF0050",
            "secondary": "#00F2EA",
            "accent": "#FFFC00",
            "background": "#000000",
            "text": "#FFFFFF",
        },
        pacing="fast",
        target_duration_min_s=30.0,
        target_duration_max_s=58.0,
        tags=("shorts", "viral", "tiktok", "reels", "fast"),
    ),
    "meditation_calm": SectionTemplate(
        name="meditation_calm",
        description=(
            "Slow, calming content with nature footage, soft voice narration, gentle transitions, "
            "and minimalist text."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="intro",
                min_duration_s=15.0,
                max_duration_s=30.0,
                visual_style="nature_slow_motion",
                caption_style="subtitle_bottom",
                description="Gentle welcome and settling in",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=120.0,
                max_duration_s=300.0,
                visual_style="nature_slow_motion",
                caption_style="subtitle_bottom",
                description="Main meditation / relaxation content",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=120.0,
                max_duration_s=300.0,
                visual_style="nature_ambient",
                caption_style="subtitle_bottom",
                description="Deep relaxation phase",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="gentle_fade",
                caption_style="subtitle_bottom",
                description="Soft closing and gentle CTA",
            ),
        ),
        transition_style="fade_black",
        music_genre="ambient_nature",
        caption_preset="subtitle_bottom",
        color_scheme={
            "primary": "#7CB9A8",
            "secondary": "#F0EDE5",
            "accent": "#A8D5BA",
            "background": "#1B2A2A",
            "text": "#E8E8E8",
        },
        pacing="slow",
        target_duration_min_s=600.0,
        target_duration_max_s=3600.0,
        tags=("meditation", "calm", "relaxation", "ambient", "nature"),
    ),
    "finance_serious": SectionTemplate(
        name="finance_serious",
        description=(
            "Authoritative dark-themed finance content with data overlays, chart-style visuals, "
            "and a professional tone."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=5.0,
                max_duration_s=10.0,
                visual_style="data_reveal",
                caption_style="bold_centered",
                description="Attention-grabbing financial claim or headline",
            ),
            SectionSpec(
                section_type="intro",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="market_overview",
                caption_style="subtitle_bottom",
                description="Context setting with market backdrop",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="chart_analysis",
                caption_style="subtitle_bottom",
                description="Data-driven analysis with chart visuals",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="data_comparison",
                caption_style="subtitle_bottom",
                description="Comparative analysis or deep dive",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=30.0,
                max_duration_s=60.0,
                visual_style="expert_insight",
                caption_style="subtitle_bottom",
                description="Expert-level takeaways and predictions",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="summary_card",
                caption_style="bold_centered",
                description="Summary and call to action",
            ),
        ),
        transition_style="crossfade",
        music_genre="corporate_tense",
        caption_preset="subtitle_bottom",
        color_scheme={
            "primary": "#00C853",
            "secondary": "#1A1A2E",
            "accent": "#FF1744",
            "background": "#0D1117",
            "text": "#E6E6E6",
            "positive": "#00C853",
            "negative": "#FF1744",
        },
        pacing="medium",
        target_duration_min_s=480.0,
        target_duration_max_s=900.0,
        tags=("finance", "stocks", "crypto", "business", "data"),
    ),
    "tech_modern": SectionTemplate(
        name="tech_modern",
        description=(
            "Futuristic tech aesthetic with neon accents, code snippets, glitch transitions, "
            "and a modern electronic soundtrack."
        ),
        format="landscape",
        sections=(
            SectionSpec(
                section_type="hook",
                min_duration_s=5.0,
                max_duration_s=10.0,
                visual_style="neon_text_reveal",
                caption_style="bold_centered",
                description="High-energy tech hook with glitch effects",
            ),
            SectionSpec(
                section_type="intro",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="tech_overview",
                caption_style="bold_centered",
                description="Topic introduction with tech-styled graphics",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="code_walkthrough",
                caption_style="subtitle_bottom",
                description="Main technical content with code or UI visuals",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=60.0,
                max_duration_s=120.0,
                visual_style="demo_screen_capture",
                caption_style="subtitle_bottom",
                description="Demo or screen recording section",
            ),
            SectionSpec(
                section_type="content",
                min_duration_s=30.0,
                max_duration_s=60.0,
                visual_style="comparison_grid",
                caption_style="subtitle_bottom",
                description="Comparison or benchmark results",
            ),
            SectionSpec(
                section_type="cta",
                min_duration_s=10.0,
                max_duration_s=20.0,
                visual_style="neon_subscribe",
                caption_style="bold_centered",
                description="Tech-styled CTA with neon accents",
            ),
        ),
        transition_style="slide_left",
        music_genre="electronic_synthwave",
        caption_preset="bold_centered",
        color_scheme={
            "primary": "#00FFFF",
            "secondary": "#0D0D1A",
            "accent": "#FF00FF",
            "background": "#0A0A1A",
            "text": "#FFFFFF",
            "code_bg": "#1E1E3F",
            "neon_glow": "#00FFFF",
        },
        pacing="medium",
        target_duration_min_s=480.0,
        target_duration_max_s=900.0,
        tags=("tech", "programming", "ai", "futuristic", "modern"),
    ),
}


def get_section_template(name: str) -> SectionTemplate:
    """Retrieve a built-in section template by name (case-, hyphen-, and space-insensitive)."""
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    if key not in SECTION_TEMPLATES:
        valid = ", ".join(sorted(SECTION_TEMPLATES))
        raise ValueError(f"Unknown section template {name!r}. Available: {valid}")
    return SECTION_TEMPLATES[key]


def list_section_templates() -> list[dict[str, Any]]:
    """Return summary dicts for all built-in section templates."""
    return [
        {
            "name": t.name,
            "description": t.description,
            "format": t.format,
            "pacing": t.pacing,
            "section_count": t.section_count,
            "total_min_duration_s": t.total_min_duration_s,
            "total_max_duration_s": t.total_max_duration_s,
            "target_duration_range": [t.target_duration_min_s, t.target_duration_max_s],
        }
        for t in SECTION_TEMPLATES.values()
    ]


def allocate_section_durations(
    template: SectionTemplate | str,
    *,
    target_duration_s: float | None = None,
) -> list[AllocatedSection]:
    """Compute ordered per-section durations within each section's ``[min_duration_s, max_duration_s]`` bounds.

    When ``target_duration_s`` is omitted, uses the midpoint between ``total_min_duration_s`` and
    ``total_max_duration_s``. When supplied, clamps to ``[total_min_duration_s, total_max_duration_s]``
    and interpolates linearly between each section's min and max bounds.
    """
    tmpl = get_section_template(template) if isinstance(template, str) else template
    min_total = tmpl.total_min_duration_s
    max_total = tmpl.total_max_duration_s
    if target_duration_s is None:
        frac = 0.5
    elif max_total <= min_total:
        frac = 0.0
    else:
        clamped = min(max(float(target_duration_s), min_total), max_total)
        frac = (clamped - min_total) / (max_total - min_total)

    return [
        AllocatedSection(
            index=idx,
            section_type=s.section_type,
            duration_s=round(s.min_duration_s + frac * (s.max_duration_s - s.min_duration_s), 2),
            min_duration_s=s.min_duration_s,
            max_duration_s=s.max_duration_s,
            visual_style=s.visual_style,
            caption_style=s.caption_style,
            description=s.description,
        )
        for idx, s in enumerate(tmpl.sections)
    ]


def validate_sections_against_template(
    template: SectionTemplate | str,
    sections: Sequence[Mapping[str, Any]],
) -> list[SectionBoundsViolation]:
    """Validate ordered script sections against *template*'s section types and duration bounds."""
    tmpl = get_section_template(template) if isinstance(template, str) else template
    violations: list[SectionBoundsViolation] = []

    if len(sections) != len(tmpl.sections):
        violations.append(
            SectionBoundsViolation(
                index=-1,
                code="section_count_mismatch",
                message=f"expected {len(tmpl.sections)} sections for {tmpl.name!r}, got {len(sections)}",
            )
        )

    for idx, (spec, actual) in enumerate(zip(tmpl.sections, sections, strict=False)):
        actual_type = actual.get("section_type")
        if actual_type is not None and actual_type != spec.section_type:
            violations.append(
                SectionBoundsViolation(
                    index=idx,
                    code="section_type_mismatch",
                    message=f"section {idx}: expected {spec.section_type!r}, got {actual_type!r}",
                )
            )
        raw_dur = actual.get("duration_s", actual.get("duration"))
        if raw_dur is None:
            violations.append(
                SectionBoundsViolation(
                    index=idx,
                    code="missing_duration",
                    message=f"section {idx} ({spec.section_type}) is missing duration_s",
                )
            )
            continue
        dur = float(raw_dur)
        if dur < spec.min_duration_s or dur > spec.max_duration_s:
            violations.append(
                SectionBoundsViolation(
                    index=idx,
                    code="duration_out_of_bounds",
                    message=(
                        f"section {idx} ({spec.section_type}) duration {dur:.2f}s outside "
                        f"[{spec.min_duration_s:.2f}s, {spec.max_duration_s:.2f}s]"
                    ),
                )
            )
    return violations


__all__ = [
    "SECTION_TEMPLATES",
    "AllocatedSection",
    "Pacing",
    "SectionBoundsViolation",
    "SectionFormat",
    "SectionSpec",
    "SectionTemplate",
    "SectionType",
    "allocate_section_durations",
    "get_section_template",
    "list_section_templates",
    "validate_sections_against_template",
]
