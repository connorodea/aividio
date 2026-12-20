"""Legacy caption presets, niche aliases, bundled Montserrat fonts, and custom style builder (G91).

Translates all 41 named caption presets and 20 niche mappings from Aividio into idiomatic
``video_studio.caption_styles.CaptionStyleSpec`` objects while preserving typography, outline,
highlight, timing, and fallback semantics. Native ``video_studio.caption_styles.STYLES`` remain
canonical and unchanged; this module extends lookup, alias resolution, niche selection, and
per-field custom overrides.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio.caption_styles import (
    DEFAULT_STYLE,
    FONT_PATH,
    STYLES,
    Animation,
    CaptionStyleSpec,
)
from video_studio.timeline import CaptionStyle

_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
MONTSERRAT_BOLD_PATH = _FONTS_DIR / "Montserrat-Bold.ttf"
MONTSERRAT_SEMIBOLD_PATH = _FONTS_DIR / "Montserrat-SemiBold.ttf"
MONTSERRAT_LICENSE_PATH = _FONTS_DIR / "OFL-Montserrat.txt"

_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")


def _slug_id(name: str) -> str:
    cleaned = _NON_SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return cleaned or "custom-caption"


def _normalize_key(name: str) -> str:
    return name.strip().lower().replace("-", "_").replace(" ", "_")


def resolve_bundled_font_path(font_name: str | None) -> Path:
    """Resolve a requested font family name to a bundled TTF when shipped, else DejaVu Sans Bold."""
    if not font_name:
        return FONT_PATH
    lower = font_name.strip().lower()
    if "montserrat" in lower:
        if "semibold" in lower or "semi-bold" in lower or "semi bold" in lower:
            if MONTSERRAT_SEMIBOLD_PATH.is_file():
                return MONTSERRAT_SEMIBOLD_PATH
        if MONTSERRAT_BOLD_PATH.is_file():
            return MONTSERRAT_BOLD_PATH
    return FONT_PATH


def bundled_font_license(font_path: Path) -> str:
    """Return the SPDX-style license identifier for a bundled font file (matches shipped LICENSE notice)."""
    resolved = font_path.resolve()
    if resolved in {MONTSERRAT_BOLD_PATH.resolve(), MONTSERRAT_SEMIBOLD_PATH.resolve()}:
        return "OFL-1.1"
    if resolved == FONT_PATH.resolve():
        return "Bitstream-Vera"
    return "OFL-1.1"


def _map_animation(animation: str, highlight_style: str) -> Animation:
    """Map legacy animation + highlight_style onto Studio's rasterizer Animation literals."""
    if highlight_style == "word_bg":
        return "boxed"
    if highlight_style == "underline":
        return "underline"
    if animation == "karaoke":
        return "sweep"
    if animation in ("bounce", "shake", "wave"):
        return "bounce"
    if animation == "pop":
        return "pop"
    if animation in ("fade", "slide_up", "typewriter"):
        return "fade"
    if animation == "glow":
        return "highlight"
    if animation == "none":
        return "static"
    return "highlight"


def _map_y_ratio(position: str, margin_bottom: int) -> float:
    """Map legacy position + margin into Studio's safe vertical band [0.22..0.76]."""
    if position == "top":
        return 0.24
    if position == "center":
        return 0.50
    # bottom: higher margin_bottom moves slightly higher inside the safe lower band
    shift = max(0, min(80, margin_bottom - 35)) * 0.001
    return round(min(0.76, max(0.64, 0.74 - shift)), 3)


def _scale_font_size(legacy_size: int) -> int:
    """Scale legacy ASS base point sizes (38-64) to Studio's 1080p canvas scale (54-112)."""
    return max(36, min(140, round(legacy_size * 1.45)))


def _scale_stroke_width(outline_width: int) -> int:
    return max(0, min(18, round(outline_width * 2)))


@dataclass(frozen=True)
class LegacyCaptionPreset:
    """Full fidelity record of one legacy caption preset and its Studio translation."""

    name: str
    display_name: str
    description: str
    font_name: str = "Montserrat-Bold"
    font_size: int = 56
    primary_color: str = "#FFFFFF"
    highlight_colors: tuple[str, ...] = ("#FFD700",)
    outline_color: str = "#000000"
    outline_width: int = 3
    shadow_color: str | None = "#000000"
    shadow_depth: int = 2
    words_per_line: int = 3
    position: str = "center"
    margin_bottom: int = 50
    animation: str = "none"
    highlight_style: str = "word_color"
    transition: str = "cut"
    word_gap_ms: int = 0
    uppercase: bool = True

    @property
    def slug(self) -> str:
        return _slug_id(self.name)

    @property
    def ass_alignment(self) -> int:
        return {"center": 5, "bottom": 2, "top": 8}.get(self.position, 5)

    @property
    def ass_margin_v(self) -> int:
        return 30 if self.position == "top" else self.margin_bottom

    @property
    def studio_animation(self) -> Animation:
        return _map_animation(self.animation, self.highlight_style)

    @property
    def font_path(self) -> Path:
        return resolve_bundled_font_path(self.font_name)

    def to_style_spec(self, *, style_id: str | None = None) -> CaptionStyleSpec:
        """Translate this legacy preset into a validated Studio ``CaptionStyleSpec``."""
        text_color = self.primary_color.upper()
        # Preserve hollow/outline-only presets with readable near-transparent fill inside Pillow
        if len(text_color) == 9 and text_color.endswith("00"):
            text_color = "#FFFFFF20"
        accent = self.highlight_colors[0].upper() if self.highlight_colors else "#FFD700"
        if len(accent) == 9:
            accent = accent[:7]
        stroke_color = self.outline_color.upper()
        if len(stroke_color) == 9:
            stroke_color = stroke_color[:7]

        anim = self.studio_animation
        # When highlight_style is word_bg, Studio's boxed animation renders an active-word box;
        # avoid double-boxing the full line unless the preset specifically has 0 outline and static animation.
        box_color: str | None = None
        if anim == "static" and self.outline_width == 0:
            box_color = "#000000B4"

        hi_colors = tuple(c.upper()[:7] for c in self.highlight_colors if c)
        return CaptionStyleSpec(
            id=style_id or self.slug,
            name=self.display_name,
            description=self.description,
            animation=anim,
            caption_style=CaptionStyle(
                font_size=_scale_font_size(self.font_size),
                text_color=text_color,
                stroke_color=stroke_color,
                stroke_width=_scale_stroke_width(self.outline_width),
                box_color=box_color,
                y_ratio=_map_y_ratio(self.position, self.margin_bottom),
            ),
            accent_color=accent,
            uppercase=self.uppercase,
            words_per_page=max(1, min(6, self.words_per_line)),
            emoji=False,
            font_name=self.font_name,
            highlight_colors=hi_colors,
            word_gap_ms=max(0, min(2000, int(self.word_gap_ms))),
        )

    def to_summary_dict(self) -> dict[str, Any]:
        spec = self.to_style_spec()
        return {
            "name": self.name,
            "id": spec.id,
            "display_name": self.display_name,
            "description": self.description,
            "font_name": self.font_name,
            "legacy_animation": self.animation,
            "studio_animation": spec.animation,
            "highlight_style": self.highlight_style,
            "highlight_colors": list(self.highlight_colors),
            "words_per_line": self.words_per_line,
            "position": self.position,
            "word_gap_ms": self.word_gap_ms,
            "caption_style": spec.caption_style.model_dump(),
            "accent_color": spec.accent_color,
        }


# All 41 named legacy presets from Aividio, ordered identically to the source registry.
_RAW_LEGACY_PRESETS: tuple[LegacyCaptionPreset, ...] = (
    # Creator-inspired (7)
    LegacyCaptionPreset(
        name="hormozi",
        display_name="Hormozi",
        description="Alex Hormozi style -- bold Montserrat, gold + red word highlights, pop animation.",
        font_name="Montserrat-ExtraBold",
        font_size=56,
        primary_color="#FFFFFF",
        highlight_colors=("#FFD700", "#FF4444"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="mrbeast",
        display_name="MrBeast",
        description="MrBeast style -- Impact font, big & colourful with bounce animation.",
        font_name="Impact",
        font_size=64,
        primary_color="#FFFFFF",
        highlight_colors=("#FF0000", "#00FF00", "#FFFF00"),
        outline_color="#000000",
        outline_width=5,
        shadow_color="#000000",
        shadow_depth=4,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="bounce",
        highlight_style="word_bg",
        transition="cut",
        word_gap_ms=50,
    ),
    LegacyCaptionPreset(
        name="ali_abdaal",
        display_name="Ali Abdaal",
        description="Ali Abdaal style -- clean sans-serif, soft blue highlight, gentle fade.",
        font_name="Inter-SemiBold",
        font_size=48,
        primary_color="#FFFFFF",
        highlight_colors=("#4A90D9", "#6EC1E4"),
        outline_color="#1A1A2E",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="bottom",
        margin_bottom=60,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=40,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="iman_gadzhi",
        display_name="Iman Gadzhi",
        description="Iman Gadzhi style -- bold white text, orange/red accents, pop-in.",
        font_name="Poppins-Bold",
        font_size=54,
        primary_color="#FFFFFF",
        highlight_colors=("#FF6B35", "#FF2E2E"),
        outline_color="#000000",
        outline_width=3,
        shadow_color="#1A0A00",
        shadow_depth=2,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=70,
    ),
    LegacyCaptionPreset(
        name="garyvee",
        display_name="GaryVee",
        description="GaryVee style -- big Impact text, yellow highlight, energetic bounce.",
        font_name="Impact",
        font_size=60,
        primary_color="#FFFFFF",
        highlight_colors=("#FFDD00", "#FF3333"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=45,
        animation="bounce",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=50,
    ),
    LegacyCaptionPreset(
        name="huberman",
        display_name="Huberman",
        description="Andrew Huberman style -- professional serif, subtle highlight, clean.",
        font_name="Georgia",
        font_size=46,
        primary_color="#FFFFFF",
        highlight_colors=("#3B82F6",),
        outline_color="#111827",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=55,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=30,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="logan_paul",
        display_name="Logan Paul",
        description="Logan Paul / PRIME style -- bold, neon green highlights, shake.",
        font_name="Montserrat-Black",
        font_size=58,
        primary_color="#FFFFFF",
        highlight_colors=("#00FF88", "#00DDFF"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#003322",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="shake",
        highlight_style="word_bg",
        transition="cut",
        word_gap_ms=60,
    ),
    # Style-based (34)
    LegacyCaptionPreset(
        name="minimal_white",
        display_name="Minimal White",
        description="Clean white text on dark -- no animation, minimal styling.",
        font_name="Helvetica",
        font_size=44,
        primary_color="#FFFFFF",
        highlight_colors=("#FFFFFF",),
        outline_color="#000000",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=50,
        animation="none",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=0,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="minimal_black",
        display_name="Minimal Black",
        description="Black text on light backgrounds -- clean and readable.",
        font_name="Helvetica",
        font_size=44,
        primary_color="#1A1A1A",
        highlight_colors=("#333333",),
        outline_color="#FFFFFF",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=50,
        animation="none",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=0,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="neon_glow",
        display_name="Neon Glow",
        description="Neon-coloured text with a bloom/glow effect.",
        font_name="Montserrat-Bold",
        font_size=52,
        primary_color="#00FFFF",
        highlight_colors=("#FF00FF", "#FFFF00", "#00FF00"),
        outline_color="#000033",
        outline_width=2,
        shadow_color="#00FFFF",
        shadow_depth=0,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="glow",
        highlight_style="word_glow",
        transition="crossfade",
        word_gap_ms=80,
    ),
    LegacyCaptionPreset(
        name="gradient_pop",
        display_name="Gradient Pop",
        description="Words pop in with cycling gradient colours.",
        font_name="Poppins-Bold",
        font_size=54,
        primary_color="#FFFFFF",
        highlight_colors=("#FF6B6B", "#4ECDC4", "#FFE66D"),
        outline_color="#000000",
        outline_width=3,
        shadow_color="#000000",
        shadow_depth=2,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=70,
    ),
    LegacyCaptionPreset(
        name="typewriter",
        display_name="Typewriter",
        description="Characters appear one by one, typewriter-style.",
        font_name="Courier New",
        font_size=44,
        primary_color="#00FF00",
        highlight_colors=("#00FF00",),
        outline_color="#001100",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=50,
        animation="typewriter",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=30,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="karaoke_classic",
        display_name="Karaoke Classic",
        description="Classic karaoke progressive fill -- yellow over white.",
        font_name="Arial-Bold",
        font_size=52,
        primary_color="#FFFFFF",
        highlight_colors=("#FFD700",),
        outline_color="#000000",
        outline_width=3,
        shadow_color="#000000",
        shadow_depth=2,
        words_per_line=4,
        position="bottom",
        margin_bottom=55,
        animation="karaoke",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=0,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="karaoke_glow",
        display_name="Karaoke Glow",
        description="Karaoke fill with glow on the active word.",
        font_name="Montserrat-Bold",
        font_size=54,
        primary_color="#FFFFFF",
        highlight_colors=("#FF6EC7",),
        outline_color="#330033",
        outline_width=2,
        shadow_color="#FF6EC7",
        shadow_depth=0,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="karaoke",
        highlight_style="word_glow",
        transition="crossfade",
        word_gap_ms=0,
    ),
    LegacyCaptionPreset(
        name="bounce_bold",
        display_name="Bounce Bold",
        description="Bold text with satisfying bounce-in animation.",
        font_name="Montserrat-ExtraBold",
        font_size=58,
        primary_color="#FFFFFF",
        highlight_colors=("#FF4444", "#44AAFF"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="bounce",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="slide_up",
        display_name="Slide Up",
        description="Words slide up from below into position.",
        font_name="Inter-Medium",
        font_size=48,
        primary_color="#FFFFFF",
        highlight_colors=("#6C5CE7",),
        outline_color="#000000",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="slide_up",
        highlight_style="word_color",
        transition="slide",
        word_gap_ms=50,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="wave_text",
        display_name="Wave Text",
        description="Words appear with a travelling wave-like vertical offset.",
        font_name="Poppins-SemiBold",
        font_size=50,
        primary_color="#FFFFFF",
        highlight_colors=("#00B4D8", "#0077B6"),
        outline_color="#000000",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="wave",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=80,
    ),
    LegacyCaptionPreset(
        name="fade_elegant",
        display_name="Fade Elegant",
        description="Elegant fade-in with crossfade transitions.",
        font_name="Playfair Display",
        font_size=46,
        primary_color="#FFFFFF",
        highlight_colors=("#C9A96E",),
        outline_color="#1A1A1A",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=60,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=40,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="highlight_box",
        display_name="Highlight Box",
        description="Coloured background box behind the currently active word.",
        font_name="Montserrat-Bold",
        font_size=52,
        primary_color="#FFFFFF",
        highlight_colors=("#FF0066", "#6600FF"),
        outline_color="#000000",
        outline_width=0,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_bg",
        transition="cut",
        word_gap_ms=50,
    ),
    LegacyCaptionPreset(
        name="underline_slide",
        display_name="Underline Slide",
        description="Animated underline on the currently spoken word.",
        font_name="Inter-SemiBold",
        font_size=48,
        primary_color="#FFFFFF",
        highlight_colors=("#FFD700",),
        outline_color="#000000",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="fade",
        highlight_style="underline",
        transition="cut",
        word_gap_ms=40,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="scale_pulse",
        display_name="Scale Pulse",
        description="Current word pulses up in size then settles back.",
        font_name="Montserrat-Bold",
        font_size=52,
        primary_color="#FFFFFF",
        highlight_colors=("#FF5555", "#55FF55"),
        outline_color="#000000",
        outline_width=3,
        shadow_color="#000000",
        shadow_depth=2,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_scale",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="color_cycle",
        display_name="Color Cycle",
        description="Words cycle through highlight colours in sequence.",
        font_name="Poppins-Bold",
        font_size=52,
        primary_color="#FFFFFF",
        highlight_colors=("#FF6B6B", "#4ECDC4", "#FFE66D", "#A78BFA"),
        outline_color="#000000",
        outline_width=3,
        shadow_color="#000000",
        shadow_depth=2,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="shadow_depth",
        display_name="Shadow Depth",
        description="Deep, dramatic drop shadow for cinematic look.",
        font_name="Montserrat-ExtraBold",
        font_size=56,
        primary_color="#FFFFFF",
        highlight_colors=("#FFD700",),
        outline_color="#000000",
        outline_width=2,
        shadow_color="#000000",
        shadow_depth=8,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="fade",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=40,
    ),
    LegacyCaptionPreset(
        name="outline_bold",
        display_name="Outline Bold",
        description="Thick outline with hollow-fill aesthetic and bold bounce.",
        font_name="Impact",
        font_size=60,
        primary_color="#00000000",
        highlight_colors=("#FF0000", "#00FF00"),
        outline_color="#FFFFFF",
        outline_width=6,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="bounce",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="retro_vhs",
        display_name="Retro VHS",
        description="VHS / glitch aesthetic -- distorted, noisy feel.",
        font_name="VCR OSD Mono",
        font_size=48,
        primary_color="#FFFFFF",
        highlight_colors=("#FF0000", "#00FF00", "#0000FF"),
        outline_color="#FF0000",
        outline_width=2,
        shadow_color="#0000FF",
        shadow_depth=3,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="shake",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=40,
    ),
    LegacyCaptionPreset(
        name="cinematic",
        display_name="Cinematic",
        description="Letter-spaced thin text, bottom-center -- film subtitle feel.",
        font_name="Roboto-Light",
        font_size=40,
        primary_color="#FFFFFF",
        highlight_colors=("#CCCCCC",),
        outline_color="#000000",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=6,
        position="bottom",
        margin_bottom=40,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=20,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="documentary",
        display_name="Documentary",
        description="Lowercase, subtle, professional documentary captions.",
        font_name="Source Sans Pro",
        font_size=42,
        primary_color="#E0E0E0",
        highlight_colors=("#FFFFFF",),
        outline_color="#1A1A1A",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=5,
        position="bottom",
        margin_bottom=45,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=20,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="podcast_clean",
        display_name="Podcast Clean",
        description="Clean sans-serif with minimal animation -- podcasts and talking heads.",
        font_name="Inter-Regular",
        font_size=44,
        primary_color="#FFFFFF",
        highlight_colors=("#60A5FA",),
        outline_color="#111827",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=55,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=30,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="tiktok_viral",
        display_name="TikTok Viral",
        description="Big, colourful, fast-paced -- optimised for TikTok engagement.",
        font_name="Montserrat-Black",
        font_size=62,
        primary_color="#FFFFFF",
        highlight_colors=("#FF0050", "#00F2EA", "#FFFC00"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_bg",
        transition="cut",
        word_gap_ms=40,
    ),
    LegacyCaptionPreset(
        name="shorts_energy",
        display_name="Shorts Energy",
        description="Bold, centre-screen, high contrast -- YouTube Shorts.",
        font_name="Montserrat-ExtraBold",
        font_size=60,
        primary_color="#FFFFFF",
        highlight_colors=("#FF0000", "#FFDD00"),
        outline_color="#000000",
        outline_width=5,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="bounce",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=50,
    ),
    LegacyCaptionPreset(
        name="meditation_calm",
        display_name="Meditation Calm",
        description="Thin, gentle fade, soft pastel colours -- meditation / wellness.",
        font_name="Lato-Light",
        font_size=40,
        primary_color="#E8D5B7",
        highlight_colors=("#B8A9C9",),
        outline_color="#2D2D2D",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=60,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=60,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="finance_serious",
        display_name="Finance Serious",
        description="Sans-serif, white on dark, no animation -- finance / business.",
        font_name="Roboto-Medium",
        font_size=44,
        primary_color="#FFFFFF",
        highlight_colors=("#4ADE80",),
        outline_color="#0F172A",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=50,
        animation="none",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=0,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="gaming_hype",
        display_name="Gaming Hype",
        description="Bold italic, neon colours, shake animation -- gaming content.",
        font_name="Montserrat-BoldItalic",
        font_size=58,
        primary_color="#FFFFFF",
        highlight_colors=("#00FF88", "#FF00FF", "#00DDFF"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#00FF88",
        shadow_depth=2,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="shake",
        highlight_style="word_glow",
        transition="cut",
        word_gap_ms=40,
    ),
    LegacyCaptionPreset(
        name="education_clear",
        display_name="Education Clear",
        description="Clear sans-serif with yellow highlight on key terms.",
        font_name="Open Sans SemiBold",
        font_size=46,
        primary_color="#FFFFFF",
        highlight_colors=("#FBBF24", "#F59E0B"),
        outline_color="#1E293B",
        outline_width=2,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=3,
        position="bottom",
        margin_bottom=55,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=30,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="motivation_fire",
        display_name="Motivation Fire",
        description="Bold, red/orange highlights, pop animation -- motivational content.",
        font_name="Montserrat-ExtraBold",
        font_size=58,
        primary_color="#FFFFFF",
        highlight_colors=("#FF4500", "#FF6347", "#FFD700"),
        outline_color="#000000",
        outline_width=4,
        shadow_color="#331100",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="pop",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=60,
    ),
    LegacyCaptionPreset(
        name="asmr_whisper",
        display_name="ASMR Whisper",
        description="Thin, gentle, soft pastel colours -- ASMR content.",
        font_name="Lato-LightItalic",
        font_size=38,
        primary_color="#D4C5A9",
        highlight_colors=("#E6B8AF", "#C4A7D7"),
        outline_color="#2C2C2C",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=55,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=60,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="news_anchor",
        display_name="News Anchor",
        description="Lower-third style, professional news presentation.",
        font_name="Roboto-Bold",
        font_size=42,
        primary_color="#FFFFFF",
        highlight_colors=("#DC2626",),
        outline_color="#000000",
        outline_width=0,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=5,
        position="bottom",
        margin_bottom=35,
        animation="none",
        highlight_style="word_bg",
        transition="cut",
        word_gap_ms=0,
    ),
    LegacyCaptionPreset(
        name="storytelling",
        display_name="Storytelling",
        description="Serif font, elegant fade transitions -- narrative content.",
        font_name="Merriweather",
        font_size=44,
        primary_color="#F5F0E1",
        highlight_colors=("#C9A96E",),
        outline_color="#1A1611",
        outline_width=1,
        shadow_color=None,
        shadow_depth=0,
        words_per_line=4,
        position="bottom",
        margin_bottom=55,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=40,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="comic_book",
        display_name="Comic Book",
        description="Bold comic-style text with colourful outlines.",
        font_name="Bangers",
        font_size=60,
        primary_color="#FFFF00",
        highlight_colors=("#FF0000", "#00AAFF"),
        outline_color="#000000",
        outline_width=5,
        shadow_color="#000000",
        shadow_depth=3,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="bounce",
        highlight_style="word_color",
        transition="cut",
        word_gap_ms=50,
    ),
    LegacyCaptionPreset(
        name="luxury_gold",
        display_name="Luxury Gold",
        description="Gold text on dark -- premium / luxury brand feel.",
        font_name="Playfair Display",
        font_size=48,
        primary_color="#D4AF37",
        highlight_colors=("#FFD700", "#FFF8DC"),
        outline_color="#1A1400",
        outline_width=1,
        shadow_color="#000000",
        shadow_depth=2,
        words_per_line=3,
        position="center",
        margin_bottom=50,
        animation="fade",
        highlight_style="word_color",
        transition="crossfade",
        word_gap_ms=50,
        uppercase=False,
    ),
    LegacyCaptionPreset(
        name="synthwave",
        display_name="Synthwave",
        description="Retro synthwave / outrun aesthetic -- hot pink and cyan.",
        font_name="Montserrat-Bold",
        font_size=54,
        primary_color="#FF6EC7",
        highlight_colors=("#00FFFF", "#FF1493"),
        outline_color="#0D0221",
        outline_width=2,
        shadow_color="#FF6EC7",
        shadow_depth=0,
        words_per_line=2,
        position="center",
        margin_bottom=50,
        animation="glow",
        highlight_style="word_glow",
        transition="crossfade",
        word_gap_ms=70,
    ),
)

LEGACY_CAPTION_PRESETS: dict[str, LegacyCaptionPreset] = {p.name: p for p in _RAW_LEGACY_PRESETS}

# Canonical alias translations documented in GAPS.md "Profiles and assets" + Aividio TEMPLATE_ALIASES.
LEGACY_CAPTION_ALIASES: dict[str, str] = {
    "finance": "finance_serious",
    "tech": "neon_glow",
    "tech_modern": "neon_glow",
    "meditation": "meditation_calm",
    "bold_centered": "outline_bold",
    "tiktok": "tiktok_viral",
    "subtitle_bottom": "minimal_white",
    "subtitle_bottom_left": "podcast_clean",
    "subtitle_top": "headline",
    "shorts": "shorts_energy",
    "mr_beast": "mrbeast",
    "gary_vee": "garyvee",
}

# 20 niche-to-caption-template mappings preserved from Aividio's NICHE_TEMPLATE_MAP.
NICHE_CAPTION_MAP: dict[str, str] = {
    "finance": "finance_serious",
    "tech": "neon_glow",
    "meditation": "meditation_calm",
    "spirituality": "meditation_calm",
    "education": "education_clear",
    "motivation": "motivation_fire",
    "gaming": "gaming_hype",
    "storytelling": "storytelling",
    "news": "news_anchor",
    "comedy": "tiktok_viral",
    "health": "education_clear",
    "science": "neon_glow",
    "crypto": "finance_serious",
    "fitness": "motivation_fire",
    "travel": "storytelling",
    "food": "tiktok_viral",
    "history": "storytelling",
    "psychology": "education_clear",
    "business": "finance_serious",
    "self-improvement": "motivation_fire",
}


def get_legacy_preset(name: str) -> LegacyCaptionPreset:
    """Look up a legacy preset by exact name, hyphen/space variant, or alias. Raises KeyError if unknown."""
    key = _normalize_key(name)
    key = LEGACY_CAPTION_ALIASES.get(key, key)
    if key in LEGACY_CAPTION_PRESETS:
        return LEGACY_CAPTION_PRESETS[key]
    raise KeyError(
        f"unknown legacy caption preset {name!r}; valid presets: {', '.join(sorted(LEGACY_CAPTION_PRESETS))}"
    )


def resolve_niche_caption_style(niche: str | None, *, fallback: str = "bold_centered") -> CaptionStyleSpec:
    """Resolve a channel niche string to a ``CaptionStyleSpec`` using ``NICHE_CAPTION_MAP``."""
    if niche:
        raw = niche.strip().lower()
        mapped = NICHE_CAPTION_MAP.get(raw) or NICHE_CAPTION_MAP.get(raw.replace("_", "-"))
        if mapped:
            return resolve_caption_style(mapped)
        # Substring match for descriptive niches like "educational" or "podcast highlights"
        for key, target in NICHE_CAPTION_MAP.items():
            if key in raw:
                return resolve_caption_style(target)
        if "podcast" in raw:
            return resolve_caption_style("podcast_clean")
    return resolve_caption_style(fallback)


def resolve_caption_style(
    name: str,
    *,
    niche: str | None = None,
    prefer_studio: bool = True,
    overrides: Mapping[str, Any] | None = None,
) -> CaptionStyleSpec:
    """Resolve any Studio style id, legacy preset name, alias, or ``'auto'`` (via niche) to ``CaptionStyleSpec``.

    When ``prefer_studio=True`` (the default), exact Studio native ids (``pop``, ``highlight``,
    ``hormozi``, ``documentary``, ``typewriter``, etc.) return the canonical Studio spec unchanged.
    """
    raw = name.strip()
    if not raw:
        raise KeyError(f"unknown caption style {name!r}; valid ids: {', '.join(STYLES)}")

    lowered = raw.lower()
    if lowered == "auto":
        spec = resolve_niche_caption_style(niche)
    elif prefer_studio and lowered in STYLES:
        spec = STYLES[lowered]
    else:
        key = _normalize_key(raw)
        aliased = LEGACY_CAPTION_ALIASES.get(key, key)
        if key == "coin_financials":
            spec = _coin_financials_caption_style_spec()
        elif aliased in STYLES and prefer_studio:
            spec = STYLES[aliased]
        elif aliased in LEGACY_CAPTION_PRESETS:
            spec = LEGACY_CAPTION_PRESETS[aliased].to_style_spec()
        elif lowered in NICHE_CAPTION_MAP:
            spec = resolve_caption_style(NICHE_CAPTION_MAP[lowered], prefer_studio=prefer_studio)
        elif key.replace("_", "-") in NICHE_CAPTION_MAP:
            spec = resolve_caption_style(NICHE_CAPTION_MAP[key.replace("_", "-")], prefer_studio=prefer_studio)
        elif key.replace("_", "-") in STYLES:
            spec = STYLES[key.replace("_", "-")]
        else:
            raise KeyError(f"unknown caption style {name!r}; valid ids: {', '.join(STYLES)}")

    if overrides:
        return create_custom_caption_style(spec.id, base_spec=spec, **dict(overrides))
    return spec


def is_known_caption_style(name: str) -> bool:
    """Return True if *name* resolves to a Studio style, legacy preset, alias, or niche."""
    if not isinstance(name, str) or not name.strip():
        return False
    try:
        resolve_caption_style(name)
        return True
    except KeyError:
        return False


def create_custom_caption_style(
    name: str,
    base: str = "hormozi",
    *,
    base_spec: CaptionStyleSpec | None = None,
    **overrides: Any,
) -> CaptionStyleSpec:
    """Build a custom ``CaptionStyleSpec`` by overriding fields on any Studio or legacy preset.

    Accepts both Studio field names (``text_color``, ``stroke_color``, ``stroke_width``,
    ``box_color``, ``y_ratio``, ``font_size``, ``accent_color``, ``uppercase``,
    ``words_per_page``, ``animation``, ``emoji``) and legacy field aliases
    (``primary_color``, ``outline_color``, ``outline_width``, ``highlight_colors``,
    ``words_per_line``, ``position``, ``margin_bottom``, ``display_name``).
    """
    spec = base_spec if base_spec is not None else resolve_caption_style(base)
    style_updates: dict[str, Any] = {}
    spec_updates: dict[str, Any] = {
        "id": _slug_id(name),
        "name": str(overrides.pop("display_name", overrides.pop("name", name.replace("_", " ").title()))),
    }

    if "description" in overrides and overrides["description"] is not None:
        spec_updates["description"] = str(overrides.pop("description"))

    # Legacy -> Studio caption_style translations
    if "primary_color" in overrides:
        overrides.setdefault("text_color", overrides.pop("primary_color"))
    if "outline_color" in overrides:
        overrides.setdefault("stroke_color", overrides.pop("outline_color"))
    if "outline_width" in overrides:
        overrides.setdefault("stroke_width", _scale_stroke_width(int(overrides.pop("outline_width"))))
    explicit_palette = "highlight_colors" in overrides
    if "highlight_colors" in overrides:
        hc = overrides.pop("highlight_colors")
        if isinstance(hc, str):
            norm_hc = hc.upper()
            if not _HEX_COLOR_RE.match(norm_hc):
                raise ValueError(f"invalid hex color for highlight_colors: {hc!r}")
            spec_updates["highlight_colors"] = (norm_hc[:7],)
            overrides.setdefault("accent_color", norm_hc[:7])
        elif isinstance(hc, (list, tuple)) and hc:
            cleaned_colors: list[str] = []
            for item in hc:
                col = str(item).upper()
                if not _HEX_COLOR_RE.match(col):
                    raise ValueError(f"invalid hex color for highlight_colors: {item!r}")
                cleaned_colors.append(col[:7])
            spec_updates["highlight_colors"] = tuple(cleaned_colors)
            overrides.setdefault("accent_color", cleaned_colors[0])
    if "words_per_line" in overrides:
        overrides.setdefault("words_per_page", int(overrides.pop("words_per_line")))
    if "position" in overrides:
        pos = str(overrides.pop("position"))
        mb = int(overrides.pop("margin_bottom", 50))
        overrides.setdefault("y_ratio", _map_y_ratio(pos, mb))
    elif "margin_bottom" in overrides:
        mb = int(overrides.pop("margin_bottom"))
        overrides.setdefault("y_ratio", _map_y_ratio("bottom", mb))

    for field in ("font_size", "text_color", "stroke_color", "stroke_width", "box_color", "max_width_ratio", "y_ratio"):
        if field in overrides:
            val = overrides.pop(field)
            if field in ("text_color", "stroke_color", "box_color") and val is not None:
                val = str(val).upper()
                if not _HEX_COLOR_RE.match(val):
                    raise ValueError(f"invalid hex color for {field}: {val!r}")
            style_updates[field] = val

    if "accent_color" in overrides and overrides["accent_color"] is not None:
        accent = str(overrides.pop("accent_color")).upper()
        if not _HEX_COLOR_RE.match(accent):
            raise ValueError(f"invalid hex color for accent_color: {accent!r}")
        spec_updates["accent_color"] = accent[:7]
        if not explicit_palette:
            spec_updates["highlight_colors"] = (accent[:7],)

    if "animation" in overrides and overrides["animation"] is not None:
        raw_anim = str(overrides.pop("animation"))
        valid_anims = ("pop", "highlight", "sweep", "emoji", "boxed", "fade", "underline", "static", "bounce")
        spec_updates["animation"] = raw_anim if raw_anim in valid_anims else _map_animation(raw_anim, "word_color")

    for field in ("uppercase", "words_per_page", "emoji", "font_name", "word_gap_ms", "keyword_highlight_mode"):
        if field in overrides and overrides[field] is not None:
            spec_updates[field] = overrides.pop(field)

    if overrides:
        raise ValueError(f"unknown caption style override field(s): {', '.join(sorted(overrides))}")

    new_caption_style = (
        CaptionStyle.model_validate({**spec.caption_style.model_dump(), **style_updates})
        if style_updates
        else spec.caption_style
    )
    return CaptionStyleSpec.model_validate(
        {**spec.model_dump(), **spec_updates, "caption_style": new_caption_style.model_dump()}
    )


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


def _coin_financials_caption_style_spec() -> CaptionStyleSpec:
    """Return the ``coin-financials`` caption style with priority gold keyword highlighting."""
    base = STYLES["highlight"]
    hi = "#FFD700"
    return base.model_copy(
        update={
            "id": "coin-financials",
            "name": "Coin Financials",
            "description": "Bold white bottom-center captions with one gold-highlighted keyword.",
            "caption_style": CaptionStyle(
                font_size=max(36, min(140, round(42 * 1.45))),
                text_color="#FFFFFF",
                stroke_color="#000000",
                stroke_width=8,
                box_color=None,
                y_ratio=0.72,
            ),
            "accent_color": hi,
            "highlight_colors": (hi,),
            "font_name": "Montserrat-Bold",
            "words_per_page": 3,
            "uppercase": False,
            "keyword_highlight_mode": "priority_keyword",
        }
    )


def list_legacy_caption_presets() -> list[dict[str, Any]]:
    """Return summary dicts for all 41 translated legacy caption presets."""
    return [preset.to_summary_dict() for preset in LEGACY_CAPTION_PRESETS.values()]


__all__ = [
    "COIN_FINANCIALS_PRIORITY_KEYWORDS",
    "DEFAULT_STYLE",
    "LEGACY_CAPTION_ALIASES",
    "LEGACY_CAPTION_PRESETS",
    "MONTSERRAT_BOLD_PATH",
    "MONTSERRAT_LICENSE_PATH",
    "MONTSERRAT_SEMIBOLD_PATH",
    "NICHE_CAPTION_MAP",
    "LegacyCaptionPreset",
    "bundled_font_license",
    "create_custom_caption_style",
    "get_legacy_preset",
    "is_known_caption_style",
    "list_legacy_caption_presets",
    "resolve_bundled_font_path",
    "resolve_caption_style",
    "resolve_niche_caption_style",
    "select_highlight_keyword_index",
]
