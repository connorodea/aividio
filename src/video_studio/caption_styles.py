"""Animated caption styles for uploaded videos, and the rasterizer that draws them.

Captions are drawn with Pillow (bundled DejaVu font), so the ffmpeg build needs no libass or freetype. The
rasterizer turns word-timed caption pages into a short list of full-frame transparent PNGs, each with a duration;
ffmpeg reads that list with the concat demuxer as ONE overlay stream. Identical frames are written once and
referenced many times, so a page that holds still costs one image, not one per video frame.

Emoji accents are small icons drawn here from vector shapes (no emoji font or image pack is shipped), picked from
a local keyword map. Nothing calls an external service.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field, model_validator

from video_studio.edit_ops import EMPHASIS_WORDS, Word
from video_studio.text_shaping import is_rtl_text, select_font_path, shape_text, wrap_text_lines
from video_studio.timeline import CaptionStyle

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "DejaVuSans-Bold.ttf"
FONT_NAME = "DejaVu Sans Bold"
FRAME_MS = 1000 / 30
Animation = Literal["pop", "highlight", "sweep", "emoji", "boxed", "fade", "underline", "static", "bounce"]
# Captions never leave this band of a 9:16 frame: the top 10% sits under the platform's header and the bottom 20%
# under its caption, buttons and progress bar (TikTok, Reels and Shorts all cover about this much).
SAFE_TOP = 0.10
SAFE_BOTTOM = 0.80


class CaptionStyleSpec(BaseModel, frozen=True):
    """A named caption look. `caption_style` uses the same fields as video templates; `box_color` there draws a
    rounded box behind the caption, and `y_ratio` is the line's centre (kept inside SAFE_TOP..SAFE_BOTTOM)."""

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str
    description: str
    animation: Animation
    caption_style: CaptionStyle
    accent_color: str
    uppercase: bool = True
    words_per_page: int = Field(ge=1, le=6)
    # Draw a small icon above the caption for words like money, fast or idea (see EMOJI_KEYWORDS).
    emoji: bool = False
    # Optional preset font family name (resolved via bundled fonts when no tenant font is uploaded).
    font_name: str | None = None
    # Optional multi-color highlight palette cycled across word indices; falls back to accent_color.
    highlight_colors: tuple[str, ...] = ()
    # Optional per-word stagger delay in milliseconds (e.g. legacy TikTok / Shorts word_gap_ms).
    word_gap_ms: int = Field(default=0, ge=0, le=2000)
    # "priority_keyword" highlights one priority keyword per page (Coin Financials treatment) across all frames.
    keyword_highlight_mode: Literal["default", "priority_keyword"] = "default"
    # Optional cap on total keyword icons drawn by the caption pass (None = unlimited, 0 = none).
    max_emojis: int | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def _default_emoji_for_emoji_animation(self) -> CaptionStyleSpec:
        if self.animation == "emoji" and "emoji" not in self.model_fields_set:
            object.__setattr__(self, "emoji", True)
        return self

    @property
    def shows_emoji(self) -> bool:
        if self.max_emojis is not None and self.max_emojis <= 0:
            return False
        return self.emoji

    @property
    def position(self) -> Literal["upper", "middle", "lower"]:
        y = self.caption_style.y_ratio
        return "upper" if y < 0.4 else "middle" if y < 0.6 else "lower"


STYLES: dict[str, CaptionStyleSpec] = {
    s.id: s
    for s in (
        CaptionStyleSpec(
            id="pop",
            name="Pop",
            description="Word by word. Each word pops in with a quick bounce; key words turn yellow.",
            animation="pop",
            caption_style=CaptionStyle(font_size=94, stroke_width=10, box_color=None, y_ratio=0.68),
            accent_color="#FFE14D",
            words_per_page=3,
        ),
        CaptionStyleSpec(
            id="highlight",
            name="Highlight",
            description="The whole phrase stays up and the spoken word lights up green as you say it.",
            animation="highlight",
            caption_style=CaptionStyle(font_size=82, stroke_width=8, box_color=None, y_ratio=0.7),
            accent_color="#3DF06B",
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="sweep",
            name="Karaoke sweep",
            description="A gold fill sweeps across each word in time with your voice, karaoke style.",
            animation="sweep",
            caption_style=CaptionStyle(font_size=78, stroke_width=7, box_color=None, y_ratio=0.72),
            accent_color="#FFC233",
            uppercase=False,
            words_per_page=5,
        ),
        CaptionStyleSpec(
            id="emoji",
            name="Emoji pop",
            description="Pop captions plus a bouncing icon on words like money, fast, idea or love.",
            animation="emoji",
            caption_style=CaptionStyle(font_size=90, stroke_width=10, box_color=None, y_ratio=0.7),
            accent_color="#FF6B5A",
            words_per_page=3,
            emoji=True,
        ),
        CaptionStyleSpec(
            id="boxed",
            name="Boxed",
            description="Bold white words; the spoken word sits in a bright purple box that jumps along.",
            animation="boxed",
            caption_style=CaptionStyle(font_size=86, stroke_width=0, box_color=None, y_ratio=0.7),
            accent_color="#7C4DFF",
            words_per_page=3,
        ),
        CaptionStyleSpec(
            id="classic",
            name="Classic",
            description="Plain sentence-case subtitles on a dark rounded box, low in the frame. No animation.",
            animation="static",
            caption_style=CaptionStyle(font_size=62, stroke_width=0, box_color="#000000B4", y_ratio=0.74),
            accent_color="#FFFFFF",
            uppercase=False,
            words_per_page=6,
        ),
        CaptionStyleSpec(
            id="neon",
            name="Neon",
            description="Centre screen. Pale words with a deep violet outline; the spoken word glows cyan.",
            animation="highlight",
            caption_style=CaptionStyle(
                font_size=92, text_color="#F2FBFF", stroke_color="#3A0CA3", stroke_width=10, box_color=None, y_ratio=0.5
            ),
            accent_color="#00F5FF",
            words_per_page=3,
        ),
        CaptionStyleSpec(
            id="typewriter",
            name="Typewriter",
            description="Upper third, on a dark box. Words fade in one by one as they are spoken.",
            animation="fade",
            caption_style=CaptionStyle(font_size=64, stroke_width=0, box_color="#101018C8", y_ratio=0.26),
            accent_color="#9BE7FF",
            uppercase=False,
            words_per_page=5,
        ),
        CaptionStyleSpec(
            id="underline",
            name="Underline",
            description="The whole phrase stays up; a pink bar slides under the spoken word.",
            animation="underline",
            caption_style=CaptionStyle(font_size=84, stroke_width=8, box_color=None, y_ratio=0.68),
            accent_color="#FF3D7F",
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="minimal",
            name="Minimal",
            description="Small sentence-case text with a thin outline, low in the frame. Key words turn soft yellow.",
            animation="static",
            caption_style=CaptionStyle(font_size=58, stroke_width=4, box_color=None, y_ratio=0.75),
            accent_color="#FFE9A8",
            uppercase=False,
            words_per_page=6,
        ),
        CaptionStyleSpec(
            id="headline",
            name="Headline",
            description="Black words on a yellow box in the upper third; the spoken word turns red.",
            animation="highlight",
            caption_style=CaptionStyle(
                font_size=78, text_color="#111111", stroke_width=0, box_color="#FFD400", y_ratio=0.24
            ),
            accent_color="#D7003A",
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="bounce",
            name="Bounce",
            description="Two big words at a time, centre screen, each bouncing in; lime key words and icons.",
            animation="bounce",
            caption_style=CaptionStyle(font_size=110, stroke_width=12, box_color=None, y_ratio=0.5),
            accent_color="#B8FF3D",
            words_per_page=2,
            emoji=True,
        ),
        CaptionStyleSpec(
            id="fire",
            name="Fire",
            description="The phrase stays up and the spoken word burns orange, with an icon on key words.",
            animation="highlight",
            caption_style=CaptionStyle(font_size=86, stroke_width=9, box_color=None, y_ratio=0.68),
            accent_color="#FF7A1A",
            words_per_page=3,
            emoji=True,
        ),
        CaptionStyleSpec(
            id="soft-fade",
            name="Soft fade",
            description="Sentence-case words fade in gently, low in the frame, with a soft shadow and no box.",
            animation="fade",
            caption_style=CaptionStyle(font_size=70, stroke_width=3, box_color=None, y_ratio=0.72),
            accent_color="#FFFFFF",
            uppercase=False,
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="hormozi",
            name="Hormozi",
            description="Heavy white capitals with a thick black outline; the spoken word snaps to bright yellow.",
            animation="highlight",
            caption_style=CaptionStyle(font_size=100, stroke_width=14, box_color=None, y_ratio=0.62),
            accent_color="#FFE600",
            words_per_page=3,
        ),
        CaptionStyleSpec(
            id="beast",
            name="Beast",
            description="Huge two-word bounces, centre screen, in electric green with an icon on key words.",
            animation="bounce",
            caption_style=CaptionStyle(font_size=120, stroke_width=16, box_color=None, y_ratio=0.5),
            accent_color="#3DFF6A",
            words_per_page=2,
            emoji=True,
        ),
        CaptionStyleSpec(
            id="documentary",
            name="Documentary",
            description="Small sentence-case subtitles with a soft outline, low in the frame. Calm and still.",
            animation="static",
            caption_style=CaptionStyle(font_size=54, stroke_width=3, box_color=None, y_ratio=0.77),
            accent_color="#E8E8E8",
            uppercase=False,
            words_per_page=6,
        ),
        CaptionStyleSpec(
            id="podcast",
            name="Podcast",
            description="Sentence-case words with a blue fill that sweeps across each word as it is spoken.",
            animation="sweep",
            caption_style=CaptionStyle(font_size=72, stroke_width=6, box_color=None, y_ratio=0.7),
            accent_color="#4DA3FF",
            uppercase=False,
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="retro",
            name="Retro",
            description="Amber words fade in one by one on a dark box in the lower third, like an old terminal.",
            animation="fade",
            caption_style=CaptionStyle(
                font_size=66, text_color="#FFB000", stroke_width=0, box_color="#1A1208D2", y_ratio=0.74
            ),
            accent_color="#FFD36B",
            uppercase=False,
            words_per_page=5,
        ),
        CaptionStyleSpec(
            id="comic",
            name="Comic",
            description="Yellow capitals with a red outline pop in two at a time, like a comic-book shout.",
            animation="pop",
            caption_style=CaptionStyle(
                font_size=104,
                text_color="#FFE14D",
                stroke_color="#C1121F",
                stroke_width=12,
                box_color=None,
                y_ratio=0.56,
            ),
            accent_color="#FFFFFF",
            words_per_page=2,
        ),
        CaptionStyleSpec(
            id="mint",
            name="Mint",
            description="Clean white words; a mint bar slides under the spoken word. Sentence case, mid-low.",
            animation="underline",
            caption_style=CaptionStyle(font_size=76, stroke_width=5, box_color=None, y_ratio=0.66),
            accent_color="#2EE6B8",
            uppercase=False,
            words_per_page=4,
        ),
        CaptionStyleSpec(
            id="breaking",
            name="Breaking",
            description="White capitals on a red box in the upper third; the spoken word turns yellow.",
            animation="highlight",
            caption_style=CaptionStyle(font_size=72, stroke_width=0, box_color="#C8102EE6", y_ratio=0.2),
            accent_color="#FFE14D",
            words_per_page=4,
        ),
    )
}
DEFAULT_STYLE = "pop"


def is_known_style(style_id: str) -> bool:
    """Return True if *style_id* is a native Studio style, legacy caption preset, alias, or niche."""
    if not isinstance(style_id, str) or not style_id.strip():
        return False
    if style_id in STYLES:
        return True
    from video_studio.caption_presets import is_known_caption_style

    return is_known_caption_style(style_id)


def get_style(style_id: str, *, niche: str | None = None) -> CaptionStyleSpec:
    if style_id in STYLES:
        return STYLES[style_id]
    from video_studio.caption_presets import resolve_caption_style

    return resolve_caption_style(style_id, niche=niche)


def _catalog_row(s: CaptionStyleSpec) -> dict:
    return {
        "id": s.id,
        "name": s.name,
        "description": s.description,
        "caption_style": s.caption_style.model_dump(),
        "animation": s.animation,
        "accent_color": s.accent_color,
        "font": s.font_name or FONT_NAME,
        "uppercase": s.uppercase,
        "words_per_page": s.words_per_page,
        "position": s.position,
        "box": s.caption_style.box_color is not None or s.animation == "boxed",
        "emoji": s.shows_emoji,
        "active_word": s.animation in ACTIVE_WORD_ANIMATIONS,
    }


def catalog() -> list[dict]:
    """Caption styles in the same shape as GET /v1/templates, plus how each one looks and moves.

    Includes all native Studio styles first followed by non-colliding legacy presets resolved through
    the same spec pipeline.
    """
    from video_studio.caption_presets import LEGACY_CAPTION_PRESETS

    rows = [_catalog_row(s) for s in STYLES.values()]
    seen_ids = set(STYLES)
    seen_names = {s.name for s in STYLES.values()}
    for preset in LEGACY_CAPTION_PRESETS.values():
        spec = preset.to_style_spec()
        if spec.id in seen_ids or spec.name in seen_names:
            continue
        seen_ids.add(spec.id)
        seen_names.add(spec.name)
        rows.append(_catalog_row(spec))
    return rows


# ---------- emoji accents ----------

EMOJI_KEYWORDS: dict[str, str] = {}
for _icon, _words in {
    "flame": "fire hot viral burn burning lit",
    "money": "money dollar dollars cash pay paid price cost rich profit revenue sales",
    "heart": "love heart loved favorite favourite care passion beautiful food eat coffee pizza",
    "bolt": "fast quick quickly power energy electric speed instantly",
    "star": "best star amazing great awesome incredible perfect top",
    "check": "yes done right correct success win works solved",
    "clock": "time minute minutes hour hours today now clock day days",
    "up": "grow growth increase more higher rise boost double",
    "question": "why what how question wonder",
    "warning": "stop never mistake mistakes warning danger careful wrong avoid",
    "bulb": "idea ideas think learn smart tip tips trick secret",
    "globe": "world earth planet global space universe",
}.items():
    for _w in _words.split():
        EMOJI_KEYWORDS[_w] = _icon


def _core(text: str) -> str:
    return re.sub(r"[^\w']", "", text.lower())


def icon_for(text: str) -> str | None:
    return EMOJI_KEYWORDS.get(_core(text))


def is_keyword(text: str) -> bool:
    core = _core(text)
    return core in EMPHASIS_WORDS or core in EMOJI_KEYWORDS or bool(re.search(r"\d", text))


def _teardrop(cx: float, cy: float, r: float, height: float, n: int = 64) -> list[tuple[float, float]]:
    """A flame/drop outline: round bottom of radius r centred at (cx, cy), tapering to a point `height` above."""
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        if math.cos(t) >= 0:
            pts.append((cx + r * math.sin(t), cy + r * math.cos(t)))
        else:
            pts.append((cx + r * math.sin(t) * (1 + math.cos(t)) ** 0.6, cy + height * math.cos(t)))
    return pts


def _star(cx: float, cy: float, outer: float, inner: float) -> list[tuple[float, float]]:
    return [
        (
            cx + (outer if i % 2 == 0 else inner) * math.sin(math.pi * i / 5),
            cy - (outer if i % 2 == 0 else inner) * math.cos(math.pi * i / 5),
        )
        for i in range(10)
    ]


@lru_cache(maxsize=64)
def draw_icon(kind: str, size: int) -> Image.Image:
    """A flat, original icon drawn from shapes at 3x and downsampled for smooth edges."""
    s = size * 3
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = s / 2
    outline = (20, 20, 28, 255)
    ow = max(3, s // 28)

    def glyph(text: str, fill: tuple, scale: float = 0.62) -> None:
        font = ImageFont.truetype(str(FONT_PATH), int(s * scale))
        d.text((c, c + s * 0.02), text, font=font, fill=fill, anchor="mm")

    if kind == "flame":
        d.polygon(_teardrop(c, s * 0.64, s * 0.3, s * 0.58), fill=(255, 94, 32, 255), outline=outline, width=ow)
        d.polygon(_teardrop(c, s * 0.74, s * 0.15, s * 0.32), fill=(255, 214, 64, 255))
    elif kind == "money":
        d.ellipse([s * 0.08, s * 0.08, s * 0.92, s * 0.92], fill=(46, 196, 96, 255), outline=outline, width=ow)
        glyph("$", (255, 255, 255, 255))
    elif kind == "heart":
        r = s * 0.2
        d.ellipse([c - 2 * r, s * 0.18, c, s * 0.18 + 2 * r], fill=(240, 52, 82, 255))
        d.ellipse([c, s * 0.18, c + 2 * r, s * 0.18 + 2 * r], fill=(240, 52, 82, 255))
        d.polygon(
            [(c - 2 * r + s * 0.01, s * 0.18 + r * 1.25), (c + 2 * r - s * 0.01, s * 0.18 + r * 1.25), (c, s * 0.88)],
            fill=(240, 52, 82, 255),
        )
    elif kind == "bolt":
        pts = [(0.58, 0.05), (0.2, 0.55), (0.46, 0.55), (0.36, 0.95), (0.8, 0.4), (0.53, 0.4), (0.66, 0.05)]
        d.polygon([(x * s, y * s) for x, y in pts], fill=(255, 214, 10, 255), outline=outline, width=ow)
    elif kind == "star":
        d.polygon(_star(c, c * 1.06, s * 0.46, s * 0.19), fill=(255, 205, 40, 255), outline=outline, width=ow)
    elif kind == "check":
        d.ellipse([s * 0.08, s * 0.08, s * 0.92, s * 0.92], fill=(36, 186, 110, 255), outline=outline, width=ow)
        d.line([(s * 0.3, s * 0.52), (s * 0.45, s * 0.67), (s * 0.72, s * 0.36)], fill="white", width=s // 11)
    elif kind == "clock":
        d.ellipse([s * 0.08, s * 0.08, s * 0.92, s * 0.92], fill=(250, 250, 250, 255), outline=outline, width=ow * 2)
        d.line([(c, c), (c, s * 0.24)], fill=outline, width=s // 16)
        d.line([(c, c), (s * 0.7, s * 0.62)], fill=(230, 60, 60, 255), width=s // 18)
    elif kind == "up":
        d.rounded_rectangle([s * 0.08, s * 0.08, s * 0.92, s * 0.92], radius=s * 0.18, fill=(30, 170, 255, 255))
        d.polygon(
            [(c, s * 0.2), (s * 0.78, s * 0.52), (s * 0.6, s * 0.52), (s * 0.6, s * 0.8), (s * 0.4, s * 0.8),
             (s * 0.4, s * 0.52), (s * 0.22, s * 0.52)],
            fill="white",
        )  # fmt: skip
    elif kind == "question":
        d.ellipse([s * 0.08, s * 0.08, s * 0.92, s * 0.92], fill=(64, 120, 255, 255), outline=outline, width=ow)
        glyph("?", (255, 255, 255, 255))
    elif kind == "warning":
        d.polygon([(c, s * 0.08), (s * 0.95, s * 0.88), (s * 0.05, s * 0.88)], fill=(255, 196, 0, 255), outline=outline,
                  width=ow)  # fmt: skip
        font = ImageFont.truetype(str(FONT_PATH), int(s * 0.5))
        d.text((c, s * 0.62), "!", font=font, fill=outline, anchor="mm")
    elif kind == "bulb":
        d.ellipse([s * 0.2, s * 0.06, s * 0.8, s * 0.66], fill=(255, 226, 70, 255), outline=outline, width=ow)
        d.rounded_rectangle([s * 0.36, s * 0.64, s * 0.64, s * 0.9], radius=s * 0.05, fill=(150, 150, 160, 255))
    elif kind == "globe":
        d.ellipse([s * 0.08, s * 0.08, s * 0.92, s * 0.92], fill=(40, 140, 230, 255), outline=outline, width=ow)
        d.ellipse([s * 0.32, s * 0.08, s * 0.68, s * 0.92], outline="white", width=ow)
        d.line([(s * 0.1, c), (s * 0.9, c)], fill="white", width=ow)
    else:
        raise ValueError(f"unknown icon {kind!r}")
    return img.resize((size, size), Image.Resampling.LANCZOS)


# ---------- pages and layout ----------


@dataclass(frozen=True)
class Page:
    """Words shown together on screen, output-timed, from start_ms to end_ms."""

    words: tuple[Word, ...]
    start_ms: int
    end_ms: int

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


def group_pages(
    words: Sequence[Word], max_words: int, max_chars: int = 26, gap_ms: int = 600, hold_ms: int = 500
) -> list[Page]:
    """Split words into caption pages: at most `max_words`, broken at sentence ends and pauses.

    A page shows from its first word until the next page starts, or `hold_ms` after its last word.
    """
    groups: list[list[Word]] = []
    for w in words:
        cur = groups[-1] if groups else None
        if (
            cur is None
            or len(cur) >= max_words
            or w.start_ms - cur[-1].end_ms > gap_ms
            or cur[-1].text.rstrip()[-1:] in ".?!"
            or len(" ".join(x.text for x in cur)) + 1 + len(w.text) > max_chars
        ):
            groups.append([w])
        else:
            cur.append(w)
    pages: list[Page] = []
    for i, g in enumerate(groups):
        end = g[-1].end_ms + hold_ms
        if i + 1 < len(groups):
            end = min(end, groups[i + 1][0].start_ms)
        pages.append(Page(tuple(g), g[0].start_ms, max(end, g[-1].end_ms)))
    return pages


def _display(text: str, spec: CaptionStyleSpec) -> str:
    text = text.strip()
    if spec.uppercase:
        # Trailing commas/periods look noisy in big shouty captions; keep ? and !.
        text = text.upper().rstrip(",.;:")
    return text or "…"


ACTIVE_WORD_ANIMATIONS = frozenset({"highlight", "sweep", "boxed", "underline"})
WORD_BY_WORD_ANIMATIONS = frozenset({"pop", "emoji", "bounce"})


@lru_cache(maxsize=64)
def _load(size: int, path: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def _font(size: int, font_path: Path | None = None, text: str = "") -> ImageFont.FreeTypeFont:
    """The caption font at `size`: a tenant's uploaded font when given and loadable, else the bundled script font."""
    resolved = select_font_path(text, preferred=font_path)
    if resolved != FONT_PATH:
        try:
            return _load(size, str(resolved))
        except OSError:
            pass
    return _load(size, str(FONT_PATH))


@dataclass(frozen=True)
class _Placed:
    text: str
    cx: float
    cy: float
    width: float


def _layout(
    texts: Sequence[str], spec: CaptionStyleSpec, width: int, height: int, font_path: Path | None = None
) -> tuple[list[_Placed], int]:
    """Centre words in at most two lines; shrink the font until they fit. Returns placements and font size.

    The block is centred on the style's y_ratio, then moved (never resized) to stay inside the safe zone."""
    style = spec.caption_style
    size = round(style.font_size * min(width, height) / 1080)
    max_w = width * style.max_width_ratio
    joined = " ".join(texts)
    rtl = is_rtl_text(joined)
    shaped = [shape_text(t) for t in texts]
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    while True:
        font = _font(size, font_path, joined)
        space = probe.textlength(" ", font=font)
        widths = [
            probe.textlength(s.text, font=font, **({"direction": s.direction} if s.direction else {})) for s in shaped
        ]
        lines: list[list[int]] = [[]]
        line_w = 0.0
        for i, w in enumerate(widths):
            add = w if not lines[-1] else line_w + space + w
            if lines[-1] and add > max_w:
                lines.append([i])
                line_w = w
            else:
                lines[-1].append(i)
                line_w = add
        if (len(lines) <= 2 and max(widths) <= max_w) or size <= 28:
            break
        size = int(size * 0.9)
    line_h = size * 1.2
    block_h = line_h * len(lines)
    top = height * style.y_ratio - block_h / 2
    top = min(max(top, height * SAFE_TOP + size * 0.3), height * SAFE_BOTTOM - block_h - size * 0.3)
    placed: list[_Placed] = [None] * len(texts)  # type: ignore[list-item]
    for li, idx in enumerate(lines):
        total = sum(widths[i] for i in idx) + space * (len(idx) - 1)
        x = (width - total) / 2
        cy = top + line_h * (li + 0.5)
        ordered = list(reversed(idx)) if rtl else idx
        for i in ordered:
            placed[i] = _Placed(texts[i], x + widths[i] / 2, cy, widths[i])
            x += widths[i] + space
    return placed, size


# ---------- drawing ----------


def _rgba(value: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    v = value.lstrip("#")
    r, g, b = (int(v[i : i + 2], 16) for i in (0, 2, 4))
    a = int(v[6:8], 16) if len(v) == 8 else 255
    return r, g, b, round(a * alpha)


POP_CURVE = (0.55, 0.95, 1.16, 1.06, 1.0)  # scale per frame after a word appears
BOUNCE_CURVE = (0.3, 0.8, 1.25, 1.1, 0.95, 1.0)
FADE_CURVE = (0.15, 0.35, 0.55, 0.75, 0.9, 1.0)  # opacity per frame after a word appears
SLIDE_CURVE = (0.35, 0.7, 0.92, 1.0)  # underline width per frame after a word starts


def _curve(curve: Sequence[float], since_ms: float) -> float:
    if since_ms < 0:
        return 0.0
    k = int(since_ms // FRAME_MS)
    return curve[k] if k < len(curve) else curve[-1]


def _draw_word(
    img: Image.Image,
    p: _Placed,
    size: int,
    fill: tuple[int, int, int, int],
    spec: CaptionStyleSpec,
    scale: float = 1.0,
    font_path: Path | None = None,
    alpha: float = 1.0,
) -> None:
    if scale <= 0.05 or alpha <= 0.02:
        return
    d = ImageDraw.Draw(img)
    font = _font(max(8, round(size * scale)), font_path, p.text)
    shaped = shape_text(p.text)
    dir_kw = {"direction": shaped.direction} if shaped.direction else {}
    stroke = round(spec.caption_style.stroke_width * size / spec.caption_style.font_size * scale)
    shadow = max(2, round(size * 0.05))
    if spec.caption_style.box_color is None:  # a box already separates the text from the picture
        d.text(
            (p.cx, p.cy + shadow),
            shaped.text,
            font=font,
            fill=(0, 0, 0, round(110 * alpha)),
            anchor="mm",
            stroke_width=stroke,
            stroke_fill=(0, 0, 0, round(110 * alpha)),
            **dir_kw,
        )
    d.text(
        (p.cx, p.cy),
        shaped.text,
        font=font,
        fill=fill[:3] + (round(fill[3] * alpha),),
        anchor="mm",
        stroke_width=stroke,
        stroke_fill=_rgba(spec.caption_style.stroke_color, alpha),
        **dir_kw,
    )


def _draw_box(img: Image.Image, placed: Sequence[_Placed], size: int, color: str) -> None:
    """One rounded box behind each line of the caption."""
    d = ImageDraw.Draw(img)
    pad_x, pad_y = size * 0.32, size * 0.2
    for cy in sorted({p.cy for p in placed}):
        row = [p for p in placed if p.cy == cy]
        left = min(p.cx - p.width / 2 for p in row) - pad_x
        right = max(p.cx + p.width / 2 for p in row) + pad_x
        d.rounded_rectangle(
            [left, cy - size * 0.6 - pad_y, right, cy + size * 0.6 + pad_y], radius=size * 0.28, fill=_rgba(color)
        )


def _effective_font_path(spec: CaptionStyleSpec, font_path: Path | None) -> Path | None:
    """Resolve the font path for *spec*: explicit caller/tenant font wins, else spec.font_name bundled TTF."""
    if font_path is not None:
        return font_path
    if spec.font_name:
        from video_studio.caption_presets import resolve_bundled_font_path

        resolved = resolve_bundled_font_path(spec.font_name)
        if resolved != FONT_PATH:
            return resolved
    return None


def _accent_for_word(spec: CaptionStyleSpec, word_index: int) -> tuple[int, int, int, int]:
    if spec.highlight_colors:
        color = spec.highlight_colors[word_index % len(spec.highlight_colors)]
        return _rgba(color)
    return _rgba(spec.accent_color)


def _word_starts(page: Page, spec: CaptionStyleSpec) -> list[int]:
    """Effective integer word start times for *page*, bounding ``word_gap_ms`` so every word appears before page end."""
    words = page.words
    gap = spec.word_gap_ms
    if gap <= 0 or len(words) <= 1:
        return [w.start_ms for w in words]
    eff_gap = float(gap)
    for i, w in enumerate(words):
        if i == 0:
            continue
        avail = max(0.0, page.end_ms - w.start_ms)
        min_vis = min(float(FRAME_MS), avail * 0.5)
        headroom = max(0.0, page.end_ms - min_vis - w.start_ms)
        eff_gap = min(eff_gap, headroom / i)
    return [min(w.start_ms + int(i * eff_gap), max(w.start_ms, page.end_ms - 1)) for i, w in enumerate(words)]


def draw_page(
    img: Image.Image,
    page: Page,
    spec: CaptionStyleSpec,
    t_ms: float,
    width: int,
    height: int,
    font_path: Path | None = None,
    allowed_emoji_indices: frozenset[int] | None = None,
) -> Image.Image:
    """Draw `page` as it looks at output time `t_ms` onto `img` (transparent, full frame)."""
    anim = spec.animation
    eff_font = _effective_font_path(spec, font_path)
    word_starts = _word_starts(page, spec)
    started = [i for i, ws in enumerate(word_starts) if ws <= t_ms]
    if anim in WORD_BY_WORD_ANIMATIONS:
        # Word-by-word styles show only the words spoken so far, centred as the line grows.
        page = Page(page.words[: len(started)], page.start_ms, page.end_ms)
        word_starts = word_starts[: len(started)]
        if not page.words:
            return img
    if anim == "fade" and not started:
        return img
    texts = [_display(w.text, spec) for w in page.words]
    placed, size = _layout(texts, spec, width, height, eff_font)
    base = _rgba(spec.caption_style.text_color)
    active = started[-1] if started else None
    priority_kw_idx: int | None = None
    if spec.keyword_highlight_mode == "priority_keyword" and page.words:
        from video_studio.caption_presets import select_highlight_keyword_index

        priority_kw_idx = select_highlight_keyword_index([w.text for w in page.words])
    if spec.caption_style.box_color:
        _draw_box(img, [placed[i] for i in started] if anim == "fade" else placed, size, spec.caption_style.box_color)
    if anim == "boxed" and active is not None:
        p = placed[active]
        pad_x, pad_y = size * 0.22, size * 0.16
        pop = _curve((0.85, 1.08, 1.0), t_ms - word_starts[active])
        half_w, half_h = (p.width / 2 + pad_x) * pop, (size * 0.62 + pad_y) * pop
        ImageDraw.Draw(img).rounded_rectangle(
            [p.cx - half_w, p.cy - half_h, p.cx + half_w, p.cy + half_h],
            radius=size * 0.22,
            fill=_accent_for_word(spec, active),
        )
    if anim == "underline" and active is not None:
        p = placed[active]
        grow = _curve(SLIDE_CURVE, t_ms - word_starts[active])
        half = (p.width / 2 + size * 0.06) * grow
        y0 = p.cy + size * 0.5
        ImageDraw.Draw(img).rounded_rectangle(
            [p.cx - half, y0, p.cx + half, y0 + max(4, size * 0.13)],
            radius=size * 0.06,
            fill=_accent_for_word(spec, active),
        )
    for i, (w, p) in enumerate(zip(page.words, placed, strict=True)):
        since = t_ms - word_starts[i]
        keyword = is_keyword(w.text)
        word_accent = _accent_for_word(spec, i)
        if anim in WORD_BY_WORD_ANIMATIONS:
            if since < 0:
                continue
            curve = BOUNCE_CURVE if anim == "bounce" else POP_CURVE
            _draw_word(img, p, size, word_accent if keyword else base, spec, _curve(curve, since), eff_font)
        elif anim == "highlight":
            if priority_kw_idx is not None:
                is_hi = i == priority_kw_idx
            else:
                is_hi = i == active
            _draw_word(img, p, size, word_accent if is_hi else base, spec, font_path=eff_font)
        elif anim == "underline":
            _draw_word(img, p, size, base, spec, font_path=eff_font)
        elif anim == "static":
            is_hi = (i == priority_kw_idx) if priority_kw_idx is not None else keyword
            _draw_word(img, p, size, word_accent if is_hi else base, spec, font_path=eff_font)
        elif anim == "fade":
            _draw_word(img, p, size, base, spec, font_path=eff_font, alpha=_curve(FADE_CURVE, since))
        elif anim == "boxed":
            fill = base if i == active or since >= 0 else _rgba("#FFFFFF", 0.55)
            _draw_word(img, p, size, fill, spec, font_path=eff_font)
        elif anim == "sweep":
            _draw_word(img, p, size, base, spec, font_path=eff_font)
            span = max(1, w.end_ms - w.start_ms)
            frac = min(1.0, max(0.0, since / span))
            if frac > 0:
                layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
                _draw_word(layer, p, size, word_accent, spec, font_path=eff_font)
                cut = round(p.cx - p.width / 2 - size * 0.1 + (p.width + size * 0.2) * frac)
                region = (0, 0, max(0, min(cut, img.width)), img.height)
                if region[2] > 0:
                    img.alpha_composite(layer.crop(region), (0, 0))
    if spec.shows_emoji:
        hits = [
            i
            for i in started
            if icon_for(page.words[i].text) and (allowed_emoji_indices is None or i in allowed_emoji_indices)
        ]
        if hits:
            i = hits[-1]
            icon_size = round(size * 1.7)
            scale = _curve(BOUNCE_CURVE, t_ms - word_starts[i])
            px = round(icon_size * scale)
            if px > 4:
                icon = draw_icon(icon_for(page.words[i].text), icon_size).resize((px, px), Image.Resampling.BILINEAR)
                top_line = min(p.cy for p in placed)
                cy = max(top_line - size * 0.6 - icon_size / 2, height * SAFE_TOP + icon_size / 2)
                img.alpha_composite(icon, (round(width / 2 - px / 2), round(cy - px / 2)))
    return img


HOOK_TEMPLATES = ("card", "banner", "bold", "slide")


@dataclass(frozen=True)
class Hook:
    text: str
    duration_ms: int = 2000
    template: str = "card"

    def __post_init__(self) -> None:
        if self.template not in HOOK_TEMPLATES:
            raise ValueError(f"unknown hook template; choose one of {', '.join(HOOK_TEMPLATES)}")


def _hook_lines(d: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: float) -> list[str]:
    return wrap_text_lines(text, lambda s: d.textlength(shape_text(s).text, font=font), max_w)[:3]


def _paste_hook(img: Image.Image, card: Image.Image, cx: float, cy: float, fade: float) -> None:
    if fade < 1:
        card.putalpha(card.getchannel("A").point(lambda a: round(a * fade)))
    img.alpha_composite(card, (round(cx - card.width / 2), round(cy - card.height / 2)))


def draw_hook(img: Image.Image, hook: Hook, spec: CaptionStyleSpec, t_ms: float, width: int, height: int) -> None:
    """Opening title near the top in one of HOOK_TEMPLATES; it fades out over its last 300 ms."""
    if not 0 <= t_ms < hook.duration_ms:
        return
    fade = min(1.0, (hook.duration_ms - t_ms) / 300)
    size = round(60 * min(width, height) / 1080)
    font = _font(size, text=hook.text)
    d = ImageDraw.Draw(img)
    line_h = size * 1.25
    cy = height * 0.09
    lines = [shape_text(ln).text for ln in _hook_lines(d, hook.text, font, width * 0.86)]
    if hook.template == "card":
        scale = _curve((0.6, 0.9, 1.06, 1.0), t_ms)
        text_w = max(d.textlength(line, font=font) for line in lines)
        pad = size * 0.55
        box_w, box_h = text_w + 2 * pad, line_h * len(lines) + 2 * pad * 0.7
        card = Image.new("RGBA", (math.ceil(box_w), math.ceil(box_h)), (0, 0, 0, 0))
        cd = ImageDraw.Draw(card)
        cd.rounded_rectangle([0, 0, box_w - 1, box_h - 1], radius=size * 0.45, fill=(255, 255, 255, 245))
        accent_bar = [0, box_h - size * 0.18, box_w - 1, box_h - 1]
        cd.rounded_rectangle(accent_bar, radius=size * 0.09, fill=_rgba(spec.accent_color))
        for i, line in enumerate(lines):
            cd.text((box_w / 2, pad * 0.7 + line_h * (i + 0.5)), line, font=font, fill=(16, 16, 22, 255), anchor="mm")
        w, h = max(1, round(box_w * scale)), max(1, round(box_h * scale))
        cy = max(cy, h / 2 + height * 0.02)
        _paste_hook(img, card.resize((w, h), Image.Resampling.BILINEAR), width / 2, cy, fade)
        return
    box_h = math.ceil(line_h * len(lines) + size * 0.8)
    cy = max(cy, box_h / 2 + height * 0.02)
    if hook.template == "banner":
        # Full-width accent band that drops in from above the frame.
        drop = 1 - _curve((0.0, 0.8, 1.05, 1.0), t_ms)
        card = Image.new("RGBA", (width, box_h), _rgba(spec.accent_color))
        cd = ImageDraw.Draw(card)
        for i, line in enumerate(lines):
            cd.text((width / 2, size * 0.4 + line_h * (i + 0.5)), line, font=font, fill=(16, 16, 22, 255), anchor="mm")
        _paste_hook(img, card, width / 2, cy - drop * box_h, fade)
    elif hook.template == "bold":
        # No card: large stroked text in the accent colour, popping in.
        big = _font(round(size * 1.45), text=hook.text)
        lines = [shape_text(ln).text for ln in _hook_lines(d, hook.text.upper(), big, width * 0.88)]
        row_h = size * 1.45 * 1.2
        bold_h = math.ceil(row_h * len(lines) + size * 0.6)
        card = Image.new("RGBA", (width, bold_h), (0, 0, 0, 0))
        cd = ImageDraw.Draw(card)
        for i, line in enumerate(lines):
            cd.text(
                (width / 2, size * 0.3 + row_h * (i + 0.5)),
                line,
                font=big,
                fill=_rgba(spec.accent_color),
                anchor="mm",
                stroke_width=max(2, size // 9),
                stroke_fill=(0, 0, 0, 255),
            )
        scale = _curve((0.5, 1.12, 1.0), t_ms)
        w, h = max(1, round(width * scale)), max(1, round(bold_h * scale))
        cy = max(cy, h / 2 + height * 0.02)
        _paste_hook(img, card.resize((w, h), Image.Resampling.BILINEAR), width / 2, cy, fade)
    else:  # slide: dark pill sliding in from the left edge with an accent stripe
        text_w = max(d.textlength(line, font=font) for line in lines)
        box_w = math.ceil(text_w + size + size * 0.25)
        card = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        cd = ImageDraw.Draw(card)
        cd.rounded_rectangle([0, 0, box_w - 1, box_h - 1], radius=size * 0.3, fill=(16, 16, 22, 235))
        cd.rectangle([0, 0, size * 0.25, box_h - 1], fill=_rgba(spec.accent_color))
        for i, line in enumerate(lines):
            cd.text(
                (size * 0.25 + (box_w - size * 0.25) / 2, size * 0.4 + line_h * (i + 0.5)),
                line,
                font=font,
                fill=(255, 255, 255, 255),
                anchor="mm",
            )
        eased = 1 - (1 - min(1.0, t_ms / 400)) ** 3
        left = -box_w + (width / 2 - box_w / 2 + box_w) * eased
        _paste_hook(img, card, left + box_w / 2, cy, fade)


# ---------- rasterize a whole caption track ----------


def _allowed_emoji_hits(
    pages: Sequence[Page],
    spec: CaptionStyleSpec,
) -> tuple[list[frozenset[int] | None], int]:
    """Select which word indices per page may render a caption-pass icon, honoring ``spec.max_emojis``."""
    if not spec.shows_emoji:
        return [frozenset() for _ in pages], 0
    if spec.max_emojis is None:
        total = sum(1 for page in pages for w in page.words if icon_for(w.text))
        return [None for _ in pages], total
    remaining = max(0, int(spec.max_emojis))
    per_page: list[frozenset[int] | None] = []
    applied = 0
    for page in pages:
        allowed: list[int] = []
        for idx, word in enumerate(page.words):
            if remaining <= 0:
                break
            if icon_for(word.text):
                allowed.append(idx)
                remaining -= 1
                applied += 1
        per_page.append(frozenset(allowed))
    return per_page, applied


def _breakpoints(
    pages: Sequence[Page],
    spec: CaptionStyleSpec,
    hook: Hook | None,
    total_ms: int,
    allowed_emoji_per_page: Sequence[frozenset[int] | None] | None = None,
) -> list[int]:
    times: set[float] = {0, total_ms}
    for p_idx, page in enumerate(pages):
        times.update((page.start_ms, page.end_ms))
        word_starts = _word_starts(page, spec)
        allowed = allowed_emoji_per_page[p_idx] if allowed_emoji_per_page is not None else None
        for w_idx, (w, ws) in enumerate(zip(page.words, word_starts, strict=True)):
            times.add(ws)
            has_icon = spec.shows_emoji and bool(icon_for(w.text)) and (allowed is None or w_idx in allowed)
            if spec.animation not in ("static", "highlight", "sweep") or has_icon:
                times.update(ws + k * FRAME_MS for k in range(1, len(BOUNCE_CURVE) + 1))
            if spec.animation == "sweep":
                span = max(1, w.end_ms - w.start_ms)
                steps = max(1, min(12, round(span / 50)))
                times.update(ws + span * k / steps for k in range(1, steps + 1))
    if hook:
        times.update(k * FRAME_MS for k in range(5))
        times.update(hook.duration_ms - 300 + k * 50 for k in range(7))
    return sorted({round(t) for t in times if 0 <= t <= total_ms})


@dataclass(frozen=True)
class Raster:
    concat_file: Path
    frames: int  # entries in the concat list
    images: int  # distinct PNG files written
    applied_emojis: int = 0


def rasterize(
    pages: Sequence[Page],
    spec: CaptionStyleSpec,
    total_ms: int,
    out_dir: Path,
    width: int = 1080,
    height: int = 1920,
    hook: Hook | None = None,
    progress: Callable[[float], None] = lambda _f: None,
    font_path: Path | None = None,
) -> Raster:
    """Write the caption track as PNGs plus an ffmpeg concat list (`captions.txt`) covering [0, total_ms]."""
    out_dir.mkdir(parents=True, exist_ok=True)
    allowed_per_page, applied_emojis = _allowed_emoji_hits(pages, spec)
    times = _breakpoints(pages, spec, hook, total_ms, allowed_emoji_per_page=allowed_per_page)
    by_hash: dict[str, str] = {}
    entries: list[tuple[str, int]] = []
    page_i = 0
    for k, (t0, t1) in enumerate(zip(times, times[1:], strict=False)):
        if t1 <= t0:
            continue
        while page_i < len(pages) and pages[page_i].end_ms <= t0:
            page_i += 1
        img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        if page_i < len(pages) and pages[page_i].start_ms <= t0:
            draw_page(
                img,
                pages[page_i],
                spec,
                t0,
                width,
                height,
                font_path,
                allowed_emoji_indices=allowed_per_page[page_i],
            )
        if hook:
            draw_hook(img, hook, spec, t0, width, height)
        digest = hashlib.blake2b(img.tobytes(), digest_size=16).hexdigest()
        name = by_hash.get(digest)
        if name is None:
            name = f"cap_{len(by_hash):05d}.png"
            img.save(out_dir / name, format="PNG", compress_level=1)
            by_hash[digest] = name
        if entries and entries[-1][0] == name:
            entries[-1] = (name, entries[-1][1] + t1 - t0)
        else:
            entries.append((name, t1 - t0))
        if k % 25 == 0:
            progress(k / max(1, len(times) - 1))
    if not entries:
        name = "cap_empty.png"
        Image.new("RGBA", (width, height), (0, 0, 0, 0)).save(out_dir / name, format="PNG")
        entries.append((name, total_ms))
    lines = ["ffconcat version 1.0"]
    for name, ms in entries:
        lines += [f"file '{name}'", f"duration {ms / 1000:.3f}"]
    lines.append(f"file '{entries[-1][0]}'")  # the concat demuxer ignores the last entry's duration otherwise
    concat = out_dir / "captions.txt"
    concat.write_text("\n".join(lines) + "\n")
    progress(1.0)
    return Raster(concat, len(entries), len(by_hash), applied_emojis=applied_emojis)


def _backdrop(width: int, height: int) -> Image.Image:
    """A plain blue-to-amber gradient standing in for video, so a preview shows outline, box and shadow."""
    top, bottom = (28, 44, 78), (196, 120, 64)
    column = Image.new("RGBA", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        column.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom, strict=True)) + (255,))
    return column.resize((width, height))


def render_preview(
    spec: CaptionStyleSpec,
    out: Path,
    width: int = 540,
    height: int = 960,
    background: bool = False,
    font_path: Path | None = None,
) -> Path:
    """A still of the style mid-phrase (third word just spoken), used for the dashboard's style picker.

    Transparent by default; `background` puts it on a gradient so the PNG reads on its own."""
    sample = ["This", "changes", "everything", "fast!"][: max(3, min(4, spec.words_per_page))]
    words = tuple(Word(t, i * 300, i * 300 + 280) for i, t in enumerate(sample))
    page = Page(words, 0, 2000)
    img = _backdrop(width, height) if background else Image.new("RGBA", (width, height), (0, 0, 0, 0))
    t = words[2].start_ms + 200
    if spec.shows_emoji:
        page = Page((Word("Make", 0, 280), Word("more", 300, 580), Word("money", 600, 880)), 0, 2000)
        t = 600 + 200
    if spec.words_per_page < len(page.words):
        page = Page(page.words[-spec.words_per_page :], page.words[-spec.words_per_page].start_ms, 2000)
    draw_page(img, page, spec, t, width, height, font_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG", optimize=True)
    return out
