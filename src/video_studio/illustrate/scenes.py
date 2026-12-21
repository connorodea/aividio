"""Original procedural illustrator, SVG kit fragment composer, and contact sheet builder (VS-15-002).

Every drawing primitive in this module is original Python code using Pillow (offline procedural mode)
or composing fragments against the bundled ``illustrate/kit/doodle/kit_defs.svg`` library. Paid image
providers are never invoked here.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from PIL import Image, ImageColor, ImageDraw, ImageFont

from video_studio.illustrate.build import compose_scene
from video_studio.illustrate.character import CharacterSheet, check_fragment
from video_studio.illustrate.explainer import ExplainerBeat
from video_studio.illustrate.style_profile import LANDSCAPE_CANVAS, StyleProfile

_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/MarkerFelt.ttc",
    "/System/Library/Fonts/Supplemental/ChalkboardSE.ttc",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_MONO_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
)


def _rgb(hex_color: str) -> tuple[int, int, int]:
    r, g, b = ImageColor.getrgb(hex_color)
    return (r, g, b)


def _font(size: int, *, mono: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _MONO_CANDIDATES if mono else _FONT_CANDIDATES
    for candidate in candidates:
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size=max(10, size))
            except OSError:
                continue
    return ImageFont.load_default()


def _wobble_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    seed: int,
    steps: int = 8,
    amp: float = 2.4,
) -> list[tuple[float, float]]:
    """Generate a subtle hand-drawn polyline between ``p0`` and ``p1``."""
    x0, y0 = p0
    x1, y1 = p1
    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / length, dx / length
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        jitter = 0.0 if i in (0, steps) else math.sin(seed * 1.7 + i * 2.3) * amp
        pts.append((x0 + dx * t + nx * jitter, y0 + dy * t + ny * jitter))
    return pts


def _ink_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    ink: tuple[int, int, int],
    *,
    width: int = 7,
    seed: int = 1,
) -> None:
    pts = _wobble_points(p0, p1, seed=seed)
    draw.line(pts, fill=ink, width=width, joint="curve")


def _ink_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    fill: tuple[int, int, int],
    ink: tuple[int, int, int],
    *,
    width: int = 7,
    radius: int = 18,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=ink, width=width)


def _wrap_text(text: str, max_chars: int = 28, max_lines: int = 3) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= max_chars:
            cur = f"{cur} {w}"
        else:
            lines.append(cur)
            cur = w
            if len(lines) >= max_lines - 1:
                break
    lines.append(cur)
    return lines[:max_lines]


def _draw_head(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    head_id: str,
    ink: tuple[int, int, int],
    *,
    stroke_w: int = 7,
    glasses: bool = False,
) -> None:
    r = radius
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255), outline=ink, width=stroke_w)
    ex = r * 0.31
    ey = cy - r * 0.08
    if head_id == "head-happy":
        draw.arc(
            (cx - ex - r * 0.14, ey - r * 0.12, cx - ex + r * 0.14, ey + r * 0.12), 200, 340, fill=ink, width=stroke_w
        )
        draw.arc(
            (cx + ex - r * 0.14, ey - r * 0.12, cx + ex + r * 0.14, ey + r * 0.12), 200, 340, fill=ink, width=stroke_w
        )
        draw.arc((cx - r * 0.36, cy + r * 0.06, cx + r * 0.36, cy + r * 0.56), 15, 165, fill=ink, width=stroke_w)
    elif head_id == "head-surprised":
        er = r * 0.13
        draw.ellipse((cx - ex - er, ey - er, cx - ex + er, ey + er), fill=ink)
        draw.ellipse((cx + ex - er, ey - er, cx + ex + er, ey + er), fill=ink)
        draw.ellipse((cx - r * 0.15, cy + r * 0.25, cx + r * 0.15, cy + r * 0.62), fill=ink)
    elif head_id == "head-worried" or head_id == "head-sad":
        er = r * 0.09
        draw.ellipse((cx - ex - er, ey - er, cx - ex + er, ey + er), fill=ink)
        draw.ellipse((cx + ex - er, ey - er, cx + ex + er, ey + er), fill=ink)
        draw.arc((cx - r * 0.30, cy + r * 0.30, cx + r * 0.30, cy + r * 0.65), 200, 340, fill=ink, width=stroke_w)
    elif head_id == "head-thinking":
        draw.line((cx - ex - r * 0.12, ey, cx - ex + r * 0.12, ey), fill=ink, width=stroke_w)
        draw.line((cx + ex - r * 0.12, ey, cx + ex + r * 0.12, ey), fill=ink, width=stroke_w)
        draw.line((cx - r * 0.18, cy + r * 0.40, cx + r * 0.20, cy + r * 0.34), fill=ink, width=stroke_w)
    else:
        # neutral / curious / smug
        er = r * 0.10
        draw.ellipse((cx - ex - er, ey - er * 1.2, cx - ex + er, ey + er * 1.2), fill=ink)
        draw.ellipse((cx + ex - er, ey - er * 1.2, cx + ex + er, ey + er * 1.2), fill=ink)
        # Brows
        brow_l = ey - r * 0.26
        brow_r = ey - r * (0.36 if head_id == "head-curious" else 0.26)
        draw.line((cx - ex - r * 0.16, brow_l, cx - ex + r * 0.16, brow_l - 4), fill=ink, width=max(4, stroke_w - 2))
        draw.line((cx + ex - r * 0.16, brow_r, cx + ex + r * 0.16, brow_r - 4), fill=ink, width=max(4, stroke_w - 2))
        if head_id == "head-smug":
            draw.arc((cx - r * 0.25, cy + r * 0.18, cx + r * 0.32, cy + r * 0.50), 10, 145, fill=ink, width=stroke_w)
        else:
            draw.line((cx - r * 0.22, cy + r * 0.40, cx + r * 0.22, cy + r * 0.40), fill=ink, width=stroke_w)

    if glasses:
        gr = r * 0.24
        draw.ellipse((cx - ex - gr, ey - gr, cx - ex + gr, ey + gr), outline=ink, width=max(4, stroke_w - 2))
        draw.ellipse((cx + ex - gr, ey - gr, cx + ex + gr, ey + gr), outline=ink, width=max(4, stroke_w - 2))
        draw.line((cx - ex + gr, ey, cx + ex - gr, ey), fill=ink, width=max(4, stroke_w - 2))


def _draw_standing_character(
    draw: ImageDraw.ImageDraw,
    x: float,
    floor_y: float,
    *,
    scale: float,
    head_id: str,
    body_id: str,
    shirt_fill: tuple[int, int, int],
    ink: tuple[int, int, int],
    stroke_w: int = 7,
    glasses: bool = False,
) -> None:
    """Draw the episode's locked stick/editorial character standing on ``floor_y``."""
    body_h = 285 * scale
    neck_y = floor_y - body_h
    hip_y = neck_y + 155 * scale
    shoulder_y = neck_y + 38 * scale

    # Colored torso tunic / shirt keeps the character visually consistent with the episode sheet.
    torso = [
        (x - 36 * scale, shoulder_y),
        (x + 36 * scale, shoulder_y),
        (x + 44 * scale, hip_y),
        (x - 44 * scale, hip_y),
    ]
    draw.polygon(torso, fill=shirt_fill, outline=ink)
    draw.line([*torso, torso[0]], fill=ink, width=stroke_w)

    # Legs
    if body_id == "body-walk":
        draw.line((x - 12 * scale, hip_y, x - 62 * scale, floor_y), fill=ink, width=stroke_w)
        draw.line((x + 12 * scale, hip_y, x + 64 * scale, floor_y - 34 * scale), fill=ink, width=stroke_w)
        draw.line((x + 64 * scale, floor_y - 34 * scale, x + 48 * scale, floor_y), fill=ink, width=stroke_w)
    else:
        draw.line((x - 18 * scale, hip_y, x - 44 * scale, floor_y), fill=ink, width=stroke_w)
        draw.line((x + 18 * scale, hip_y, x + 44 * scale, floor_y), fill=ink, width=stroke_w)

    # Arms
    if body_id == "body-point":
        draw.line(
            (x - 36 * scale, shoulder_y + 8 * scale, x - 78 * scale, hip_y - 10 * scale), fill=ink, width=stroke_w
        )
        draw.line(
            (x + 36 * scale, shoulder_y + 8 * scale, x + 132 * scale, neck_y - 26 * scale), fill=ink, width=stroke_w
        )
    elif body_id == "body-present":
        draw.line(
            (x - 36 * scale, shoulder_y + 8 * scale, x - 72 * scale, hip_y - 12 * scale), fill=ink, width=stroke_w
        )
        draw.line(
            (x + 36 * scale, shoulder_y + 8 * scale, x + 128 * scale, shoulder_y + 38 * scale), fill=ink, width=stroke_w
        )
    elif body_id == "body-shrug":
        draw.line(
            (x - 36 * scale, shoulder_y + 8 * scale, x - 92 * scale, neck_y + 20 * scale), fill=ink, width=stroke_w
        )
        draw.line(
            (x + 36 * scale, shoulder_y + 8 * scale, x + 92 * scale, neck_y + 20 * scale), fill=ink, width=stroke_w
        )
    elif body_id == "body-wave":
        draw.line((x - 36 * scale, shoulder_y + 8 * scale, x - 70 * scale, hip_y), fill=ink, width=stroke_w)
        draw.line(
            (x + 36 * scale, shoulder_y + 8 * scale, x + 106 * scale, neck_y - 68 * scale), fill=ink, width=stroke_w
        )
    elif body_id == "body-think":
        draw.line((x - 36 * scale, shoulder_y + 8 * scale, x - 72 * scale, hip_y), fill=ink, width=stroke_w)
        draw.line(
            (
                x + 36 * scale,
                shoulder_y + 8 * scale,
                x + 68 * scale,
                shoulder_y + 58 * scale,
                x + 28 * scale,
                neck_y - 8 * scale,
            ),
            fill=ink,
            width=stroke_w,
        )
    else:
        draw.line((x - 36 * scale, shoulder_y + 8 * scale, x - 74 * scale, hip_y - 6 * scale), fill=ink, width=stroke_w)
        draw.line((x + 36 * scale, shoulder_y + 8 * scale, x + 74 * scale, hip_y - 6 * scale), fill=ink, width=stroke_w)

    # Head
    _draw_head(
        draw,
        x,
        neck_y - 64 * scale,
        68 * scale,
        head_id,
        ink,
        stroke_w=stroke_w,
        glasses=glasses,
    )


def _draw_closeup_character(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    *,
    head_id: str,
    shirt_fill: tuple[int, int, int],
    ink: tuple[int, int, int],
    stroke_w: int = 8,
    glasses: bool = False,
) -> None:
    """Draw a framed close-up bust (big head + rounded colored shoulders)."""
    # Shoulders bust
    draw.pieslice((cx - 310, cy + 95, cx + 310, cy + 640), 180, 360, fill=shirt_fill, outline=ink, width=stroke_w)
    draw.rectangle((cx - 310, cy + 360, cx + 310, cy + 640), fill=shirt_fill)
    draw.line((cx - 310, cy + 360, cx - 310, cy + 640), fill=ink, width=stroke_w)
    draw.line((cx + 310, cy + 360, cx + 310, cy + 640), fill=ink, width=stroke_w)
    _draw_head(draw, cx, cy, 175, head_id, ink, stroke_w=stroke_w, glasses=glasses)


def _draw_icon(
    draw: ImageDraw.ImageDraw,
    icon_id: str,
    cx: float,
    cy: float,
    size: float,
    accent: tuple[int, int, int],
    ink: tuple[int, int, int],
    *,
    stroke_w: int = 6,
) -> None:
    """Draw an original hand-drawn vector icon centered at ``(cx, cy)``."""
    r = size * 0.42
    if icon_id in {"prop-bulb", "bulb"}:
        draw.ellipse((cx - r, cy - r * 1.1, cx + r, cy + r * 0.7), fill=(255, 217, 90), outline=ink, width=stroke_w)
        draw.rectangle(
            (cx - r * 0.45, cy + r * 0.55, cx + r * 0.45, cy + r * 1.05),
            fill=(220, 220, 220),
            outline=ink,
            width=stroke_w,
        )
    elif icon_id in {"prop-clock", "clock"}:
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255), outline=ink, width=stroke_w)
        draw.line((cx, cy, cx, cy - r * 0.65), fill=ink, width=stroke_w)
        draw.line((cx, cy, cx + r * 0.48, cy + r * 0.22), fill=ink, width=stroke_w)
    elif icon_id in {"prop-check", "check"}:
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(143, 199, 154), outline=ink, width=stroke_w)
        draw.line(
            (cx - r * 0.45, cy, cx - r * 0.1, cy + r * 0.38, cx + r * 0.5, cy - r * 0.38), fill=ink, width=stroke_w + 2
        )
    elif icon_id in {"prop-cross", "cross"}:
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(224, 133, 122), outline=ink, width=stroke_w)
        draw.line((cx - r * 0.4, cy - r * 0.4, cx + r * 0.4, cy + r * 0.4), fill=ink, width=stroke_w + 2)
        draw.line((cx + r * 0.4, cy - r * 0.4, cx - r * 0.4, cy + r * 0.4), fill=ink, width=stroke_w + 2)
    elif icon_id in {"prop-magnifier", "magnifier"}:
        draw.ellipse(
            (cx - r * 0.9, cy - r * 0.9, cx + r * 0.35, cy + r * 0.35),
            fill=(223, 241, 251),
            outline=ink,
            width=stroke_w + 2,
        )
        draw.line((cx + r * 0.25, cy + r * 0.25, cx + r * 0.95, cy + r * 0.95), fill=ink, width=stroke_w + 5)
    elif icon_id in {"prop-paper", "paper"}:
        draw.rectangle(
            (cx - r * 0.78, cy - r, cx + r * 0.78, cy + r), fill=(251, 225, 228), outline=ink, width=stroke_w
        )
        for row in (-0.45, -0.05, 0.35):
            draw.line((cx - r * 0.45, cy + r * row, cx + r * 0.45, cy + r * row), fill=ink, width=max(3, stroke_w - 2))
    elif icon_id in {"prop-gear", "gear"}:
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=accent, outline=ink, width=stroke_w)
        draw.ellipse(
            (cx - r * 0.38, cy - r * 0.38, cx + r * 0.38, cy + r * 0.38),
            fill=(255, 255, 255),
            outline=ink,
            width=stroke_w,
        )
    elif icon_id in {"prop-arrow", "arrow"}:
        draw.line((cx - r, cy, cx + r * 0.75, cy), fill=accent, width=stroke_w + 6)
        draw.line(
            (cx + r * 0.25, cy - r * 0.5, cx + r * 0.85, cy, cx + r * 0.25, cy + r * 0.5), fill=ink, width=stroke_w + 2
        )
    elif icon_id in {"prop-brain", "brain"}:
        draw.ellipse(
            (cx - r, cy - r * 0.78, cx + r * 0.15, cy + r * 0.78), fill=(244, 169, 184), outline=ink, width=stroke_w
        )
        draw.ellipse(
            (cx - r * 0.15, cy - r * 0.78, cx + r, cy + r * 0.78), fill=(244, 169, 184), outline=ink, width=stroke_w
        )
    else:
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=accent, outline=ink, width=stroke_w)
        fnt = _font(int(size * 0.52))
        draw.text((cx, cy), "?", fill=ink, font=fnt, anchor="mm")


def _draw_overlays(
    draw: ImageDraw.ImageDraw,
    beat: ExplainerBeat,
    style: StyleProfile,
    width: int,
    height: int,
) -> None:
    ink = _rgb(style.ink_color)
    # Year stamp badge (top-right)
    if beat.year_stamp:
        stamp_bg = _rgb(style.stamp_background)
        stamp_fg = _rgb(style.stamp_text_color)
        bx0, by0, bx1, by1 = width - 340, 56, width - 72, 162
        _ink_rect(draw, (bx0, by0, bx1, by1), stamp_bg, ink, width=7, radius=14)
        draw.rounded_rectangle((bx0 + 10, by0 + 10, bx1 - 10, by1 - 10), radius=8, outline=ink, width=3)
        draw.text(
            ((bx0 + bx1) / 2, (by0 + by1) / 2), beat.year_stamp, fill=stamp_fg, font=_font(54, mono=True), anchor="mm"
        )

    # Re-hook indicator ribbon (top-left)
    if beat.rehook:
        _ink_rect(draw, (64, 56, 268, 126), _rgb(style.accent_colors[0]), ink, width=5, radius=12)
        draw.text((166, 91), "KEY TURN", fill=ink, font=_font(28), anchor="mm")

    # Lower third tag (bottom-left above floor)
    if beat.lower_third:
        tx0, ty0, tx1, ty1 = 72, height - 210, 740, height - 114
        _ink_rect(draw, (tx0, ty0, tx1, ty1), _rgb(style.paper_color), ink, width=6, radius=12)
        draw.rectangle((tx0 + 8, ty0 + 8, tx0 + 28, ty1 - 8), fill=_rgb(beat.accent_color))
        draw.text((tx0 + 48, (ty0 + ty1) / 2), beat.lower_third[:42], fill=ink, font=_font(36), anchor="lm")


def render_character_reference(
    sheet: CharacterSheet,
    style: StyleProfile,
    out_path: Path,
    *,
    width: int = LANDSCAPE_CANVAS[0],
    height: int = LANDSCAPE_CANVAS[1],
) -> Path:
    """Render the episode's locked character sheet reference card at 1920x1080."""
    img = Image.new("RGB", (width, height), _rgb(style.paper_color))
    draw = ImageDraw.Draw(img)
    ink = _rgb(style.ink_color)
    shirt = _rgb(sheet.shirt_fills[0])
    floor_y = int(height * 0.82)
    draw.rectangle((0, floor_y, width, height), fill=_rgb(style.floor_for(style.paper_color)))
    _ink_line(draw, (0, floor_y), (width, floor_y), ink, width=7, seed=11)

    # Frame & title
    _ink_rect(draw, (64, 48, width - 64, 152), _rgb(style.card_background), ink, width=6, radius=16)
    draw.text((112, 100), f"CHARACTER SHEET · {sheet.display_name.upper()}", fill=ink, font=_font(44), anchor="lm")
    draw.text((width - 112, 100), sheet.character_id, fill=ink, font=_font(32, mono=True), anchor="rm")

    # Standing full pose (left) + close-up bust (center) + palette swatches (right)
    _draw_standing_character(
        draw,
        width * 0.24,
        floor_y,
        scale=1.15,
        head_id=sheet.heads[0],
        body_id=sheet.bodies[0] if sheet.bodies else "body-stand",
        shirt_fill=shirt,
        ink=ink,
        glasses=bool(sheet.glasses),
    )
    _draw_closeup_character(
        draw,
        width * 0.56,
        height * 0.44,
        head_id=sheet.heads[0],
        shirt_fill=shirt,
        ink=ink,
        glasses=bool(sheet.glasses),
    )
    sw_x = int(width * 0.80)
    for idx, color in enumerate(sheet.shirt_fills[:6]):
        sy = 230 + idx * 96
        _ink_rect(draw, (sw_x, sy, sw_x + 250, sy + 72), _rgb(color), ink, width=5, radius=10)
        draw.text((sw_x + 125, sy + 36), color.upper(), fill=ink, font=_font(24, mono=True), anchor="mm")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def render_beat_image(
    beat: ExplainerBeat,
    style: StyleProfile,
    sheet: CharacterSheet,
    out_path: Path,
    *,
    width: int = LANDSCAPE_CANVAS[0],
    height: int = LANDSCAPE_CANVAS[1],
) -> Path:
    """Render one original 1920x1080 procedural illustration for ``beat``."""
    bg = _rgb(beat.background_color)
    accent = _rgb(beat.accent_color)
    ink = _rgb(style.ink_color)
    paper = _rgb(style.paper_color)
    shirt = _rgb(beat.character_shirt_fill)
    floor_y = int(height * 0.815)
    seed = int.from_bytes(hashlib.sha256(beat.beat_id.encode()).digest()[:4], "big") % 10_000

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Editorial floor band on character/stage shots
    if beat.shot_kind not in {"title_card", "versus", "polaroid"}:
        draw.rectangle((0, floor_y, width, height), fill=_rgb(style.floor_for(beat.background_color)))
        _ink_line(draw, (0, floor_y), (width, floor_y), ink, width=7, seed=seed + 3)

    kind = beat.shot_kind
    glasses = bool(sheet.glasses)

    if kind == "title_card":
        _ink_rect(draw, (110, 110, width - 110, height - 110), paper, ink, width=8, radius=28)
        _ink_rect(draw, (140, 140, width - 140, height - 140), paper, accent, width=5, radius=20)
        draw.text(
            (width / 2, 265), f"CHAPTER · {beat.chapter_id.upper()}", fill=ink, font=_font(38, mono=True), anchor="mm"
        )
        lines = _wrap_text(beat.chapter_title, max_chars=26, max_lines=3)
        for i, line in enumerate(lines):
            draw.text((width / 2, 430 + i * 112), line, fill=ink, font=_font(86), anchor="mm")
        underline_y = 430 + len(lines) * 112 + 24
        _ink_line(draw, (width * 0.28, underline_y), (width * 0.72, underline_y), accent, width=12, seed=seed + 1)
        _ink_line(draw, (width * 0.30, underline_y + 18), (width * 0.70, underline_y + 18), ink, width=5, seed=seed + 2)
        # Small locked character corner cameo so every chapter card maintains episode character continuity.
        _draw_standing_character(
            draw,
            width * 0.82,
            height - 165,
            scale=0.68,
            head_id=beat.character_head,
            body_id="body-present",
            shirt_fill=shirt,
            ink=ink,
            stroke_w=6,
            glasses=glasses,
        )

    elif kind == "closeup":
        # Subtle radial accent circle behind bust
        draw.ellipse(
            (width / 2 - 360, height * 0.44 - 360, width / 2 + 360, height * 0.44 + 360),
            fill=paper,
            outline=ink,
            width=6,
        )
        _draw_closeup_character(
            draw,
            width * 0.50,
            height * 0.42,
            head_id=beat.character_head,
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )
        if beat.icon_grid:
            _draw_icon(draw, beat.icon_grid[0], width * 0.79, height * 0.30, 170, accent, ink)

    elif kind == "walk":
        # Hand-drawn motion lines and stepping marks
        for i in range(4):
            y = 320 + i * 90
            _ink_line(draw, (240 + i * 35, y), (620 + i * 20, y), ink, width=5, seed=seed + i)
        for step_x in (340, 560, 780, 1280, 1520):
            draw.ellipse((step_x - 24, floor_y + 30, step_x + 24, floor_y + 52), fill=ink)
        _draw_standing_character(
            draw,
            width * 0.50,
            floor_y,
            scale=1.22,
            head_id=beat.character_head,
            body_id="body-walk",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "skyline":
        # Stylized hand-drawn skyline behind the locked character
        buildings = [
            (120, 420, 290),
            (290, 310, 470),
            (470, 480, 620),
            (620, 240, 810),
            (810, 380, 990),
            (1140, 300, 1340),
            (1340, 450, 1510),
            (1510, 270, 1740),
        ]
        for idx, (x0, y0, x1) in enumerate(buildings):
            b_col = paper if idx % 2 == 0 else _rgb(style.accent_for(idx))
            draw.rectangle((x0, y0, x1, floor_y), fill=b_col, outline=ink, width=6)
            for wy in range(y0 + 36, floor_y - 40, 58):
                for wx in range(x0 + 28, x1 - 36, 46):
                    draw.rectangle((wx, wy, wx + 22, wy + 28), fill=ink)
        _draw_standing_character(
            draw,
            width * 0.53,
            floor_y,
            scale=1.12,
            head_id=beat.character_head,
            body_id=beat.character_body,
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "crowd":
        # Muted background silhouettes flanking the highlighted episode character
        muted = _rgb("#c8c4bc")
        for cx in (260, 470, 690, 1230, 1450, 1660):
            _draw_standing_character(
                draw,
                cx,
                floor_y - 18,
                scale=0.86,
                head_id="head-neutral",
                body_id="body-stand",
                shirt_fill=muted,
                ink=ink,
                stroke_w=5,
                glasses=False,
            )
        _draw_standing_character(
            draw,
            width * 0.50,
            floor_y,
            scale=1.24,
            head_id=beat.character_head,
            body_id=beat.character_body,
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "table":
        # Desk + sliding document cards + character
        _draw_standing_character(
            draw,
            width * 0.24,
            floor_y,
            scale=1.15,
            head_id=beat.character_head,
            body_id="body-think",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )
        # Desk surface
        _ink_rect(draw, (640, 580, 1780, floor_y), _rgb("#d49a5a"), ink, width=8, radius=14)
        # Sliding documents on the desk
        for i in range(3):
            dx0, dy0 = 740 + i * 240, 260 + i * 52
            _ink_rect(draw, (dx0, dy0, dx0 + 360, dy0 + 340), paper, ink, width=6, radius=10)
            draw.rectangle((dx0 + 28, dy0 + 28, dx0 + 220, dy0 + 62), fill=accent, outline=ink, width=4)
            for row in range(4):
                ly = dy0 + 105 + row * 48
                _ink_line(draw, (dx0 + 32, ly), (dx0 + 320, ly), ink, width=5, seed=seed + i * 7 + row)
        draw.text((1210, 690), beat.chapter_title[:36], fill=ink, font=_font(44), anchor="mm")

    elif kind == "map":
        # Parchment map board with dotted route path & pins
        _ink_rect(draw, (640, 130, 1780, floor_y - 36), paper, ink, width=8, radius=22)
        # Abstract landmass shapes
        draw.polygon([(720, 260), (980, 210), (1120, 390), (880, 520), (700, 440)], fill=_rgb("#a8dcc4"), outline=ink)
        draw.polygon(
            [(1260, 340), (1620, 250), (1710, 540), (1440, 690), (1210, 580)], fill=_rgb("#f4c19c"), outline=ink
        )
        # Dotted route path
        route_pts = [(850, 360), (1020, 310), (1190, 450), (1380, 490), (1560, 390)]
        for a, b in zip(route_pts, route_pts[1:], strict=False):
            for step in range(0, 10, 2):
                t0, t1 = step / 10, (step + 1) / 10
                p0 = (a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0)
                p1 = (a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1)
                draw.line((p0, p1), fill=_rgb("#e0525e"), width=9)
        for px, py, label in ((850, 360, "START"), (1560, 390, "GOAL")):
            draw.ellipse((px - 26, py - 26, px + 26, py + 26), fill=_rgb("#e0525e"), outline=ink, width=6)
            draw.text((px, py - 52), label, fill=ink, font=_font(28, mono=True), anchor="mm")
        _draw_standing_character(
            draw,
            width * 0.20,
            floor_y,
            scale=1.12,
            head_id=beat.character_head,
            body_id="body-point",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "chart":
        _ink_rect(draw, (640, 140, 1780, floor_y - 36), paper, ink, width=8, radius=22)
        origin = (760, floor_y - 120)
        _ink_line(draw, (origin[0], 240), origin, ink, width=7, seed=seed + 10)
        _ink_line(draw, origin, (1690, origin[1]), ink, width=7, seed=seed + 11)
        bars = [0.28, 0.44, 0.62, 0.85, 0.96]
        for idx, frac in enumerate(bars):
            bx0 = 830 + idx * 165
            bh = int(430 * frac)
            by0 = origin[1] - bh
            col = _rgb(style.accent_for(idx))
            draw.rectangle((bx0, by0, bx0 + 110, origin[1]), fill=col, outline=ink, width=6)
        if beat.counter_value:
            draw.text((1210, 210), beat.counter_value, fill=ink, font=_font(64), anchor="mm")
        _draw_standing_character(
            draw,
            width * 0.21,
            floor_y,
            scale=1.15,
            head_id=beat.character_head,
            body_id="body-point",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "counter":
        _ink_rect(draw, (640, 210, 1740, 690), paper, ink, width=9, radius=28)
        _ink_rect(draw, (675, 245, 1705, 655), paper, accent, width=5, radius=20)
        val = beat.counter_value or "100%"
        lbl = beat.counter_label or beat.chapter_title[:36]
        draw.text((1190, 415), val, fill=ink, font=_font(152), anchor="mm")
        draw.text((1190, 575), lbl, fill=ink, font=_font(42), anchor="mm")
        _draw_standing_character(
            draw,
            width * 0.21,
            floor_y,
            scale=1.16,
            head_id=beat.character_head,
            body_id="body-point",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "icon_grid":
        icons = beat.icon_grid or ("prop-bulb", "prop-brain", "prop-clock", "prop-check")
        cols = 2
        card_w, card_h = 440, 275
        start_x, start_y = 700, 185
        for idx, icon_id in enumerate(icons[:4]):
            r_idx, c_idx = divmod(idx, cols)
            x0 = start_x + c_idx * (card_w + 56)
            y0 = start_y + r_idx * (card_h + 48)
            _ink_rect(draw, (x0, y0, x0 + card_w, y0 + card_h), paper, ink, width=7, radius=20)
            _draw_icon(draw, icon_id, x0 + card_w / 2, y0 + card_h * 0.44, 145, _rgb(style.accent_for(idx)), ink)
            tag = icon_id.removeprefix("prop-").upper()
            draw.text((x0 + card_w / 2, y0 + card_h - 42), tag, fill=ink, font=_font(30, mono=True), anchor="mm")
        _draw_standing_character(
            draw,
            width * 0.22,
            floor_y,
            scale=1.16,
            head_id=beat.character_head,
            body_id="body-present",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "numbered_list":
        items = beat.list_items or (beat.chapter_title, "Key evidence", "Takeaway")
        for idx, item in enumerate(items[:4]):
            y0 = 165 + idx * 165
            _ink_rect(draw, (660, y0, 1780, y0 + 132), paper, ink, width=7, radius=18)
            draw.ellipse((695, y0 + 24, 779, y0 + 108), fill=_rgb(style.accent_for(idx)), outline=ink, width=6)
            draw.text((737, y0 + 66), str(idx + 1), fill=ink, font=_font(44), anchor="mm")
            draw.text((815, y0 + 66), item[:38], fill=ink, font=_font(38), anchor="lm")
        _draw_standing_character(
            draw,
            width * 0.21,
            floor_y,
            scale=1.15,
            head_id=beat.character_head,
            body_id="body-present",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "versus":
        left_bg = _rgb(style.background_for(beat.index))
        right_bg = _rgb(style.background_for(beat.index + 2))
        draw.rectangle((0, 0, width // 2, height), fill=left_bg)
        draw.rectangle((width // 2, 0, width, height), fill=right_bg)
        _ink_line(draw, (width // 2, 0), (width // 2, height), ink, width=10, seed=seed + 21)
        draw.ellipse(
            (width // 2 - 78, height // 2 - 78, width // 2 + 78, height // 2 + 78),
            fill=_rgb(style.stamp_background),
            outline=ink,
            width=8,
        )
        draw.text((width // 2, height // 2), "VS", fill=ink, font=_font(58), anchor="mm")
        _ink_rect(draw, (110, 210, width // 2 - 110, 410), paper, ink, width=7, radius=18)
        _ink_rect(draw, (width // 2 + 110, 210, width - 110, 410), paper, ink, width=7, radius=18)
        draw.text((width * 0.25, 310), (beat.versus_left or "Option A")[:26], fill=ink, font=_font(44), anchor="mm")
        draw.text((width * 0.75, 310), (beat.versus_right or "Option B")[:26], fill=ink, font=_font(44), anchor="mm")
        _draw_standing_character(
            draw,
            width * 0.25,
            height - 140,
            scale=0.95,
            head_id=beat.character_head,
            body_id="body-shrug",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )
        _draw_standing_character(
            draw,
            width * 0.75,
            height - 140,
            scale=0.95,
            head_id="head-thinking",
            body_id="body-armscrossed",
            shirt_fill=accent,
            ink=ink,
            glasses=glasses,
        )

    elif kind == "polaroid":
        # Polaroid snapshot frame ending with tape strips & handwritten note
        px0, py0, px1, py1 = 440, 100, 1480, 960
        _ink_rect(draw, (px0, py0, px1, py1), (255, 255, 255), ink, width=9, radius=12)
        _ink_rect(
            draw,
            (px0 + 48, py0 + 48, px1 - 48, py1 - 190),
            _rgb(style.background_for(beat.index + 1)),
            ink,
            width=6,
            radius=6,
        )
        # Masking tape corners
        _ink_rect(draw, (px0 - 28, py0 + 18, px0 + 130, py0 + 78), _rgb(style.stamp_background), ink, width=5, radius=4)
        _ink_rect(draw, (px1 - 130, py0 + 18, px1 + 28, py0 + 78), _rgb(style.stamp_background), ink, width=5, radius=4)
        _draw_standing_character(
            draw,
            width * 0.50,
            py1 - 210,
            scale=1.08,
            head_id="head-happy",
            body_id="body-wave",
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )
        closing = beat.chapter_title[:42]
        draw.text((width / 2, py1 - 96), closing, fill=ink, font=_font(50), anchor="mm")

    else:
        # "wide" default establishing shot
        _draw_standing_character(
            draw,
            width * 0.36,
            floor_y,
            scale=1.22,
            head_id=beat.character_head,
            body_id=beat.character_body,
            shirt_fill=shirt,
            ink=ink,
            glasses=glasses,
        )
        # Thought/callout board on right with concise beat visual
        _ink_rect(draw, (960, 200, 1740, 680), paper, ink, width=7, radius=28)
        icon_id = beat.icon_grid[0] if beat.icon_grid else "prop-bulb"
        _draw_icon(draw, icon_id, 1350, 390, 210, accent, ink)
        label = (beat.cues[0].label if beat.cues else beat.chapter_title)[:32]
        draw.text((1350, 585), label, fill=ink, font=_font(44), anchor="mm")

    _draw_overlays(draw, beat, style, width, height)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def build_beat_svg_fragment(beat: ExplainerBeat, style: StyleProfile, sheet: CharacterSheet) -> str:
    """Build a sanitized, character-locked SVG fragment for ``beat`` using the bundled doodle kit.

    The returned fragment passes both ``compose_scene()`` and ``check_fragment(fragment, sheet)``.
    """
    bg = beat.background_color
    floor = style.floor_for(bg)
    ink = sheet.stroke
    accent = beat.accent_color
    head = beat.character_head if beat.character_head in sheet.heads else sheet.heads[0]
    body = beat.character_body if beat.character_body in sheet.bodies else (sheet.bodies[0] if sheet.bodies else "")
    shirt = beat.character_shirt_fill if beat.character_shirt_fill in sheet.shirt_fills else sheet.shirt_fills[0]

    parts: list[str] = [
        f'<rect width="1920" height="1080" fill="{bg}"/>',
        f'<rect y="880" width="1920" height="200" fill="{floor}"/>',
        f'<path d="M0 880 H1920" stroke="{ink}" stroke-width="6"/>',
    ]

    inner: list[str] = []
    if beat.shot_kind == "closeup":
        inner.append(
            f'<g transform="translate(960 440) scale(2.6)">'
            f'<path d="M-125 270 Q-120 75 0 55 Q120 75 125 270 Z" fill="{shirt}" stroke="{ink}" stroke-width="2.6"/>'
            f'<use href="#{head}"/></g>'
        )
    elif beat.shot_kind == "title_card":
        title_esc = escape(beat.chapter_title[:36])
        inner.append(
            f'<rect x="140" y="160" width="1640" height="640" '
            f'fill="{style.paper_color}" stroke="{ink}" stroke-width="7"/>'
            f'<text x="960" y="470" font-family={quoteattr(style.title_font)} font-size="78" '
            f'text-anchor="middle" fill="{ink}">{title_esc}</text>'
            f'<path d="M520 530 H1400" stroke="{accent}" stroke-width="10" stroke-linecap="round"/>'
        )
    else:
        if body:
            inner.append(f'<use href="#{body}" x="580" y="590"/>')
        inner.append(f'<use href="#{head}" x="580" y="528"/>')
        if beat.shot_kind == "icon_grid":
            icons = beat.icon_grid or ("prop-bulb", "prop-brain", "prop-clock", "prop-check")
            allowed_props = set(sheet.props) if sheet.props is not None else None
            coords = ((1160, 320), (1500, 320), (1160, 620), (1500, 620))
            for icon_id, (ix, iy) in zip(icons[:4], coords, strict=False):
                if allowed_props is None or icon_id in allowed_props:
                    inner.append(f'<use href="#{icon_id}" transform="translate({ix} {iy}) scale(1.2)"/>')
        elif beat.shot_kind == "counter" and beat.counter_value:
            val_esc = escape(beat.counter_value[:24])
            inner.append(
                f'<rect x="960" y="250" width="720" height="420" '
                f'fill="{style.paper_color}" stroke="{ink}" stroke-width="7"/>'
                f'<text x="1320" y="490" font-family={quoteattr(style.title_font)} font-size="112" '
                f'text-anchor="middle" fill="{ink}">{val_esc}</text>'
            )
        elif beat.icon_grid:
            icon_id = beat.icon_grid[0]
            if sheet.props is None or icon_id in sheet.props:
                inner.append(f'<use href="#{icon_id}" transform="translate(1320 430) scale(1.6)"/>')

    if beat.year_stamp:
        yr = escape(beat.year_stamp)
        inner.append(
            f'<rect x="1580" y="64" width="260" height="96" '
            f'fill="{style.stamp_background}" stroke="{ink}" stroke-width="6"/>'
            f'<text x="1710" y="130" font-family={quoteattr(style.stamp_font)} font-size="56" '
            f'text-anchor="middle" fill="{ink}">{yr}</text>'
        )

    parts.append(f'<g filter="url(#ink)">{"".join(inner)}</g>')
    fragment = "".join(parts)
    # Structural verification ensures every generated fragment obeys the sanitizer and character lock.
    compose_scene(fragment, canvas=style.canvas)
    report = check_fragment(fragment, sheet)
    if not report.passed:
        raise ValueError(f"generated SVG fragment failed character lock: {report.violations[0]}")
    return fragment


def render_contact_sheet(
    beats: Sequence[ExplainerBeat],
    beat_images: Mapping[str, Path],
    out_png: Path,
    *,
    columns: int = 4,
    thumb_size: tuple[int, int] = (480, 270),
    manifest_path: Path | None = None,
) -> dict:
    """Render a labeled mid-frame contact sheet PNG and JSON manifest before the full render."""
    if not beats:
        raise ValueError("at least one beat is required for a contact sheet")
    cols = max(1, min(columns, len(beats)))
    rows = math.ceil(len(beats) / cols)
    tw, th = thumb_size
    pad = 24
    label_h = 68
    header_h = 72
    sheet_w = pad + cols * (tw + pad)
    sheet_h = header_h + pad + rows * (th + label_h + pad)

    canvas = Image.new("RGB", (sheet_w, sheet_h), (244, 241, 234))
    draw = ImageDraw.Draw(canvas)
    ink = (29, 29, 29)
    draw.rectangle((0, 0, sheet_w, header_h), fill=(29, 29, 29))
    draw.text(
        (pad, header_h // 2),
        f"CONTACT SHEET · {len(beats)} SHOTS · MID-FRAME PREVIEW",
        fill=(244, 241, 234),
        font=_font(28, mono=True),
        anchor="lm",
    )

    entries: list[dict] = []
    title_fnt = _font(20, mono=True)
    sub_fnt = _font(17)

    for idx, beat in enumerate(beats):
        img_path = beat_images.get(beat.beat_id)
        if img_path is None or not Path(img_path).is_file():
            raise FileNotFoundError(f"missing rendered image for beat {beat.beat_id}")
        r_idx, c_idx = divmod(idx, cols)
        x0 = pad + c_idx * (tw + pad)
        y0 = header_h + pad + r_idx * (th + label_h + pad)
        with Image.open(img_path) as src:
            thumb = src.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        canvas.paste(thumb, (x0, y0))
        draw.rectangle((x0, y0, x0 + tw, y0 + th + label_h), outline=ink, width=3)
        draw.rectangle((x0, y0 + th, x0 + tw, y0 + th + label_h), fill=(255, 255, 255), outline=ink, width=2)
        cues_str = ",".join(c.at for c in beat.cues[:2]) or "-"
        top_line = f"{beat.beat_id} · {beat.shot_kind} · {beat.duration_ms / 1000:.1f}s · {beat.motion}"
        bot_line = f"ch:{beat.chapter_id} · cues:{cues_str}"
        draw.text((x0 + 10, y0 + th + 20), top_line[:44], fill=ink, font=title_fnt, anchor="lm")
        draw.text((x0 + 10, y0 + th + 48), bot_line[:46], fill=(70, 70, 70), font=sub_fnt, anchor="lm")
        entries.append(
            {
                "beat_id": beat.beat_id,
                "chapter_id": beat.chapter_id,
                "shot_kind": beat.shot_kind,
                "motion": beat.motion,
                "start_ms": beat.start_ms,
                "duration_ms": beat.duration_ms,
                "mid_frame": beat.frames // 2,
                "cues": [c.model_dump(mode="json") for c in beat.cues],
                "source_image": str(img_path),
                "cell": {"row": r_idx, "col": c_idx, "x": x0, "y": y0, "width": tw, "height": th},
            }
        )

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG")
    manifest = {
        "schema_version": "contact-sheet/1",
        "path": str(out_png),
        "width": sheet_w,
        "height": sheet_h,
        "columns": cols,
        "rows": rows,
        "shot_count": len(entries),
        "shots": entries,
    }
    if manifest_path is not None:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest
