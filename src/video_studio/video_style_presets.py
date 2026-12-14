"""Whole-video style presets, video style templates, and Coin Financials treatment (G88, G89).

Ports Aividio's:
- 7 high-level ``VideoStyleTemplate`` presets (``dark-cinematic``, ``clean-educational``,
  ``tiktok-viral``, ``storytelling``, ``finance-business``, ``motivation``, ``podcast-style``)
- 10 whole-video ``WholeVideoStyle`` look/grade/voice/music presets (``oil_painting`` .. ``stock_footage``)
- ``CoinFinancialsPreset`` illustration, Ken Burns movement, image density, and keyword-highlight treatment

Every preset is immutable (frozen Pydantic v2) and supports non-mutating per-field overrides.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from video_studio.caption_presets import resolve_caption_style
from video_studio.caption_styles import CaptionStyleSpec
from video_studio.channels import ChannelConfig
from video_studio.timeline import CaptionStyle

TitlePosition = Literal["top", "center", "bottom"]


# =========================================================================
# 7 Video Style Templates (G88)
# =========================================================================


class VideoStyleTemplate(BaseModel):
    """High-level visual identity bundling caption look, transition, music, thumbnail, and title placement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str
    caption_style: dict[str, Any] = Field(default_factory=dict)
    studio_caption_style: str = "pop"
    transition: str = "crossfade"
    studio_transition: str = "fade"
    music_genre: str = "ambient"
    thumbnail_style: str = ""
    color_accent: str = "#10a37f"
    title_position: TitlePosition = "center"
    title_font_size: int = Field(default=64, ge=16, le=200)
    studio_template_id: str = "bold"

    def with_overrides(self, **overrides: Any) -> VideoStyleTemplate:
        """Return a new template with per-field overrides applied (without mutating the registry)."""
        if not overrides:
            return self
        data = self.model_dump()
        cap_override = overrides.pop("caption_style", None)
        if isinstance(cap_override, dict):
            merged_cap = dict(data["caption_style"])
            merged_cap.update(cap_override)
            data["caption_style"] = merged_cap
        data.update(overrides)
        return VideoStyleTemplate.model_validate(data)


_RAW_VIDEO_TEMPLATES: tuple[VideoStyleTemplate, ...] = (
    VideoStyleTemplate(
        name="Dark Cinematic",
        slug="dark-cinematic",
        description="Dramatic dark theme with large white bold captions and cinematic music.",
        caption_style={
            "font_name": "Montserrat-ExtraBold",
            "font_size": 64,
            "primary_color": "#FFFFFF",
            "outline_color": "#000000",
            "alignment": 5,
            "animation": "fade",
        },
        studio_caption_style="shadow_depth",
        transition="crossfade",
        studio_transition="fadeblack",
        music_genre="cinematic",
        thumbnail_style="dark moody cinematic lighting, dramatic shadows, film noir atmosphere",
        color_accent="#1A1A2E",
        title_position="center",
        title_font_size=72,
        studio_template_id="cinematic",
    ),
    VideoStyleTemplate(
        name="Clean Educational",
        slug="clean-educational",
        description="Light minimal design with bottom subtitle captions and ambient music.",
        caption_style={
            "font_name": "Inter-SemiBold",
            "font_size": 44,
            "primary_color": "#FFFFFF",
            "outline_color": "#1E293B",
            "alignment": 2,
            "animation": "none",
        },
        studio_caption_style="education_clear",
        transition="cut",
        studio_transition="none",
        music_genre="ambient",
        thumbnail_style="clean whiteboard style, bright natural lighting, educational diagram",
        color_accent="#3B82F6",
        title_position="top",
        title_font_size=56,
        studio_template_id="minimal",
    ),
    VideoStyleTemplate(
        name="TikTok Viral",
        slug="tiktok-viral",
        description="Bold neon captions with pop-in animation and fast electronic cuts.",
        caption_style={
            "font_name": "Montserrat-Black",
            "font_size": 62,
            "primary_color": "#FFFFFF",
            "outline_color": "#000000",
            "alignment": 5,
            "animation": "pop",
        },
        studio_caption_style="tiktok_viral",
        transition="cut",
        studio_transition="none",
        music_genre="electronic",
        thumbnail_style="vibrant neon colours, eye-catching, bold text overlay, social media optimised",
        color_accent="#FF0050",
        title_position="center",
        title_font_size=68,
        studio_template_id="bold",
    ),
    VideoStyleTemplate(
        name="Storytelling",
        slug="storytelling",
        description="Warm tones with italic serif captions and fade-to-black transitions.",
        caption_style={
            "font_name": "Merriweather",
            "font_size": 46,
            "primary_color": "#F5F0E1",
            "outline_color": "#1A1611",
            "alignment": 2,
            "animation": "fade",
        },
        studio_caption_style="storytelling",
        transition="fade_black",
        studio_transition="fadeblack",
        music_genre="cinematic",
        thumbnail_style="warm golden hour tones, book illustration aesthetic, narrative atmosphere",
        color_accent="#C9A96E",
        title_position="bottom",
        title_font_size=58,
        studio_template_id="vintage-film",
    ),
    VideoStyleTemplate(
        name="Finance / Business",
        slug="finance-business",
        description="Professional dark theme with green accent and bold sans captions.",
        caption_style={
            "font_name": "Roboto-Bold",
            "font_size": 48,
            "primary_color": "#FFFFFF",
            "outline_color": "#0F172A",
            "alignment": 2,
            "animation": "none",
        },
        studio_caption_style="finance_serious",
        transition="cut",
        studio_transition="none",
        music_genre="lofi",
        thumbnail_style="professional dark background, stock chart graphics, corporate clean, green highlights",
        color_accent="#4ADE80",
        title_position="top",
        title_font_size=60,
        studio_template_id="minimal",
    ),
    VideoStyleTemplate(
        name="Motivation",
        slug="motivation",
        description="High contrast with large centered karaoke captions and electronic music.",
        caption_style={
            "font_name": "Montserrat-ExtraBold",
            "font_size": 66,
            "primary_color": "#FFFFFF",
            "outline_color": "#000000",
            "alignment": 5,
            "animation": "karaoke",
        },
        studio_caption_style="motivation_fire",
        transition="crossfade",
        studio_transition="fade",
        music_genre="electronic",
        thumbnail_style="high contrast, dramatic lighting, bold inspirational text, powerful imagery",
        color_accent="#FF4500",
        title_position="center",
        title_font_size=74,
        studio_template_id="karaoke",
    ),
    VideoStyleTemplate(
        name="Podcast Style",
        slug="podcast-style",
        description="Minimal bottom-left subtitles with chill music and simple cuts.",
        caption_style={
            "font_name": "Inter-Regular",
            "font_size": 42,
            "primary_color": "#FFFFFF",
            "outline_color": "#111827",
            "alignment": 1,
            "animation": "fade",
        },
        studio_caption_style="podcast_clean",
        transition="cut",
        studio_transition="none",
        music_genre="chill",
        thumbnail_style="minimal podcast cover style, clean typography, subtle gradient background",
        color_accent="#60A5FA",
        title_position="bottom",
        title_font_size=52,
        studio_template_id="calm",
    ),
)

VIDEO_STYLE_TEMPLATES: dict[str, VideoStyleTemplate] = {t.slug: t for t in _RAW_VIDEO_TEMPLATES}


def get_video_style_template(slug: str, **overrides: Any) -> VideoStyleTemplate:
    """Look up a registered video style template by slug (accepts underscores/spaces) with optional overrides."""
    key = slug.strip().lower().replace("_", "-").replace(" ", "-")
    if key not in VIDEO_STYLE_TEMPLATES:
        valid = ", ".join(sorted(VIDEO_STYLE_TEMPLATES))
        raise ValueError(f"Unknown video style template {slug!r}. Available templates: {valid}")
    return VIDEO_STYLE_TEMPLATES[key].with_overrides(**overrides)


def list_video_style_templates() -> list[dict[str, Any]]:
    return [
        {
            "name": t.name,
            "slug": t.slug,
            "description": t.description,
            "transition": t.transition,
            "studio_transition": t.studio_transition,
            "music_genre": t.music_genre,
            "color_accent": t.color_accent,
            "title_position": t.title_position,
            "studio_template_id": t.studio_template_id,
            "studio_caption_style": t.studio_caption_style,
        }
        for t in VIDEO_STYLE_TEMPLATES.values()
    ]


def apply_video_style_template(
    config: ChannelConfig,
    template_slug: str,
    **overrides: Any,
) -> tuple[ChannelConfig, dict[str, Any]]:
    """Return a new ``ChannelConfig`` with the template's Studio defaults applied plus treatment metadata.

    The input *config* is never mutated.
    """
    tmpl = get_video_style_template(template_slug, **overrides)
    studio_music = tmpl.music_genre.strip().lower().replace("_", "-") if tmpl.music_genre else None
    updated = config.model_copy(
        update={
            "template": tmpl.studio_template_id,
            "caption_style": tmpl.studio_caption_style,
            "transition": tmpl.studio_transition,
            "music": studio_music,
            "video_style": tmpl.slug,
        }
    )
    treatment = {
        "video_template_slug": tmpl.slug,
        "transition": tmpl.transition,
        "studio_transition": tmpl.studio_transition,
        "music_genre": tmpl.music_genre,
        "thumbnail_style": tmpl.thumbnail_style,
        "color_accent": tmpl.color_accent,
        "title_position": tmpl.title_position,
        "title_font_size": tmpl.title_font_size,
        "caption_style": dict(tmpl.caption_style),
    }
    return updated, treatment


# =========================================================================
# 10 Whole-Video Look Styles (G88)
# =========================================================================


class WholeVideoStyle(BaseModel):
    """Complete look preset combining prompt direction, color grade, captions, voice, and music mood."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str
    description: str

    # Image generation
    image_prompt_prefix: str
    image_prompt_suffix: str
    visual_style_slug: str | None = None

    # Color grade (ffmpeg eq + vignette)
    contrast: float = 1.05
    brightness: float = 0.008
    saturation: float = 1.1
    gamma: float = 0.96
    vignette: str = "PI/5"

    # Captions
    subtitle_color: str = "#FFFFFF"
    highlight_color: str = "#FFD700"
    words_per_group: int = Field(default=3, ge=1, le=6)
    font_size: int = Field(default=40, ge=16, le=200)
    caption_style_id: str = "pop"

    # Title cards
    title_bg: str = "#0a0a0a"
    title_accent: str = "#FFD700"

    # Voice & music
    recommended_voice: str = "onyx"
    studio_voice: str = "am_michael"
    music_mood: str = "cinematic"

    def with_overrides(self, **overrides: Any) -> WholeVideoStyle:
        if not overrides:
            return self
        data = self.model_dump()
        data.update(overrides)
        return WholeVideoStyle.model_validate(data)

    def build_image_prompt(self, topic_context: str, narration_text: str) -> str:
        """Build a style-directed image prompt for any topic + narration snippet."""
        if not self.image_prompt_prefix:
            return ""
        return (
            f"{self.image_prompt_prefix} depicting a scene related to: {narration_text[:100]}. "
            f"Context: {topic_context[:50]}. {self.image_prompt_suffix}"
        )

    def ffmpeg_grade_filter(self) -> str:
        return (
            f"eq=contrast={self.contrast}:brightness={self.brightness}:"
            f"saturation={self.saturation}:gamma={self.gamma},"
            f"vignette={self.vignette}"
        )


_RAW_WHOLE_VIDEO_STYLES: tuple[WholeVideoStyle, ...] = (
    WholeVideoStyle(
        id="oil_painting",
        slug="oil-painting",
        name="Oil Painting",
        description="Museum-quality impressionist paintings. Perfect for history, finance, storytelling.",
        image_prompt_prefix=(
            "Oil painting, impressionist style, dramatic moody lighting, museum quality artwork, rich textures,"
        ),
        image_prompt_suffix="16:9 cinematic composition, no text in image, highly detailed brushwork",
        visual_style_slug="oil-painting",
        contrast=1.06,
        brightness=0.008,
        saturation=1.1,
        gamma=0.96,
        highlight_color="#FFD700",
        caption_style_id="storytelling",
        recommended_voice="onyx",
        studio_voice="am_michael",
        music_mood="dark_cinematic",
    ),
    WholeVideoStyle(
        id="cinematic_realism",
        slug="cinematic-realism",
        name="Cinematic Realism",
        description="Photorealistic cinematic scenes. Great for business, tech, lifestyle.",
        image_prompt_prefix=(
            "Cinematic photograph, photorealistic, dramatic lighting, shallow depth of field, film grain,"
        ),
        image_prompt_suffix="16:9 widescreen, professional cinematography, 4K quality, no text",
        visual_style_slug="cinematic",
        contrast=1.08,
        brightness=0.01,
        saturation=1.05,
        gamma=0.95,
        highlight_color="#10a37f",
        title_accent="#10a37f",
        caption_style_id="cinematic",
        recommended_voice="echo",
        studio_voice="am_adam",
        music_mood="upbeat_cinematic",
    ),
    WholeVideoStyle(
        id="anime_illustration",
        slug="anime-illustration",
        name="Anime / Illustration",
        description="Stylized anime art. Perfect for storytelling, gaming, pop culture.",
        image_prompt_prefix="Anime illustration, highly detailed, vibrant colors, studio quality,",
        image_prompt_suffix="16:9 widescreen, dynamic composition, clean linework, no text",
        visual_style_slug="anime",
        contrast=1.1,
        brightness=0.02,
        saturation=1.3,
        gamma=0.98,
        highlight_color="#FF6B6B",
        title_accent="#FF6B6B",
        caption_style_id="gradient_pop",
        recommended_voice="nova",
        studio_voice="af_bella",
        music_mood="energetic",
    ),
    WholeVideoStyle(
        id="watercolor",
        slug="watercolor",
        name="Watercolor",
        description="Soft, dreamy watercolor scenes. Ideal for wellness, spirituality, nature.",
        image_prompt_prefix="Watercolor painting, soft and dreamy, gentle lighting, ethereal atmosphere,",
        image_prompt_suffix="16:9 composition, delicate brushstrokes, pastel tones, no text",
        visual_style_slug="watercolor",
        contrast=1.02,
        brightness=0.015,
        saturation=0.95,
        gamma=1.0,
        vignette="PI/7",
        highlight_color="#7C9FF5",
        title_accent="#7C9FF5",
        caption_style_id="meditation_calm",
        recommended_voice="shimmer",
        studio_voice="af_nicole",
        music_mood="ambient_calm",
    ),
    WholeVideoStyle(
        id="dark_noir",
        slug="dark-noir",
        name="Dark Noir",
        description="High-contrast film noir. Perfect for crime, mystery, conspiracy, true crime.",
        image_prompt_prefix=(
            "Film noir style, high contrast black and white with selective color, dramatic shadows, moody,"
        ),
        image_prompt_suffix="16:9 cinematic, atmospheric, gritty detail, no text",
        visual_style_slug="cinematic",
        contrast=1.15,
        brightness=-0.01,
        saturation=0.7,
        gamma=0.9,
        vignette="PI/4",
        highlight_color="#FF4444",
        title_accent="#FF4444",
        caption_style_id="shadow_depth",
        recommended_voice="onyx",
        studio_voice="bm_george",
        music_mood="dark_suspense",
    ),
    WholeVideoStyle(
        id="retro_vintage",
        slug="retro-vintage",
        name="Retro Vintage",
        description="70s/80s vintage aesthetic. Great for nostalgia, music, pop culture, history.",
        image_prompt_prefix="Retro vintage photograph, 1970s aesthetic, warm film tones, grain texture,",
        image_prompt_suffix="16:9 composition, authentic period feel, analog warmth, no text",
        visual_style_slug="cinematic",
        contrast=1.05,
        brightness=0.02,
        saturation=1.2,
        gamma=0.93,
        highlight_color="#F5A623",
        title_accent="#F5A623",
        caption_style_id="retro_vhs",
        recommended_voice="fable",
        studio_voice="bm_george",
        music_mood="retro_synth",
    ),
    WholeVideoStyle(
        id="corporate_clean",
        slug="corporate-clean",
        name="Corporate Clean",
        description="Professional, minimal design. Business, SaaS, marketing, B2B content.",
        image_prompt_prefix=(
            "Clean professional photograph, modern office setting, bright natural lighting, minimal design,"
        ),
        image_prompt_suffix="16:9 composition, sharp focus, corporate style, no text, white space",
        visual_style_slug="minimalist",
        contrast=1.03,
        brightness=0.015,
        saturation=1.0,
        gamma=1.0,
        vignette="PI/8",
        highlight_color="#10a37f",
        title_accent="#10a37f",
        caption_style_id="finance_serious",
        recommended_voice="echo",
        studio_voice="am_adam",
        music_mood="corporate_upbeat",
    ),
    WholeVideoStyle(
        id="sci_fi_futuristic",
        slug="sci-fi-futuristic",
        name="Sci-Fi Futuristic",
        description="Neon-lit cyberpunk/sci-fi. AI, technology, future trends, space.",
        image_prompt_prefix="Futuristic sci-fi scene, neon lighting, cyberpunk aesthetic, holographic elements,",
        image_prompt_suffix="16:9 cinematic, dark with vibrant neon accents, highly detailed, no text",
        visual_style_slug="3d-render",
        contrast=1.1,
        brightness=0.005,
        saturation=1.25,
        gamma=0.94,
        highlight_color="#00F5FF",
        title_accent="#00F5FF",
        caption_style_id="neon_glow",
        recommended_voice="alloy",
        studio_voice="af_sky",
        music_mood="electronic_ambient",
    ),
    WholeVideoStyle(
        id="nature_documentary",
        slug="nature-documentary",
        name="Nature Documentary",
        description="BBC Earth quality nature scenes. Wildlife, environment, science, geography.",
        image_prompt_prefix=(
            "National Geographic style photograph, stunning nature scene, golden hour lighting, breathtaking,"
        ),
        image_prompt_suffix=(
            "16:9 landscape, ultra sharp, vivid natural colors, no text, professional wildlife photography"
        ),
        visual_style_slug="photorealistic",
        contrast=1.04,
        brightness=0.01,
        saturation=1.15,
        gamma=0.97,
        vignette="PI/6",
        highlight_color="#4CAF50",
        title_accent="#4CAF50",
        caption_style_id="documentary",
        recommended_voice="nova",
        studio_voice="bf_emma",
        music_mood="orchestral_nature",
    ),
    WholeVideoStyle(
        id="stock_footage",
        slug="stock-footage",
        name="Stock Footage",
        description="Real stock video clips from Pexels/Pixabay. Traditional B-roll style for any topic.",
        image_prompt_prefix="",
        image_prompt_suffix="",
        visual_style_slug=None,
        contrast=1.05,
        brightness=0.008,
        saturation=1.08,
        gamma=0.97,
        highlight_color="#FFFFFF",
        title_accent="#10a37f",
        caption_style_id="pop",
        recommended_voice="echo",
        studio_voice="am_adam",
        music_mood="cinematic",
    ),
)

WHOLE_VIDEO_STYLES: dict[str, WholeVideoStyle] = {s.id: s for s in _RAW_WHOLE_VIDEO_STYLES}
_STYLE_SLUG_TO_ID: dict[str, str] = {s.slug: s.id for s in _RAW_WHOLE_VIDEO_STYLES}


def get_whole_video_style(style_id: str, **overrides: Any) -> WholeVideoStyle:
    """Retrieve a whole-video style by underscore id or hyphenated slug, with optional overrides."""
    cleaned = style_id.strip().lower()
    key = cleaned.replace("-", "_").replace(" ", "_")
    if key in WHOLE_VIDEO_STYLES:
        return WHOLE_VIDEO_STYLES[key].with_overrides(**overrides)
    slug = cleaned.replace("_", "-").replace(" ", "-")
    if slug in _STYLE_SLUG_TO_ID:
        return WHOLE_VIDEO_STYLES[_STYLE_SLUG_TO_ID[slug]].with_overrides(**overrides)
    raise ValueError(f"Unknown style: {style_id!r}. Available: {list(WHOLE_VIDEO_STYLES.keys())}")


def list_whole_video_styles() -> list[dict[str, Any]]:
    return [
        {
            "id": s.id,
            "slug": s.slug,
            "name": s.name,
            "description": s.description,
            "visual_style_slug": s.visual_style_slug,
            "recommended_voice": s.recommended_voice,
            "studio_voice": s.studio_voice,
            "music_mood": s.music_mood,
        }
        for s in WHOLE_VIDEO_STYLES.values()
    ]


def build_style_image_prompt(topic_context: str, narration_text: str, style: WholeVideoStyle | str) -> str:
    resolved = get_whole_video_style(style) if isinstance(style, str) else style
    return resolved.build_image_prompt(topic_context, narration_text)


def get_style_ffmpeg_grade(style: WholeVideoStyle | str) -> str:
    resolved = get_whole_video_style(style) if isinstance(style, str) else style
    return resolved.ffmpeg_grade_filter()


# =========================================================================
# Coin Financials illustration & keyword treatment (G89)
# =========================================================================

COIN_FINANCIALS_PRIORITY_KEYWORDS: frozenset[str] = frozenset(
    {
        "money",
        "bank",
        "billion",
        "trillion",
        "million",
        "dollar",
        "wealth",
        "crash",
        "crisis",
        "collapse",
        "secret",
        "hidden",
        "power",
        "control",
        "federal",
        "reserve",
        "gold",
        "debt",
        "inflation",
        "economy",
        "market",
        "stock",
        "invest",
        "profit",
        "loss",
        "trade",
        "wall",
        "street",
        "government",
        "central",
        "tax",
        "system",
        "scheme",
        "fraud",
        "steal",
        "war",
        "risk",
        "dangerous",
        "warning",
        "destroyed",
        "massive",
        "huge",
        "incredible",
        "shocking",
        "terrifying",
        "panic",
        "ai",
        "automated",
        "technology",
        "software",
        "algorithm",
        "data",
        "wholesaling",
        "property",
        "real",
        "estate",
        "deal",
        "contract",
    }
)


class CoinFinancialsPreset(BaseModel):
    """Coin Financials oil-painting, Ken Burns movement, image density, and keyword-highlight treatment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Image generation & density
    image_style: str = "oil painting, impressionist style, dramatic lighting, moody atmospheric, historical"
    visual_style_slug: str = "oil-painting"
    image_size: str = "1792x1024"
    images_per_section: int = Field(default=8, ge=1, le=30)

    # Ken Burns slow movement
    ken_burns_scale: float = Field(default=1.05, ge=1.0, le=1.5)
    ken_burns_speed: float = Field(default=0.05, ge=0.0, le=0.5)
    clip_duration_s: float = Field(default=5.0, gt=0.5, le=30.0)

    # Subtitle treatment (2-3 word groups, yellow keyword highlight, bottom center)
    subtitle_font: str = "Montserrat-Bold"
    subtitle_size: int = Field(default=42, ge=16, le=200)
    subtitle_words_per_group: int = Field(default=3, ge=1, le=6)
    subtitle_color: str = "#FFFFFF"
    subtitle_highlight_color: str = "#FFD700"
    subtitle_position: str = "bottom_center"
    subtitle_margin_bottom: int = Field(default=80, ge=0, le=300)

    # Color grade
    contrast: float = 1.06
    brightness: float = 0.008
    saturation: float = 1.1
    gamma: float = 0.96
    vignette: str = "PI/5"

    # Optional caller-supplied watermark (never hardcoded onto screen unless caller provides project branding)
    watermark_text: str | None = None
    watermark_position: str = "top-left"
    watermark_opacity: float = Field(default=0.4, ge=0.05, le=1.0)

    # Audio & title cards
    recommended_voice: str = "onyx"
    studio_voice: str = "am_michael"
    music_volume_db: float = -14.0
    title_bg: str = "#0a0a0a"
    title_color: str = "#FFFFFF"
    title_accent: str = "#FFD700"
    title_duration_s: float = Field(default=2.5, gt=0.2, le=15.0)

    def build_image_prompt(self, narration_text: str, topic: str) -> str:
        """Build an oil-painting prompt matching the narration and topic context."""
        return (
            f"{self.image_style}, depicting a scene related to: {narration_text[:100]}. "
            f"Topic context: {topic}. "
            f"High detail, rich textures, museum quality, no text in image, "
            f"16:9 aspect ratio, cinematic composition"
        )

    def ffmpeg_grade_filter(self) -> str:
        return (
            f"eq=contrast={self.contrast}:brightness={self.brightness}:"
            f"saturation={self.saturation}:gamma={self.gamma},"
            f"vignette={self.vignette}"
        )

    def to_caption_style_spec(self) -> CaptionStyleSpec:
        """Return a Studio ``CaptionStyleSpec`` matching the Coin Financials caption treatment."""
        base = resolve_caption_style("highlight")
        hi = self.subtitle_highlight_color.upper()
        return base.model_copy(
            update={
                "id": "coin-financials",
                "name": "Coin Financials",
                "description": "Bold white bottom-center captions with one gold-highlighted keyword.",
                "caption_style": CaptionStyle(
                    font_size=max(36, min(140, round(self.subtitle_size * 1.45))),
                    text_color=self.subtitle_color.upper(),
                    stroke_color="#000000",
                    stroke_width=8,
                    box_color=None,
                    y_ratio=0.72,
                ),
                "accent_color": hi,
                "highlight_colors": (hi,),
                "font_name": self.subtitle_font,
                "words_per_page": self.subtitle_words_per_group,
                "uppercase": False,
                "keyword_highlight_mode": "priority_keyword",
            }
        )


def select_highlight_keyword_index(
    words: Sequence[str],
    *,
    extra_keywords: Sequence[str] = (),
) -> int:
    """Pick the index of the most important word in a subtitle group to highlight.

    Prioritizes financial/impact terms from ``COIN_FINANCIALS_PRIORITY_KEYWORDS`` plus any
    caller-supplied ``extra_keywords``, then numeric tokens, then defaults to the last word.
    Raises ``ValueError`` when *words* is empty.
    """
    if not words:
        raise ValueError("words must not be empty")
    extra = {w.strip().lower() for w in extra_keywords if w and w.strip()}
    priority = COIN_FINANCIALS_PRIORITY_KEYWORDS | extra
    for idx, word in enumerate(words):
        cleaned = re.sub(r"^[^\w]+|[^\w]+$", "", word.lower())
        if cleaned in priority:
            return idx
    for idx, word in enumerate(words):
        if any(ch.isdigit() for ch in word):
            return idx
    return len(words) - 1


class ResolvedVideoStyle(BaseModel):
    """Dedicated resolved treatment for whole-video look styles, video templates, and Coin Financials."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["whole_video", "template", "coin_financials"]
    id: str
    slug: str
    name: str
    description: str = ""
    visuals: Literal["ai", "stock"] | None = None
    visual_style_spec: dict[str, Any] | None = None
    image_prompt_prefix: str = ""
    image_prompt_suffix: str = ""
    grade_filter: str | None = None
    recommended_voice: str | None = None
    studio_voice: str | None = None
    music_mood: str | None = None
    music: str | None = None
    caption_style: str | None = None
    transition: str | None = None
    studio_template_id: str | None = None
    thumbnail_style: str | None = None
    color_accent: str | None = None
    title_position: TitlePosition | None = None
    title_font_size: int | None = None
    images_per_section: int | None = None
    motion_pattern: tuple[str, ...] | None = None
    ken_burns_scale: float | None = None
    clip_duration_s: float | None = None
    watermark_text: str | None = None

    def build_scene_prompt(self, topic: str, narration_text: str) -> str:
        """Build a style-directed visual prompt for a scene, or empty string for stock-only styles."""
        if self.kind == "coin_financials":
            return CoinFinancialsPreset().build_image_prompt(narration_text, topic)
        if not self.image_prompt_prefix:
            return ""
        return (
            f"{self.image_prompt_prefix} depicting a scene related to: {narration_text[:100]}. "
            f"Context: {topic[:50]}. {self.image_prompt_suffix}"
        )


def resolve_video_style(style_ref: str, **overrides: Any) -> ResolvedVideoStyle:
    """Resolve a whole-video look style, video style template, or ``coin_financials`` without touching
    built-in or tenant custom ``visual_styles`` slugs.
    """
    cleaned = style_ref.strip().lower()
    if not cleaned:
        raise ValueError("video_style cannot be blank")
    us_key = cleaned.replace("-", "_").replace(" ", "_")
    hy_key = cleaned.replace("_", "-").replace(" ", "-")

    if us_key == "coin_financials":
        preset = CoinFinancialsPreset(**overrides) if overrides else CoinFinancialsPreset()
        prompt_suffix = f"{preset.image_style}, high detail, rich textures, museum quality, 16:9 cinematic composition"
        return ResolvedVideoStyle(
            kind="coin_financials",
            id="coin_financials",
            slug="coin-financials",
            name="Coin Financials",
            description="Oil painting visuals, 8 images/section density, Ken Burns push-in, and gold keyword captions.",
            visual_style_spec={
                "id": "coin-financials",
                "name": "Coin Financials",
                "description": "Impressionist oil-painting illustration treatment.",
                "prompt_suffix": prompt_suffix,
                "negative_prompt": "text, watermark, modern smartphone snapshot, digital vector",
                "origin": "builtin",
            },
            image_prompt_prefix=preset.image_style,
            image_prompt_suffix="High detail, rich textures, museum quality, no text in image, 16:9 aspect ratio",
            grade_filter=preset.ffmpeg_grade_filter(),
            recommended_voice=preset.recommended_voice,
            studio_voice=preset.studio_voice,
            music_mood="dark_cinematic",
            music="dark-cinematic",
            caption_style="coin-financials",
            transition="fade",
            thumbnail_style=preset.image_style,
            color_accent=preset.title_accent,
            images_per_section=preset.images_per_section,
            motion_pattern=("push_in",),
            ken_burns_scale=preset.ken_burns_scale,
            clip_duration_s=preset.clip_duration_s,
            watermark_text=preset.watermark_text,
        )

    if us_key in WHOLE_VIDEO_STYLES or hy_key in _STYLE_SLUG_TO_ID:
        style = get_whole_video_style(style_ref, **overrides)
        spec_snapshot: dict[str, Any] | None = None
        visuals_mode: Literal["ai", "stock"] | None = None
        if style.id == "stock_footage":
            visuals_mode = "stock"
        else:
            combined_prompt = f"{style.image_prompt_prefix} {style.image_prompt_suffix}".strip()
            spec_snapshot = {
                "id": style.slug,
                "name": style.name,
                "description": style.description,
                "prompt_suffix": combined_prompt,
                "origin": "builtin",
            }
        resolved_cap = resolve_caption_style(style.caption_style_id).id
        return ResolvedVideoStyle(
            kind="whole_video",
            id=style.id,
            slug=style.slug,
            name=style.name,
            description=style.description,
            visuals=visuals_mode,
            visual_style_spec=spec_snapshot,
            image_prompt_prefix=style.image_prompt_prefix,
            image_prompt_suffix=style.image_prompt_suffix,
            grade_filter=style.ffmpeg_grade_filter(),
            recommended_voice=style.recommended_voice,
            studio_voice=style.studio_voice,
            music_mood=style.music_mood,
            music=style.music_mood.strip().lower().replace("_", "-"),
            caption_style=resolved_cap,
            thumbnail_style=style.image_prompt_prefix.rstrip(", ") or style.description,
            color_accent=style.title_accent,
        )

    if hy_key in VIDEO_STYLE_TEMPLATES:
        tmpl = get_video_style_template(style_ref, **overrides)
        resolved_cap = resolve_caption_style(tmpl.studio_caption_style).id
        return ResolvedVideoStyle(
            kind="template",
            id=tmpl.slug,
            slug=tmpl.slug,
            name=tmpl.name,
            description=tmpl.description,
            music_mood=tmpl.music_genre,
            music=tmpl.music_genre.strip().lower().replace("_", "-"),
            caption_style=resolved_cap,
            transition=tmpl.studio_transition,
            studio_template_id=tmpl.studio_template_id,
            thumbnail_style=tmpl.thumbnail_style,
            color_accent=tmpl.color_accent,
            title_position=tmpl.title_position,
            title_font_size=tmpl.title_font_size,
        )

    valid = sorted([*WHOLE_VIDEO_STYLES.keys(), *VIDEO_STYLE_TEMPLATES.keys(), "coin_financials"])
    raise ValueError(f"Unknown video style {style_ref!r}. Available: {', '.join(valid)}")


def is_known_video_style(style_ref: str) -> bool:
    if not isinstance(style_ref, str) or not style_ref.strip():
        return False
    try:
        resolve_video_style(style_ref)
        return True
    except ValueError:
        return False


__all__ = [
    "COIN_FINANCIALS_PRIORITY_KEYWORDS",
    "VIDEO_STYLE_TEMPLATES",
    "WHOLE_VIDEO_STYLES",
    "CoinFinancialsPreset",
    "ResolvedVideoStyle",
    "VideoStyleTemplate",
    "WholeVideoStyle",
    "apply_video_style_template",
    "build_style_image_prompt",
    "get_style_ffmpeg_grade",
    "get_video_style_template",
    "get_whole_video_style",
    "is_known_video_style",
    "list_video_style_templates",
    "list_whole_video_styles",
    "resolve_video_style",
    "select_highlight_keyword_index",
]
