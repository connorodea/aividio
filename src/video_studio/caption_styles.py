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
from pydantic import BaseModel, Field

from video_studio.edit_ops import EMPHASIS_WORDS, Word
from video_studio.timeline import CaptionStyle

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "DejaVuSans-Bold.ttf"
FRAME_MS = 1000 / 30
Animation = Literal["pop", "highlight", "sweep", "emoji", "boxed"]


class CaptionStyleSpec(BaseModel, frozen=True):
    """A caption look for uploaded videos. `caption_style` uses the same fields as video templates."""

    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str
    description: str
    animation: Animation
    caption_style: CaptionStyle
    accent_color: str
    uppercase: bool = True
    words_per_page: int = Field(ge=1, le=6)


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
    )
}
DEFAULT_STYLE = "pop"


def get_style(style_id: str) -> CaptionStyleSpec:
    try:
        return STYLES[style_id]
    except KeyError:
        raise KeyError(f"unknown caption style {style_id!r}; valid ids: {', '.join(STYLES)}") from None


def catalog() -> list[dict]:
    """Caption styles in the same shape as GET /v1/templates, plus the animation and accent colour."""
    return [
        {
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "caption_style": s.caption_style.model_dump(),
            "animation": s.animation,
            "accent_color": s.accent_color,
        }
        for s in STYLES.values()
    ]


# ---------- emoji accents ----------

EMOJI_KEYWORDS: dict[str, str] = {}
for _icon, _words in {
    "flame": "fire hot viral burn burning lit",
    "money": "money dollar dollars cash pay paid price cost rich profit revenue sales",
    "heart": "love heart loved favorite favourite care",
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


@lru_cache(maxsize=32)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_PATH), size)


@dataclass(frozen=True)
class _Placed:
    text: str
    cx: float
    cy: float
    width: float


def _layout(texts: Sequence[str], spec: CaptionStyleSpec, width: int, height: int) -> tuple[list[_Placed], int]:
    """Centre words in at most two lines; shrink the font until they fit. Returns placements and font size."""
    style = spec.caption_style
    size = round(style.font_size * width / 1080)
    max_w = width * style.max_width_ratio
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    while True:
        font = _font(size)
        space = probe.textlength(" ", font=font)
        widths = [probe.textlength(t, font=font) for t in texts]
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
    top = height * style.y_ratio - line_h * len(lines) / 2
    placed: list[_Placed] = [None] * len(texts)  # type: ignore[list-item]
    for li, idx in enumerate(lines):
        total = sum(widths[i] for i in idx) + space * (len(idx) - 1)
        x = (width - total) / 2
        cy = top + line_h * (li + 0.5)
        for i in idx:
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
) -> None:
    if scale <= 0.05:
        return
    d = ImageDraw.Draw(img)
    font = _font(max(8, round(size * scale)))
    stroke = round(spec.caption_style.stroke_width * size / spec.caption_style.font_size * scale)
    shadow = max(2, round(size * 0.05))
    d.text(
        (p.cx, p.cy + shadow),
        p.text,
        font=font,
        fill=(0, 0, 0, 110),
        anchor="mm",
        stroke_width=stroke,
        stroke_fill=(0, 0, 0, 110),
    )
    d.text(
        (p.cx, p.cy),
        p.text,
        font=font,
        fill=fill,
        anchor="mm",
        stroke_width=stroke,
        stroke_fill=_rgba(spec.caption_style.stroke_color),
    )


def draw_page(
    img: Image.Image, page: Page, spec: CaptionStyleSpec, t_ms: float, width: int, height: int
) -> Image.Image:
    """Draw `page` as it looks at output time `t_ms` onto `img` (transparent, full frame)."""
    anim = spec.animation
    started = [i for i, w in enumerate(page.words) if w.start_ms <= t_ms]
    if anim in ("pop", "emoji"):
        # Word-by-word styles show only the words spoken so far, centred as the line grows.
        page = Page(page.words[: len(started)], page.start_ms, page.end_ms)
        if not page.words:
            return img
    texts = [_display(w.text, spec) for w in page.words]
    placed, size = _layout(texts, spec, width, height)
    base = _rgba(spec.caption_style.text_color)
    accent = _rgba(spec.accent_color)
    active = started[-1] if started else None
    if anim == "boxed" and active is not None:
        p = placed[active]
        pad_x, pad_y = size * 0.22, size * 0.16
        pop = _curve((0.85, 1.08, 1.0), t_ms - page.words[active].start_ms)
        half_w, half_h = (p.width / 2 + pad_x) * pop, (size * 0.62 + pad_y) * pop
        ImageDraw.Draw(img).rounded_rectangle(
            [p.cx - half_w, p.cy - half_h, p.cx + half_w, p.cy + half_h], radius=size * 0.22, fill=accent
        )
    for i, (w, p) in enumerate(zip(page.words, placed, strict=True)):
        since = t_ms - w.start_ms
        keyword = is_keyword(w.text)
        if anim in ("pop", "emoji"):
            if since < 0:
                continue
            _draw_word(img, p, size, accent if keyword else base, spec, _curve(POP_CURVE, since))
        elif anim == "highlight":
            _draw_word(img, p, size, accent if i == active else base, spec)
        elif anim == "boxed":
            _draw_word(img, p, size, base if i == active or since >= 0 else _rgba("#FFFFFF", 0.55), spec)
        elif anim == "sweep":
            _draw_word(img, p, size, base, spec)
            span = max(1, w.end_ms - w.start_ms)
            frac = min(1.0, max(0.0, since / span))
            if frac > 0:
                layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
                _draw_word(layer, p, size, accent, spec)
                cut = round(p.cx - p.width / 2 - size * 0.1 + (p.width + size * 0.2) * frac)
                region = (0, 0, max(0, min(cut, img.width)), img.height)
                if region[2] > 0:
                    img.alpha_composite(layer.crop(region), (0, 0))
    if anim == "emoji":
        hits = [i for i in started if icon_for(page.words[i].text)]
        if hits:
            i = hits[-1]
            icon_size = round(size * 1.7)
            scale = _curve(BOUNCE_CURVE, t_ms - page.words[i].start_ms)
            px = round(icon_size * scale)
            if px > 4:
                icon = draw_icon(icon_for(page.words[i].text), icon_size).resize((px, px), Image.Resampling.BILINEAR)
                top_line = min(p.cy for p in placed)
                cy = top_line - size * 0.6 - icon_size / 2
                img.alpha_composite(icon, (round(width / 2 - px / 2), round(cy - px / 2)))
    return img


@dataclass(frozen=True)
class Hook:
    text: str
    duration_ms: int = 2000


def draw_hook(img: Image.Image, hook: Hook, spec: CaptionStyleSpec, t_ms: float, width: int, height: int) -> None:
    """Opening title card near the top: scales in, holds, fades out over its last 300 ms."""
    if not 0 <= t_ms < hook.duration_ms:
        return
    scale = _curve((0.6, 0.9, 1.06, 1.0), t_ms)
    fade = min(1.0, (hook.duration_ms - t_ms) / 300)
    size = round(60 * width / 1080)
    font = _font(size)
    d = ImageDraw.Draw(img)
    words, lines = hook.text.split(), [""]
    for word in words:
        trial = f"{lines[-1]} {word}".strip()
        if lines[-1] and d.textlength(trial, font=font) > width * 0.86:
            lines.append(word)
        else:
            lines[-1] = trial
    lines = lines[:3]
    line_h = size * 1.25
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
    card = card.resize((w, h), Image.Resampling.BILINEAR)
    if fade < 1:
        card.putalpha(card.getchannel("A").point(lambda a: round(a * fade)))
    img.alpha_composite(card, (round(width / 2 - w / 2), round(height * 0.09 - h / 2)))


# ---------- rasterize a whole caption track ----------


def _breakpoints(pages: Sequence[Page], spec: CaptionStyleSpec, hook: Hook | None, total_ms: int) -> list[int]:
    times: set[float] = {0, total_ms}
    for page in pages:
        times.update((page.start_ms, page.end_ms))
        for w in page.words:
            times.add(w.start_ms)
            if spec.animation in ("pop", "emoji", "boxed"):
                times.update(w.start_ms + k * FRAME_MS for k in range(1, len(BOUNCE_CURVE) + 1))
            if spec.animation == "sweep":
                span = max(1, w.end_ms - w.start_ms)
                steps = max(1, min(12, round(span / 50)))
                times.update(w.start_ms + span * k / steps for k in range(1, steps + 1))
    if hook:
        times.update(k * FRAME_MS for k in range(5))
        times.update(hook.duration_ms - 300 + k * 50 for k in range(7))
    return sorted({round(t) for t in times if 0 <= t <= total_ms})


@dataclass(frozen=True)
class Raster:
    concat_file: Path
    frames: int  # entries in the concat list
    images: int  # distinct PNG files written


def rasterize(
    pages: Sequence[Page],
    spec: CaptionStyleSpec,
    total_ms: int,
    out_dir: Path,
    width: int = 1080,
    height: int = 1920,
    hook: Hook | None = None,
    progress: Callable[[float], None] = lambda _f: None,
) -> Raster:
    """Write the caption track as PNGs plus an ffmpeg concat list (`captions.txt`) covering [0, total_ms]."""
    out_dir.mkdir(parents=True, exist_ok=True)
    times = _breakpoints(pages, spec, hook, total_ms)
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
            draw_page(img, pages[page_i], spec, t0, width, height)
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
    return Raster(concat, len(entries), len(by_hash))


def render_preview(spec: CaptionStyleSpec, out: Path, width: int = 540, height: int = 960) -> Path:
    """A still of the style mid-phrase (third word just spoken), used for the dashboard's style picker."""
    sample = ["This", "changes", "everything", "fast!"][: max(3, min(4, spec.words_per_page))]
    words = tuple(Word(t, i * 300, i * 300 + 280) for i, t in enumerate(sample))
    page = Page(words, 0, 2000)
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    t = words[2].start_ms + 200
    if spec.animation == "emoji":
        page = Page((Word("Make", 0, 280), Word("more", 300, 580), Word("money", 600, 880)), 0, 2000)
        t = 600 + 200
    draw_page(img, page, spec, t, width, height)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG", optimize=True)
    return out
