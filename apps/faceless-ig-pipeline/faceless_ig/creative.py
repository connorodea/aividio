"""Deterministic, original editorial cards for Instagram's 4:5 image feed.

The bundled DejaVu fonts permit reproducible offline rendering. Text is laid out
and measured before drawing; a card that cannot fit is rejected, never clipped.
An optional background must be an image the operator is licensed to publish.
"""

from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
import unicodedata

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from .creative_plan import DEFAULT_TEMPLATE, TEMPLATE_IDS, DEFAULT_FORMAT, FORMAT_IDS

WIDTH = 1080
HEIGHT = 1350
MARGIN = 66
MAX_BYTES = 8 * 1024 * 1024
FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"


@lru_cache(maxsize=128)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    candidates = (
        FONT_DIR / name,
        Path("/usr/share/fonts/truetype/dejavu") / name,
        Path(name),
    )
    for candidate in candidates:
        try:
            return ImageFont.truetype(str(candidate), size=size)
        except OSError:
            pass
    raise RuntimeError("DejaVu fonts are missing. Keep assets/fonts beside the package.")


@lru_cache(maxsize=512)
def _supported_glyph(character: str) -> bool:
    if character == " ":
        return True
    if ord(character) > 0x2FFF or unicodedata.category(character)[0] == "C":
        return False
    for bold in (False, True):
        font = _font(24, bold)
        missing = font.getmask("\u0378")  # Unassigned code point: the font's missing-glyph box.
        actual = font.getmask(character)
        if actual.size == missing.size and bytes(actual) == bytes(missing):
            return False
    return True


def _clean(value: str, name: str, limit: int, *, upper: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    value = " ".join(value.split())
    if not value:
        raise ValueError(f"{name} cannot be blank")
    if len(value) > limit:
        raise ValueError(f"{name} exceeds {limit} characters")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{name} contains a control character")
    value = value.upper() if upper else value
    # Check the actual bundled fonts as well as the supported Unicode range.
    # Unassigned characters and unsupported scripts must not become tofu squares.
    if any(not _supported_glyph(c) for c in value):
        raise ValueError(f"{name} contains an unsupported glyph; use plain text")
    return value


def _text_width(text: str, font: ImageFont.FreeTypeFont, scale: float = 1.0) -> int:
    box = font.getbbox(text)
    return math.ceil((box[2] - box[0]) * scale)


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int, scale: float = 1.0) -> list[str] | None:
    lines: list[str] = []
    current = ""
    for word in text.split():
        if _text_width(word, font, scale) > width:
            return None
        trial = f"{current} {word}" if current else word
        if _text_width(trial, font, scale) <= width:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _draw_ink(
    canvas: Image.Image,
    text: str,
    xy: tuple[int, int],
    font: ImageFont.FreeTypeFont,
    color: tuple[int, ...] | str,
    scale: float = 1.0,
) -> list[int]:
    """Draw from the true top-left ink corner and return exact bounding box."""
    left, top, right, bottom = font.getbbox(text)
    ink_width, ink_height = right - left, bottom - top
    layer = Image.new("RGBA", (max(1, ink_width), max(1, ink_height)), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((-left, -top), text, font=font, fill=color)
    if scale != 1.0:
        layer = layer.resize((math.ceil(ink_width * scale), ink_height), Image.Resampling.LANCZOS)
    canvas.alpha_composite(layer, dest=xy)
    return [xy[0], xy[1], xy[0] + layer.width, xy[1] + layer.height]


def _abstract_background(accent: tuple[int, ...]) -> Image.Image:
    """A deliberately graphic editorial background, not a stock-photo imitation."""
    image = Image.new("RGBA", (WIDTH, HEIGHT), (11, 18, 23, 255))
    draw = ImageDraw.Draw(image)
    for y in range(HEIGHT):
        t = y / HEIGHT
        draw.line((0, y, WIDTH, y), fill=(int(14 - 9 * t), int(28 - 22 * t), int(35 - 28 * t), 255))
    for x in range(-300, WIDTH + 500, 100):
        draw.line((x, 0, x - 380, 820), fill=(32, 50, 57, 255), width=1)
    for y in range(155, 880, 90):
        draw.line((0, y, WIDTH, y + 35), fill=(32, 50, 57, 255), width=1)
    glow = Image.new("RGBA", image.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for radius in range(360, 20, -12):
        gd.ellipse((800 - radius, 330 - radius, 800 + radius, 330 + radius), fill=(*accent[:3], 1))
    image = Image.alpha_composite(image, glow)
    draw = ImageDraw.Draw(image)
    small = _font(18, True)
    panel_x, panel_y = 108, 262
    for index, (label, shift) in enumerate((("CAPTURE", 0), ("AUTOMATE", 210), ("REVIEW", 420))):
        x, y = panel_x + shift, panel_y + index * 30
        draw.rounded_rectangle((x + 7, y + 13, x + 278, y + 206), radius=20, fill=(0, 0, 0, 95))
        draw.rounded_rectangle((x, y, x + 272, y + 190), radius=18, fill=(25 + index * 3, 43 + index * 3, 51 + index * 3, 255), outline=(73, 91, 91, 255), width=2)
        draw.ellipse((x + 22, y + 25, x + 34, y + 37), fill=(*accent[:3], 255))
        _draw_ink(image, label, (x + 50, y + 23), small, "#E9EEEA")
        for row, length in enumerate((162, 195, 130)):
            draw.rounded_rectangle((x + 22, y + 75 + row * 24, x + length, y + 81 + row * 24), radius=3, fill=(77, 98, 102, 255))
    return image


def _save_card(image: Image.Image, output: Path, bounds: list[dict], regions: list[dict]) -> int:
    for element in bounds + regions:
        x0, y0, x1, y1 = element["box"]
        if x0 < 0 or y0 < 0 or x1 > WIDTH or y1 > HEIGHT or x1 <= x0 or y1 <= y0:
            raise ValueError(f"{element['role']} would clip outside the image")
    output.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(output, "JPEG", quality=94, optimize=True, subsampling=0)
    if output.stat().st_size >= MAX_BYTES:
        output.unlink()
        raise ValueError("rendered image exceeds Instagram's image size limit")
    return output.stat().st_size


def _title_layout(headline: str, highlight: str, width: int, height: int, *,
                  scale: float, green_padding: int = 0, gap: int = 24):
    for size in range(110, 61, -2):
        font = _font(size, True)
        white = _wrap(headline, font, width, scale)
        green = _wrap(highlight, font, width - 2 * green_padding, scale)
        if not white or not green:
            continue
        ink_height = max(font.getbbox(line)[3] - font.getbbox(line)[1] for line in white + green)
        step = max(math.ceil(size * .92), ink_height + 10)
        total = step * (len(white) + len(green)) + gap + 2 * green_padding
        if total <= height and len(white) + len(green) <= 9:
            return font, white, green, step, total
    raise ValueError("headline and highlight do not fit; shorten the copy")


def _render_alternative(image: Image.Image, *, headline: str, highlight: str,
                        brand: str, category: str, output: Path, disclosure: str | None,
                        source_label: str | None, accent: str, background_kind: str,
                        template_id: str) -> dict[str, Any]:
    """Two layouts of the same supplied copy; no generated claims or labels."""
    split = template_id == "split"
    if split:
        source_image = image
        image = Image.new("RGBA", (WIDTH, HEIGHT), "#0A1115")
    else:
        image = Image.alpha_composite(image, Image.new("RGBA", image.size, (2, 7, 10, 220)))
    bounds: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []
    draw = ImageDraw.Draw(image)

    def ink(role, text, x, y, font, color, scale=1.0):
        bounds.append({"role": role, "text": text, "font_size": font.size,
                       "box": _draw_ink(image, text, (x, y), font, color, scale)})

    def region(role, box):
        regions.append({"role": role, "box": list(box)})

    if not split:
        frame = (40, 40, WIDTH - 40, HEIGHT - 30)
        draw.rectangle(frame, outline="#52625B", width=2)
        draw.line((40, 40, 170, 40), fill=accent, width=6)
        draw.line((WIDTH - 170, HEIGHT - 30, WIDTH - 40, HEIGHT - 30), fill=accent, width=6)
        region("frame", frame)
    brand_font = _font(27, True)
    while _text_width(brand, brand_font) > 870 and brand_font.size > 20:
        brand_font = _font(brand_font.size - 1, True)
    brand_x = MARGIN + 24 if split else (WIDTH - _text_width(brand, brand_font)) // 2
    if split:
        draw.rectangle((MARGIN, 57, MARGIN + 8, 90), fill=accent)
    ink("brand", brand, brand_x, 60, brand_font, "white")
    graphic_label = "EDITORIAL GRAPHIC" if background_kind == "editorial_graphic" else "ILLUSTRATIVE IMAGE"
    label_font = _font(18)
    label_x = (WIDTH - MARGIN - _text_width(graphic_label, label_font) if split
               else (WIDTH - _text_width(graphic_label, label_font)) // 2)
    ink("image_label", graphic_label, label_x, 105, label_font, "#C2CDCA")

    disclosure_box = None
    if disclosure:
        disclosure_font = _font(27, True)
        lines = _wrap(disclosure, disclosure_font, WIDTH - 2 * MARGIN - 36)
        if lines is None or len(lines) > 3:
            raise ValueError("disclosure cannot fit in its visible banner")
        disclosure_box = [MARGIN, 142, WIDTH - MARGIN, 164 + 34 * len(lines)]
        draw.rounded_rectangle(tuple(disclosure_box), radius=7, fill="#F8F9F5")
        region("disclosure_banner", disclosure_box)
        for index, line in enumerate(lines):
            ink("disclosure", line, MARGIN + 18, 154 + 34 * index, disclosure_font, "#101414")

    if split:
        photo_top = disclosure_box[3] + 24 if disclosure_box else 150
        photo_box = [MARGIN, photo_top, WIDTH - MARGIN, 550]
        panel = ImageOps.fit(source_image, (photo_box[2] - photo_box[0], photo_box[3] - photo_box[1]),
                             Image.Resampling.LANCZOS, centering=(.5, .2))
        image.alpha_composite(panel, (photo_box[0], photo_box[1]))
        draw = ImageDraw.Draw(image)
        draw.line((MARGIN, 550, WIDTH - MARGIN, 550), fill=accent, width=4)
        region("image_panel", photo_box)
        scale, width, text_top, available = .76, WIDTH - 2 * MARGIN, 636, 590
        font, white, green, step, block_height = _title_layout(
            headline, highlight, width, available, scale=scale, green_padding=16, gap=18)
        category_font = _font(24, True)
        if _text_width(category, category_font) > width - 24:
            raise ValueError("category does not fit")
        draw.rectangle((MARGIN, 583, MARGIN + 7, 610), fill=accent)
        ink("category", category, MARGIN + 24, 585, category_font, "white")
        y = text_top
        for line in white:
            ink("headline", line, MARGIN, y, font, "white", scale)
            y += step
        y += 18
        highlight_box = [MARGIN, y, WIDTH - MARGIN, y + step * len(green) + 32]
        draw.rectangle(tuple(highlight_box), fill=accent)
        region("highlight_panel", highlight_box)
        for index, line in enumerate(green):
            ink("highlight", line, MARGIN + 16, y + 16 + index * step, font, "#081015", scale)
    else:
        scale, width = .82, WIDTH - 208
        font, white, green, step, block_height = _title_layout(
            headline, highlight, width, 774, scale=scale, gap=28)
        text_top = 390 + (804 - block_height) // 2
        category_font = _font(24, True)
        if _text_width(category, category_font) > width:
            raise ValueError("category does not fit")
        ink("category", category, (WIDTH - _text_width(category, category_font)) // 2,
            text_top - 68, category_font, accent)
        y = text_top
        for line in white:
            ink("headline", line, (WIDTH - _text_width(line, font, scale)) // 2, y, font, "white", scale)
            y += step
        draw.line((WIDTH // 2 - 48, y + 4, WIDTH // 2 + 48, y + 4), fill=accent, width=3)
        y += 28
        for line in green:
            ink("highlight", line, (WIDTH - _text_width(line, font, scale)) // 2, y, font, accent, scale)
            y += step
    region("title_area", [MARGIN if split else 104, text_top,
                           WIDTH - (MARGIN if split else 104), text_top + block_height])
    draw.line((MARGIN, 1247, WIDTH - MARGIN, 1247), fill="#43534C", width=2)
    footer = source_label or "ORIGINAL EDITORIAL • SAVE FOR LATER"
    footer_font = _font(20)
    footer_lines = _wrap(footer, footer_font, WIDTH - 2 * MARGIN)
    if footer_lines is None or len(footer_lines) > 2:
        raise ValueError("source label does not fit in two footer lines")
    for index, line in enumerate(footer_lines):
        ink("source", line, MARGIN, 1270 + 25 * index, footer_font, "#C2CDCA")
    byte_count = _save_card(image, output, bounds, regions)
    return {"width": WIDTH, "height": HEIGHT, "format": "JPEG", "mode": "RGB",
            "bytes": byte_count, "background_kind": background_kind, "template_id": template_id,
            "headline_font_size": font.size, "headline_horizontal_scale": scale,
            "headline_lines": white, "highlight_lines": green,
            "disclosure": disclosure, "disclosure_box": disclosure_box,
            "elements": bounds, "regions": regions}


def render_card(
    headline: str,
    highlight: str,
    brand: str,
    category: str,
    output: Path,
    background: Path | None = None,
    disclosure: str | None = None,
    source_label: str | None = None,
    accent: str = "#C7F24B",
    template_id: str = DEFAULT_TEMPLATE,
    format_id: str = DEFAULT_FORMAT,
    takeaway: str | None = None,
) -> dict[str, Any]:
    """Render a feed-ready image, returning text bounds for audit and QA.

    ``highlight`` is appended as a separate final phrase; it should not repeat
    the headline. JPEG output is written only after layout succeeds. Stock/photo
    rights and content accuracy must be checked by the caller before publishing.
    ``template_id`` changes layout only; omitted values retain the original style.
    """
    if template_id not in TEMPLATE_IDS:
        raise ValueError(f"template_id must be one of: {', '.join(TEMPLATE_IDS)}")
    if format_id not in FORMAT_IDS:
        raise ValueError(f"format_id must be one of: {', '.join(FORMAT_IDS)}")
    if format_id == "takeaway":
        # This public sentence was checked with the caption and source before
        # reaching the renderer. The title is an editorial label, not a claim.
        if takeaway is None:
            raise ValueError("takeaway format requires verified takeaway text")
        headline = "THE PRACTICAL TAKEAWAY"
        highlight = _clean(takeaway, "takeaway", 110, upper=True)
    headline = _clean(headline, "headline", 240, upper=True)
    highlight = _clean(highlight, "highlight", 110 if format_id == "takeaway" else 65, upper=True)
    brand = _clean(brand, "brand", 42, upper=True)
    category = _clean(category, "category", 32, upper=True)
    if disclosure is not None:
        disclosure = _clean(disclosure, "disclosure", 120)
    if source_label is not None:
        source_label = _clean(source_label, "source_label", 180)
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", accent):
        raise ValueError("accent must be a six-digit hex color")
    accent_rgb = ImageColor.getrgb(accent)
    # WCAG luminance contrast against the dark background: saturated blue can
    # have a large RGB sum yet still be unreadable. Require 4.5:1 for small type.
    channels = [c / 255 for c in accent_rgb]
    linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
    luminance = sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))
    if (luminance + .05) / .075 < 4.5:
        raise ValueError("accent must be bright enough to read on black")
    output = Path(output)
    if output.suffix.lower() not in {".jpg", ".jpeg"}:
        raise ValueError("output must have a .jpg or .jpeg extension")

    if background is None:
        image = _abstract_background(accent_rgb)
        background_kind = "editorial_graphic"
    else:
        with Image.open(background) as supplied:
            if supplied.width * supplied.height > 60_000_000:
                raise ValueError("background exceeds 60 million pixels")
            oriented = ImageOps.exif_transpose(supplied)
            image = ImageOps.fit(oriented.convert("RGBA"), (WIDTH, HEIGHT), Image.Resampling.LANCZOS, centering=(0.5, 0.3))
        background_kind = "provided_image"

    if template_id != DEFAULT_TEMPLATE:
        result = _render_alternative(image, headline=headline, highlight=highlight,
            brand=brand, category=category, output=output, disclosure=disclosure,
            source_label=source_label, accent=accent, background_kind=background_kind,
            template_id=template_id)
        result["format_id"] = format_id
        return result

    # Broad black fades preserve legibility on any licensed background.
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for y in range(HEIGHT):
        top_alpha = round(175 * max(0.0, 1 - y / 230))
        t = max(0.0, min(1.0, (y - 400) / 410))
        bottom_alpha = round(252 * t)
        od.line((0, y, WIDTH, y), fill=(0, 0, 0, max(top_alpha, bottom_alpha)))
    image = Image.alpha_composite(image, overlay)
    draw = ImageDraw.Draw(image)
    bounds: list[dict[str, Any]] = []

    brand_font = _font(27, True)
    while _text_width(brand, brand_font) > 735 and brand_font.size > 20:
        brand_font = _font(brand_font.size - 1, True)
    draw.rounded_rectangle((MARGIN, 57, MARGIN + 9, 91), radius=4, fill=accent)
    bounds.append({"role": "brand", "text": brand, "box": _draw_ink(image, brand, (MARGIN + 24, 60), brand_font, "white")})

    # This descriptor is part of the generated artwork, not a source claim.
    graphic_label = "EDITORIAL GRAPHIC" if background is None else "ILLUSTRATIVE IMAGE"
    label_font = _font(14)
    bounds.append({"role": "image_label", "text": graphic_label, "box": _draw_ink(image, graphic_label, (WIDTH - MARGIN - _text_width(graphic_label, label_font), 103), label_font, "#B2C0C2")})

    disclosure_box = None
    if disclosure:
        disclosure_font = _font(27, True)
        disclosure_lines = _wrap(disclosure, disclosure_font, WIDTH - 2 * MARGIN - 36)
        if disclosure_lines is None or len(disclosure_lines) > 3:
            raise ValueError("disclosure cannot fit in its visible banner")
        height = 22 + 34 * len(disclosure_lines)
        disclosure_box = [MARGIN, 142, WIDTH - MARGIN, 142 + height]
        draw.rounded_rectangle(tuple(disclosure_box), radius=7, fill=(248, 249, 245, 255))
        for index, line in enumerate(disclosure_lines):
            bounds.append({"role": "disclosure", "text": line, "box": _draw_ink(image, line, (MARGIN + 18, 154 + 34 * index), disclosure_font, "#101414")})

    available_width = WIDTH - 2 * MARGIN
    headline_scale = 0.72
    selected = None
    for size in range(112, 61, -2):
        font = _font(size, True)
        white_lines = _wrap(headline, font, available_width, headline_scale)
        green_lines = _wrap(highlight, font, available_width, headline_scale)
        if white_lines is None or green_lines is None:
            continue
        line_height = math.ceil(size * 0.88)
        block_height = line_height * (len(white_lines) + len(green_lines))
        if block_height <= 610 and len(white_lines) + len(green_lines) <= 8:
            selected = (font, white_lines, green_lines, line_height, block_height)
            break
    if selected is None:
        raise ValueError("headline and highlight do not fit; shorten the copy")
    font, white_lines, green_lines, line_height, block_height = selected
    text_top = 1220 - block_height
    category_font = _font(25, True)
    category_width = _text_width(category, category_font)
    if category_width > available_width - 26:
        raise ValueError("category does not fit")
    category_top = text_top - 68
    draw.rectangle((MARGIN, category_top, MARGIN + category_width + 24, category_top + 43), fill="white")
    bounds.append({"role": "category", "text": category, "box": _draw_ink(image, category, (MARGIN + 12, category_top + 10), category_font, "#050909")})
    y = text_top
    for role, lines, color in (("headline", white_lines, "white"), ("highlight", green_lines, accent)):
        for line in lines:
            box = _draw_ink(image, line, (MARGIN, y), font, color, headline_scale)
            bounds.append({"role": role, "text": line, "box": box})
            y += line_height

    draw.line((MARGIN, 1260, WIDTH - MARGIN, 1260), fill="#33403D", width=2)
    footer = source_label or "ORIGINAL EDITORIAL • SAVE FOR LATER"
    footer_font = _font(20)
    footer_lines = _wrap(footer, footer_font, available_width)
    if footer_lines is None or len(footer_lines) > 2:
        raise ValueError("source label does not fit in two footer lines")
    for index, line in enumerate(footer_lines):
        bounds.append({"role": "source", "text": line, "box": _draw_ink(image, line, (MARGIN, 1280 + 25 * index), footer_font, "#A7B4B1")})

    byte_count = _save_card(image, output, bounds, [])
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "format": "JPEG",
        "mode": "RGB",
        "bytes": byte_count,
        "template_id": template_id,
        "format_id": format_id,
        "background_kind": background_kind,
        "headline_font_size": font.size,
        "headline_horizontal_scale": headline_scale,
        "headline_lines": white_lines,
        "highlight_lines": green_lines,
        "disclosure": disclosure,
        "disclosure_box": disclosure_box,
        "elements": bounds,
    }
