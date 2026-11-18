"""Compose quote text onto a generated background image."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from . import fonts
from .styles.base import StylePack
from .templates.base import TextTemplate

ASPECTS = {
    "4:5": (1080, 1350),
    "1:1": (1080, 1080),
    "9:16": (1080, 1920),
}


@dataclass
class ComposeInput:
    background: Image.Image
    style: StylePack
    template: TextTemplate
    headline: str
    subtitle: str | None = None
    kicker: str | None = None  # small label rendered above headline (editorial)
    handle: str | None = None  # IG handle/watermark rendered near the bottom edge


def parse_aspect(aspect: str) -> tuple[int, int]:
    if aspect not in ASPECTS:
        raise ValueError(f"Unknown aspect '{aspect}'. Use one of {list(ASPECTS)}")
    return ASPECTS[aspect]


def _wrap_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: int,
) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _gradient_alphas(h: int, band: str, peak: int) -> list[int]:
    """Per-row alpha values for the overlay, smoothly faded."""
    if band == "full":
        return [peak] * h
    if band == "vignette":
        # Subtle darken at top + bottom 30%, light in the middle.
        out = [0] * h
        fade_zone = int(h * 0.30)
        for y in range(fade_zone):
            t = 1.0 - (y / fade_zone)
            out[y] = int(peak * t * t)  # ease-out
            out[h - 1 - y] = int(peak * t * t)
        return out
    if band == "top":
        # Full alpha at y=0, smooth fade to 0 at y ≈ 50% of image.
        out = [0] * h
        fade_end = int(h * 0.50)
        for y in range(fade_end):
            t = 1.0 - (y / fade_end)
            out[y] = int(peak * t * t)
        return out
    if band == "bottom":
        out = [0] * h
        fade_start = int(h * 0.50)
        fade_len = h - fade_start
        for i in range(fade_len):
            t = i / fade_len
            out[fade_start + i] = int(peak * t * t)
        return out
    return [0] * h


def _draw_band(img: Image.Image, template: TextTemplate) -> None:
    if template.overlay_band == "none" or template.overlay_alpha <= 0:
        return
    w, h = img.size
    alphas = _gradient_alphas(h, template.overlay_band, template.overlay_alpha)
    # Build a 1-px-wide column of varying alpha, scale to width — fast + smooth.
    column = Image.new("RGBA", (1, h))
    cpx = column.load()
    for y in range(h):
        cpx[0, y] = (0, 0, 0, alphas[y])
    overlay = column.resize((w, h), Image.BILINEAR)
    img.alpha_composite(overlay)


def _draw_text_with_shadow(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font,
    fill: str,
    shadow: str,
) -> None:
    if shadow:
        x, y = xy
        for dx, dy in ((2, 2), (2, -2), (-2, 2), (-2, -2), (0, 3)):
            draw.text((x + dx, y + dy), text, font=font, fill=shadow)
    draw.text(xy, text, font=font, fill=fill)


def _measure_kicker_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    tracking_px: int,
) -> int:
    """Width of a letter-spaced string (per-glyph layout)."""
    total = 0
    for i, ch in enumerate(text):
        bbox = draw.textbbox((0, 0), ch, font=font)
        total += bbox[2] - bbox[0]
        if i < len(text) - 1:
            total += tracking_px
    return total


def _draw_kicker(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font,
    fill: str,
    shadow: str,
    tracking_px: int,
) -> None:
    """Draw kicker text with manual letter-spacing for editorial feel."""
    x, y = xy
    for ch in text:
        _draw_text_with_shadow(draw, (x, y), ch, font, fill, shadow)
        bbox = draw.textbbox((0, 0), ch, font=font)
        x += (bbox[2] - bbox[0]) + tracking_px


def _normalize_handle(handle: str) -> str:
    """Ensure handle reads as '@username'."""
    h = handle.strip()
    if not h:
        return h
    return h if h.startswith("@") else f"@{h}"


def _draw_handle(
    img: Image.Image,
    handle: str,
    tpl: TextTemplate,
) -> None:
    """Render handle as a semi-transparent watermark near the chosen edge."""
    w, h = img.size
    size = max(14, int(w * tpl.handle_size_ratio))
    font = fonts.load("regular", size)
    tracking_px = int(size * tpl.handle_letter_spacing_em)
    text = _normalize_handle(handle)

    # Render to its own RGBA layer so we get true alpha compositing — neither
    # text_color hex strings nor the shadow path support alpha cleanly.
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    layer_draw = ImageDraw.Draw(layer)
    text_w = _measure_kicker_width(layer_draw, text, font, tracking_px)
    bbox = layer_draw.textbbox((0, 0), "Mg", font=font)
    text_h = bbox[3] - bbox[1]
    margin = int(w * tpl.handle_margin_ratio)

    if tpl.handle_position == "bottom_center":
        x = (w - text_w) // 2
    elif tpl.handle_position == "bottom_left":
        x = margin
    else:  # bottom_right
        x = w - margin - text_w
    y = h - margin - text_h

    fill = (255, 255, 255, tpl.handle_opacity)
    shadow_rgba = (0, 0, 0, min(255, tpl.handle_opacity))
    cur = x
    for ch in text:
        # 1-px soft shadow so handle stays legible over bright image content
        for dx, dy in ((1, 1), (-1, 1), (1, -1)):
            layer_draw.text((cur + dx, y + dy), ch, font=font, fill=shadow_rgba)
        layer_draw.text((cur, y), ch, font=font, fill=fill)
        cbox = layer_draw.textbbox((0, 0), ch, font=font)
        cur += (cbox[2] - cbox[0]) + tracking_px

    img.alpha_composite(layer)


def render(spec: ComposeInput) -> Image.Image:
    img = spec.background.convert("RGBA")
    w, h = img.size
    _draw_band(img, spec.template)

    draw = ImageDraw.Draw(img)
    margin = int(w * spec.template.margin_ratio)
    max_text_width = w - 2 * margin
    tpl = spec.template

    headline_size = max(24, int(w * tpl.headline_size_ratio))
    headline_font = fonts.load(tpl.headline_weight, headline_size)
    headline_lines = _wrap_to_width(draw, spec.headline, headline_font, max_text_width)

    sub_lines: list[str] = []
    subtitle_font = None
    subtitle_size = 0
    if spec.subtitle:
        subtitle_size = max(18, int(w * tpl.subtitle_size_ratio))
        subtitle_font = fonts.load(tpl.subtitle_weight, subtitle_size)
        sub_lines = _wrap_to_width(draw, spec.subtitle, subtitle_font, max_text_width)

    # Kicker (editorial label above headline) — opt-in via template + kicker text.
    kicker_text = (
        spec.kicker.strip().upper() if (spec.kicker and tpl.kicker_size_ratio > 0) else None
    )
    kicker_font = None
    kicker_size = 0
    kicker_tracking_px = 0
    kicker_h = 0
    rule_width = 0
    rule_gap = 0
    if kicker_text:
        kicker_size = max(14, int(w * tpl.kicker_size_ratio))
        kicker_font = fonts.load("bold", kicker_size)
        kicker_tracking_px = int(kicker_size * tpl.kicker_letter_spacing_em)
        kicker_bbox = draw.textbbox((0, 0), "Mg", font=kicker_font)
        kicker_h = kicker_bbox[3] - kicker_bbox[1]
        if tpl.accent_rule_width_ratio > 0:
            rule_width = int(w * tpl.accent_rule_width_ratio)
            rule_gap = int(kicker_size * 0.9)

    line_h = int(headline_size * tpl.line_spacing)
    sub_line_h = int(subtitle_size * tpl.line_spacing) if subtitle_font else 0
    total_h = line_h * len(headline_lines)
    if sub_lines:
        total_h += int(headline_size * 0.5) + sub_line_h * len(sub_lines)
    if kicker_text:
        total_h += kicker_h + rule_gap + tpl.accent_rule_height_px + int(headline_size * 0.6)

    if tpl.headline_anchor == "top":
        y = margin
    elif tpl.headline_anchor == "center":
        y = (h - total_h) // 2
    else:  # bottom
        y = h - margin - total_h

    fill = spec.style.text_color
    shadow = spec.style.text_shadow

    if kicker_text and kicker_font:
        kicker_w = _measure_kicker_width(draw, kicker_text, kicker_font, kicker_tracking_px)
        if tpl.headline_anchor == "center":
            kx = (w - kicker_w) // 2
        else:
            kx = margin
        _draw_kicker(draw, (kx, y), kicker_text, kicker_font, fill, shadow, kicker_tracking_px)
        y += kicker_h + rule_gap
        if rule_width > 0:
            if tpl.headline_anchor == "center":
                rx0 = (w - rule_width) // 2
            else:
                rx0 = margin
            draw.rectangle(
                [rx0, y, rx0 + rule_width, y + tpl.accent_rule_height_px],
                fill=fill,
            )
            y += tpl.accent_rule_height_px
        y += int(headline_size * 0.6)

    for line in headline_lines:
        bbox = draw.textbbox((0, 0), line, font=headline_font)
        line_w = bbox[2] - bbox[0]
        if tpl.headline_anchor == "center":
            x = (w - line_w) // 2
        else:
            x = margin
        _draw_text_with_shadow(draw, (x, y), line, headline_font, fill, shadow)
        y += line_h

    if sub_lines and subtitle_font:
        y += int(headline_size * 0.5)
        for line in sub_lines:
            bbox = draw.textbbox((0, 0), line, font=subtitle_font)
            line_w = bbox[2] - bbox[0]
            if tpl.headline_anchor == "center":
                x = (w - line_w) // 2
            else:
                x = margin
            _draw_text_with_shadow(draw, (x, y), line, subtitle_font, fill, shadow)
            y += sub_line_h

    if spec.handle and tpl.handle_size_ratio > 0:
        _draw_handle(img, spec.handle, tpl)

    return img.convert("RGB")


def load_image_from_bytes(data: bytes) -> Image.Image:
    return Image.open(BytesIO(data))


def load_image_from_path(path: Path) -> Image.Image:
    return Image.open(path)
