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
            "Slow, calming content with nature footage, soft voice narration, gentle transitions, and minimalist text."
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


def _expand_section_specs(
    tmpl: SectionTemplate,
    *,
    extra_content_count: int = 0,
) -> list[SectionSpec]:
    """Return ordered section specs with *extra_content_count* repeated ``content`` slots."""
    base = list(tmpl.sections)
    if extra_content_count <= 0:
        return base
    content_specs = [s for s in base if s.section_type == "content"]
    if not content_specs:
        return base
    last_content_idx = max(i for i, s in enumerate(base) if s.section_type == "content")
    extras = [content_specs[i % len(content_specs)] for i in range(extra_content_count)]
    return [*base[: last_content_idx + 1], *extras, *base[last_content_idx + 1 :]]


def allocate_section_durations(
    template: SectionTemplate | str,
    *,
    target_duration_s: float | None = None,
) -> list[AllocatedSection]:
    """Compute ordered per-section durations within each section's ``[min_duration_s, max_duration_s]`` bounds.

    When ``target_duration_s`` exceeds the single-pass maximum, eligible ``content`` sections are repeated
    in order before any trailing ``cta``/``outro`` section until the target fits within bounds. Raises
    ``ValueError`` when ``target_duration_s`` is non-positive, below ``total_min_duration_s``, or otherwise
    infeasible for the template.
    """
    tmpl = get_section_template(template) if isinstance(template, str) else template
    min_total = tmpl.total_min_duration_s
    max_total = tmpl.total_max_duration_s
    content_specs = [s for s in tmpl.sections if s.section_type == "content"]

    if target_duration_s is None:
        midpoint = round((tmpl.target_duration_min_s + tmpl.target_duration_max_s) / 2.0, 2)
        if midpoint < min_total or (midpoint > max_total and not content_specs):
            target = round((min_total + max_total) / 2.0, 2)
        else:
            target = midpoint
    else:
        target = float(target_duration_s)

    if target <= 0.0:
        raise ValueError(f"infeasible target_duration_s={target}: duration must be positive")
    if target < min_total:
        raise ValueError(f"infeasible target_duration_s={target:.2f}s: minimum for {tmpl.name!r} is {min_total:.2f}s")

    expanded = list(tmpl.sections)
    cur_min = min_total
    cur_max = max_total
    extra_count = 0

    if target > cur_max:
        if not content_specs:
            raise ValueError(
                f"infeasible target_duration_s={target:.2f}s: maximum for {tmpl.name!r} is {cur_max:.2f}s "
                "and template has no repeatable content sections"
            )
        while cur_max < target:
            extra_count += 1
            if extra_count > 500:
                raise ValueError(
                    f"infeasible target_duration_s={target:.2f}s: exceeds maximum repeatable section count"
                )
            prev_max = cur_max
            nxt = content_specs[(extra_count - 1) % len(content_specs)]
            cur_min += nxt.min_duration_s
            cur_max += nxt.max_duration_s
            if cur_min > target:
                raise ValueError(
                    f"infeasible target_duration_s={target:.2f}s: falls in gap between "
                    f"{prev_max:.2f}s and {cur_min:.2f}s for {tmpl.name!r}"
                )
        expanded = _expand_section_specs(tmpl, extra_content_count=extra_count)

    frac = 0.0 if cur_max <= cur_min else (target - cur_min) / (cur_max - cur_min)
    durations = [round(s.min_duration_s + frac * (s.max_duration_s - s.min_duration_s), 2) for s in expanded]

    # Absorb tiny rounding drift while keeping every section strictly inside [min_duration_s, max_duration_s].
    residual = round(target - sum(durations), 2)
    if abs(residual) > 0.0:
        for i in range(len(expanded) - 1, -1, -1):
            lo, hi = expanded[i].min_duration_s, expanded[i].max_duration_s
            candidate = round(durations[i] + residual, 2)
            if lo <= candidate <= hi:
                durations[i] = candidate
                break

    return [
        AllocatedSection(
            index=idx,
            section_type=s.section_type,
            duration_s=durations[idx],
            min_duration_s=s.min_duration_s,
            max_duration_s=s.max_duration_s,
            visual_style=s.visual_style,
            caption_style=s.caption_style,
            description=s.description,
        )
        for idx, s in enumerate(expanded)
    ]


def validate_sections_against_template(
    template: SectionTemplate | str,
    sections: Sequence[Mapping[str, Any]],
) -> list[SectionBoundsViolation]:
    """Validate ordered script sections against *template*'s section types and duration bounds."""
    tmpl = get_section_template(template) if isinstance(template, str) else template
    violations: list[SectionBoundsViolation] = []
    has_content = any(s.section_type == "content" for s in tmpl.sections)

    if len(sections) > len(tmpl.sections) and has_content:
        expected_specs = _expand_section_specs(tmpl, extra_content_count=len(sections) - len(tmpl.sections))
    else:
        expected_specs = list(tmpl.sections)
        if len(sections) != len(tmpl.sections):
            violations.append(
                SectionBoundsViolation(
                    index=-1,
                    code="section_count_mismatch",
                    message=f"expected {len(tmpl.sections)} sections for {tmpl.name!r}, got {len(sections)}",
                )
            )

    for idx, (spec, actual) in enumerate(zip(expected_specs, sections, strict=False)):
        actual_type = actual.get("section_type")
        if not isinstance(actual_type, str) or not actual_type.strip():
            violations.append(
                SectionBoundsViolation(
                    index=idx,
                    code="missing_section_type",
                    message=f"section {idx}: missing required section_type (expected {spec.section_type!r})",
                )
            )
        elif actual_type.strip() != spec.section_type:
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


def plan_script_sections(
    template: SectionTemplate | str,
    topic: str,
    sentences: Sequence[str],
    *,
    target_duration_s: float | None = None,
) -> tuple[list[str], list[int], list[str], dict[str, Any]]:
    """Map script sentences onto a template's ordered allocated sections for the pipeline planner.

    Returns ``(planned_sentences, scenes, notes, section_plan_dict)`` where every allocated section
    receives at least one spoken line, ``scenes`` maps each sentence to its ordered section index,
    and ``section_plan_dict`` passes ``validate_sections_against_template`` with zero violations.
    """
    tmpl = get_section_template(template) if isinstance(template, str) else template
    allocated = allocate_section_durations(tmpl, target_duration_s=target_duration_s)
    plan_rows = [
        {
            "index": sec.index,
            "section_type": sec.section_type,
            "duration_s": sec.duration_s,
            "min_duration_s": sec.min_duration_s,
            "max_duration_s": sec.max_duration_s,
            "visual_style": sec.visual_style,
            "caption_style": sec.caption_style,
            "description": sec.description,
        }
        for sec in allocated
    ]
    violations = validate_sections_against_template(tmpl, plan_rows)
    if violations:
        raise ValueError(f"section plan invalid for {tmpl.name!r}: {violations[0].message}")

    clean_sentences = [s.strip() for s in sentences if isinstance(s, str) and s.strip()]
    n_sections = len(allocated)
    planned_sentences: list[str] = []
    scenes: list[int] = []

    if len(clean_sentences) >= n_sections:
        # Partition sentences across sections proportionally by allocated duration (at least 1 per section).
        total_dur = sum(s.duration_s for s in allocated)
        remaining = len(clean_sentences) - n_sections
        counts = [1] * n_sections
        if remaining > 0 and total_dur > 0:
            raw_extra = [(s.duration_s / total_dur) * remaining for s in allocated]
            floors = [int(x) for x in raw_extra]
            for i, f in enumerate(floors):
                counts[i] += f
            leftover = remaining - sum(floors)
            order = sorted(range(n_sections), key=lambda i: raw_extra[i] - floors[i], reverse=True)
            for i in order[:leftover]:
                counts[i] += 1
        cursor = 0
        for sec_idx, count in enumerate(counts):
            for _ in range(count):
                planned_sentences.append(clean_sentences[cursor])
                scenes.append(sec_idx)
                cursor += 1
    else:
        # Fewer input sentences than allocated sections: place available sentences in order and fill remaining slots.
        content_num = 0
        for sec_idx, sec in enumerate(allocated):
            if sec_idx < len(clean_sentences):
                line = clean_sentences[sec_idx]
            elif sec.section_type == "hook":
                line = f"Here is what most people miss about {topic}."
            elif sec.section_type == "intro":
                line = f"Let's break down {topic} step by step."
            elif sec.section_type == "cta":
                line = f"Follow for more insights on {topic}."
            elif sec.section_type == "outro":
                line = f"Keep these {topic} lessons in mind going forward."
            else:
                content_num += 1
                line = f"Key point {content_num} on {topic}: {sec.description or 'core breakdown'}."
            planned_sentences.append(line)
            scenes.append(sec_idx)

    notes = [f"[{sec.section_type}] {sec.visual_style}: {sec.description or topic}" for sec in allocated]
    plan_dict: dict[str, Any] = {
        "template": tmpl.name,
        "format": tmpl.format,
        "pacing": tmpl.pacing,
        "target_duration_s": round(float(target_duration_s), 2)
        if target_duration_s is not None
        else round(sum(s.duration_s for s in allocated), 2),
        "total_duration_s": round(sum(s.duration_s for s in allocated), 2),
        "section_count": len(allocated),
        "sections": plan_rows,
    }
    return planned_sentences, scenes, notes, plan_dict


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
    "plan_script_sections",
    "validate_sections_against_template",
]
