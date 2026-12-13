"""Animated kinetic-text motion-graphics scene pack (`template="kinetic_text"`, VS-10-009).

Provides five declarative animated typography layouts:
  - ``headline``     hero headline + subtitle + animated accent bar & optional badge
  - ``lower_third``  broadcast lower-third banner with slide-in accent rail
  - ``bullets``      headline + staggered animated bullet/step reveals
  - ``stat_callout`` large animated metric/counter callout + trend badge + caption
  - ``quote``        editorial pull-quote card with animated quote glyph and attribution

Compiles to both:
  1. A sandbox-safe HTML5 Canvas/JS document (`window.__vsSeek`) for `video_studio.graphics.render`.
  2. Deterministic Pillow RGB frames for our native Pillow + FFmpeg renderer (zero external fonts or
     third-party assets; uses bundled `DejaVuSans-Bold.ttf`).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec
from video_studio.render import FONT_PATH

LAYOUTS: tuple[str, ...] = ("headline", "lower_third", "bullets", "stat_callout", "quote")
EASINGS: tuple[str, ...] = ("ease_out", "ease_in_out", "spring", "linear")

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_DURATION_S = 4.0

MAX_TITLE_CHARS = 140
MAX_SUBTITLE_CHARS = 220
MAX_LINES = 8
MAX_LINE_CHARS = 160
MAX_BADGE_CHARS = 48

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PALETTE_KEYS = frozenset({"bg", "surface", "fg", "accent", "accent2", "muted"})
_ALLOWED_PARAM_KEYS = frozenset(
    {
        "layout",
        "title",
        "subtitle",
        "lines",
        "badge",
        "stat_value",
        "stat_prefix",
        "stat_suffix",
        "stat_label",
        "attribution",
        "easing",
        "palette",
    }
)

DEFAULT_PALETTE: dict[str, str] = {
    "bg": "#0B1020",
    "surface": "#162038",
    "fg": "#F8FAFC",
    "accent": "#38BDF8",
    "accent2": "#A855F7",
    "muted": "#94A3B8",
}

_LAYOUT_METADATA: tuple[dict[str, Any], ...] = (
    {
        "id": "headline",
        "summary": "Hero animated headline card with accent bar, badge pill, and subtitle reveal.",
        "required": ["title"],
    },
    {
        "id": "lower_third",
        "summary": "Broadcast lower-third nameplate with animated accent rail and dual text lines.",
        "required": ["title"],
    },
    {
        "id": "bullets",
        "summary": "Title with staggered animated bullet-point reveals and numbered accent markers.",
        "required": ["title", "lines"],
    },
    {
        "id": "stat_callout",
        "summary": "Animated large metric/stat counter callout with badge pill and supporting label.",
        "required": ["title", "stat_value"],
    },
    {
        "id": "quote",
        "summary": "Editorial quote card with animated quote mark, progressive line reveal, and attribution.",
        "required": ["title"],
    },
)


def list_kinetic_layouts() -> list[dict[str, Any]]:
    """Return catalog metadata for every built-in kinetic-text layout."""
    return [
        {
            **item,
            "template": "kinetic_text",
            "easings": list(EASINGS),
            "default_palette": dict(DEFAULT_PALETTE),
            "license": "first-party (Video Studio)",
        }
        for item in _LAYOUT_METADATA
    ]


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _ease(u: float, kind: str) -> float:
    t = _clamp(u)
    if kind == "linear":
        return t
    if kind == "ease_in_out":
        return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2
    if kind == "spring":
        if t <= 0.0:
            return 0.0
        if t >= 1.0:
            return 1.0
        val = 1.0 - math.exp(-6.0 * t) * math.cos(10.0 * t)
        return _clamp(val, 0.0, 1.08)
    # default ease_out cubic
    return 1.0 - ((1.0 - t) ** 3)


def _seg(t: float, a: float, b: float) -> float:
    if b <= a:
        return 1.0 if t >= b else 0.0
    return _clamp((t - a) / (b - a))


def _hex_rgb(code: str) -> tuple[int, int, int]:
    h = code.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _blend(bg: tuple[int, int, int], fg: tuple[int, int, int], alpha: float) -> tuple[int, int, int]:
    a = _clamp(alpha)
    return (
        int(round(bg[0] + (fg[0] - bg[0]) * a)),
        int(round(bg[1] + (fg[1] - bg[1]) * a)),
        int(round(bg[2] + (fg[2] - bg[2]) * a)),
    )


def resolve_palette(raw: Any) -> dict[str, str]:
    pal = dict(DEFAULT_PALETTE)
    if raw is None:
        return pal
    if not isinstance(raw, dict):
        raise ValueError("palette must be an object mapping palette keys to #RRGGBB hex strings")
    unknown = sorted(set(raw) - _PALETTE_KEYS)
    if unknown:
        raise ValueError(f"unknown palette keys: {', '.join(unknown)}")
    for key, val in raw.items():
        if not isinstance(val, str) or not _HEX_COLOR_RE.fullmatch(val):
            raise ValueError(f"palette.{key} must be a #RRGGBB hex color")
        pal[key] = val.upper()
    return pal


def validate_kinetic_text_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize params for `template="kinetic_text"`."""
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object")
    unknown = sorted(set(params) - _ALLOWED_PARAM_KEYS)
    if unknown:
        raise ValueError(f"unknown kinetic_text params: {', '.join(unknown)}")

    layout = params.get("layout", "headline")
    if not isinstance(layout, str) or layout not in LAYOUTS:
        raise ValueError(f"layout must be one of {', '.join(LAYOUTS)}")

    title = params.get("title", "")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    title = title.strip()
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"title exceeds {MAX_TITLE_CHARS} characters")

    subtitle_raw = params.get("subtitle", "")
    if subtitle_raw is None:
        subtitle_raw = ""
    if not isinstance(subtitle_raw, str):
        raise ValueError("subtitle must be a string")
    subtitle = subtitle_raw.strip()
    if len(subtitle) > MAX_SUBTITLE_CHARS:
        raise ValueError(f"subtitle exceeds {MAX_SUBTITLE_CHARS} characters")

    badge_raw = params.get("badge", "")
    if badge_raw is None:
        badge_raw = ""
    if not isinstance(badge_raw, str):
        raise ValueError("badge must be a string")
    badge = badge_raw.strip()
    if len(badge) > MAX_BADGE_CHARS:
        raise ValueError(f"badge exceeds {MAX_BADGE_CHARS} characters")

    lines_raw = params.get("lines", [])
    if lines_raw is None:
        lines_raw = []
    if not isinstance(lines_raw, list) or len(lines_raw) > MAX_LINES:
        raise ValueError(f"lines must be a list of at most {MAX_LINES} strings")
    lines: list[str] = []
    for idx, entry in enumerate(lines_raw):
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"lines[{idx}] must be a non-empty string")
        cleaned = entry.strip()
        if len(cleaned) > MAX_LINE_CHARS:
            raise ValueError(f"lines[{idx}] exceeds {MAX_LINE_CHARS} characters")
        lines.append(cleaned)

    if layout == "bullets" and not lines:
        raise ValueError("bullets layout requires at least one entry in lines")

    stat_value_raw = params.get("stat_value")
    stat_value: float | None = None
    if stat_value_raw is not None:
        if isinstance(stat_value_raw, bool) or not isinstance(stat_value_raw, (int, float)):
            raise ValueError("stat_value must be a finite number")
        stat_value = float(stat_value_raw)
        if not math.isfinite(stat_value):
            raise ValueError("stat_value must be finite")
    if layout == "stat_callout" and stat_value is None:
        raise ValueError("stat_callout layout requires stat_value")

    stat_prefix = str(params.get("stat_prefix") or "")[:16]
    stat_suffix = str(params.get("stat_suffix") or "")[:16]
    stat_label = str(params.get("stat_label") or subtitle)[:MAX_SUBTITLE_CHARS]
    attribution = str(params.get("attribution") or subtitle)[:MAX_SUBTITLE_CHARS]

    easing = params.get("easing", "ease_out")
    if not isinstance(easing, str) or easing not in EASINGS:
        raise ValueError(f"easing must be one of {', '.join(EASINGS)}")

    palette = resolve_palette(params.get("palette"))
    return {
        "layout": layout,
        "title": title,
        "subtitle": subtitle,
        "lines": lines,
        "badge": badge,
        "stat_value": stat_value,
        "stat_prefix": stat_prefix,
        "stat_suffix": stat_suffix,
        "stat_label": stat_label,
        "attribution": attribution,
        "easing": easing,
        "palette": palette,
    }


def build_kinetic_text_scene(
    *,
    layout: str = "headline",
    title: str,
    subtitle: str = "",
    lines: list[str] | None = None,
    badge: str = "",
    stat_value: float | None = None,
    stat_prefix: str = "",
    stat_suffix: str = "",
    stat_label: str = "",
    attribution: str = "",
    easing: str = "ease_out",
    palette: dict[str, str] | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    duration_s: float = DEFAULT_DURATION_S,
) -> SceneSpec:
    """Build a validated `SceneSpec` for `template="kinetic_text"`."""
    raw: dict[str, Any] = {
        "layout": layout,
        "title": title,
        "subtitle": subtitle,
        "lines": lines or [],
        "badge": badge,
        "easing": easing,
    }
    if stat_value is not None:
        raw["stat_value"] = stat_value
    if stat_prefix:
        raw["stat_prefix"] = stat_prefix
    if stat_suffix:
        raw["stat_suffix"] = stat_suffix
    if stat_label:
        raw["stat_label"] = stat_label
    if attribution:
        raw["attribution"] = attribution
    if palette is not None:
        raw["palette"] = palette
    validated = validate_kinetic_text_params(raw)
    if not (2 <= width <= MAX_WIDTH and 2 <= height <= MAX_HEIGHT):
        raise ValueError("dimensions out of range")
    if not (1 <= fps <= MAX_FPS and 0 < duration_s <= MAX_DURATION_S):
        raise ValueError("fps or duration_s out of range")
    return SceneSpec(
        template="kinetic_text",
        params=validated,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
    )


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    clamped = max(12, min(280, int(size)))
    try:
        return ImageFont.truetype(str(FONT_PATH), clamped)
    except OSError:
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        candidate = f"{cur} {word}"
        box = draw.textbbox((0, 0), candidate, font=font)
        if box[2] - box[0] <= max_width:
            cur = candidate
        else:
            lines.append(cur)
            cur = word
    lines.append(cur)
    return lines


def render_kinetic_text_frame(
    params: dict[str, Any],
    width: int,
    height: int,
    t_s: float,
    duration_s: float,
) -> Image.Image:
    """Render one deterministic animated RGB frame of a `kinetic_text` scene using Pillow."""
    p = validate_kinetic_text_params(params)
    pal = {k: _hex_rgb(v) for k, v in p["palette"].items()}
    easing = p["easing"]
    layout = p["layout"]
    norm_t = _clamp(t_s / max(duration_s, 1e-6))

    img = Image.new("RGB", (width, height), pal["bg"])
    draw = ImageDraw.Draw(img)

    # Subtle animated ambient gradient bands & geometric frame accents
    band_shift = int(math.sin(norm_t * math.pi * 2.0) * width * 0.04)
    glow_bg = _blend(pal["bg"], pal["surface"], 0.65)
    draw.rounded_rectangle(
        [
            int(width * 0.05) + band_shift,
            int(height * 0.04),
            int(width * 0.95) + band_shift,
            int(height * 0.96),
        ],
        radius=max(16, int(min(width, height) * 0.03)),
        fill=glow_bg,
        outline=_blend(pal["surface"], pal["accent"], 0.35),
        width=max(2, width // 360),
    )

    # Top progress bar indicating motion across frames
    prog_y = int(height * 0.065)
    prog_x0 = int(width * 0.10)
    prog_x1 = int(width * 0.90)
    prog_h = max(4, height // 240)
    draw.rounded_rectangle([prog_x0, prog_y, prog_x1, prog_y + prog_h], radius=prog_h // 2, fill=pal["surface"])
    fill_x1 = prog_x0 + int((prog_x1 - prog_x0) * _ease(norm_t, "linear"))
    if fill_x1 > prog_x0:
        draw.rounded_rectangle([prog_x0, prog_y, fill_x1, prog_y + prog_h], radius=prog_h // 2, fill=pal["accent"])

    pad_x = int(width * 0.11)
    content_w = width - 2 * pad_x
    base_scale = min(width, height)

    if layout == "headline":
        y_cursor = int(height * 0.30)
        if p["badge"]:
            k_badge = _ease(_seg(norm_t, 0.0, 0.22), easing)
            badge_font = _load_font(base_scale * 0.034)
            bbox = draw.textbbox((0, 0), p["badge"].upper(), font=badge_font)
            bw = (bbox[2] - bbox[0]) + int(base_scale * 0.06)
            bh = (bbox[3] - bbox[1]) + int(base_scale * 0.032)
            slide_y = int((1.0 - k_badge) * 40)
            bx0 = pad_x
            by0 = y_cursor + slide_y
            draw.rounded_rectangle(
                [bx0, by0, bx0 + bw, by0 + bh],
                radius=bh // 2,
                fill=_blend(pal["bg"], pal["accent"], 0.25 * k_badge),
                outline=_blend(pal["bg"], pal["accent"], k_badge),
                width=max(2, width // 360),
            )
            draw.text(
                (bx0 + int(base_scale * 0.03), by0 + int(base_scale * 0.012)),
                p["badge"].upper(),
                font=badge_font,
                fill=_blend(pal["bg"], pal["accent"], k_badge),
            )
            y_cursor += bh + int(height * 0.03)

        k_title = _ease(_seg(norm_t, 0.08, 0.42), easing)
        title_font = _load_font(base_scale * 0.082)
        wrapped_title = _wrap_text(draw, p["title"], title_font, content_w)
        line_h = int(base_scale * 0.10)
        title_slide = int((1.0 - k_title) * 70)
        title_color = _blend(glow_bg, pal["fg"], k_title)
        for line in wrapped_title[:4]:
            draw.text((pad_x, y_cursor + title_slide), line, font=title_font, fill=title_color)
            y_cursor += line_h

        # Animated accent underline bar
        k_bar = _ease(_seg(norm_t, 0.26, 0.56), easing)
        bar_w = int(content_w * 0.45 * k_bar)
        bar_h = max(6, int(base_scale * 0.012))
        if bar_w > 0:
            draw.rounded_rectangle(
                [pad_x, y_cursor + 14, pad_x + bar_w, y_cursor + 14 + bar_h],
                radius=bar_h // 2,
                fill=pal["accent"],
            )
        y_cursor += bar_h + int(height * 0.04)

        if p["subtitle"]:
            k_sub = _ease(_seg(norm_t, 0.35, 0.68), easing)
            sub_font = _load_font(base_scale * 0.044)
            sub_color = _blend(glow_bg, pal["muted"], k_sub)
            sub_slide = int((1.0 - k_sub) * 45)
            for line in _wrap_text(draw, p["subtitle"], sub_font, content_w)[:4]:
                draw.text((pad_x, y_cursor + sub_slide), line, font=sub_font, fill=sub_color)
                y_cursor += int(base_scale * 0.062)

    elif layout == "lower_third":
        k_in = _ease(_seg(norm_t, 0.05, 0.38), easing)
        k_out = 1.0 - _ease(_seg(norm_t, 0.85, 1.0), "ease_in_out")
        vis = _clamp(min(k_in, k_out))
        box_h = int(height * 0.18)
        box_y0 = int(height * 0.72)
        slide_x = int((1.0 - vis) * (-width * 0.45))
        x0 = pad_x + slide_x
        x1 = width - pad_x + slide_x
        draw.rounded_rectangle(
            [x0, box_y0, x1, box_y0 + box_h],
            radius=max(12, int(base_scale * 0.02)),
            fill=_blend(glow_bg, pal["surface"], vis),
            outline=_blend(glow_bg, pal["accent"], vis),
            width=max(2, width // 360),
        )
        rail_w = max(8, int(width * 0.016))
        draw.rounded_rectangle(
            [x0, box_y0, x0 + rail_w, box_y0 + box_h],
            radius=rail_w // 2,
            fill=_blend(glow_bg, pal["accent"], vis),
        )
        t_font = _load_font(base_scale * 0.056)
        s_font = _load_font(base_scale * 0.036)
        text_x = x0 + rail_w + int(width * 0.03)
        draw.text(
            (text_x, box_y0 + int(box_h * 0.20)), p["title"][:44], font=t_font, fill=_blend(glow_bg, pal["fg"], vis)
        )
        if p["subtitle"]:
            draw.text(
                (text_x, box_y0 + int(box_h * 0.58)),
                p["subtitle"][:64],
                font=s_font,
                fill=_blend(glow_bg, pal["muted"], vis),
            )

    elif layout == "bullets":
        y_cursor = int(height * 0.14)
        k_title = _ease(_seg(norm_t, 0.0, 0.25), easing)
        t_font = _load_font(base_scale * 0.068)
        for line in _wrap_text(draw, p["title"], t_font, content_w)[:3]:
            draw.text(
                (pad_x, y_cursor + int((1.0 - k_title) * 35)),
                line,
                font=t_font,
                fill=_blend(glow_bg, pal["fg"], k_title),
            )
            y_cursor += int(base_scale * 0.082)
        y_cursor += int(height * 0.03)

        b_font = _load_font(base_scale * 0.042)
        n_items = max(1, len(p["lines"]))
        card_gap = int(height * 0.022)
        avail_h = max(120, int(height * 0.88) - y_cursor)
        card_h = min(int(base_scale * 0.14), max(64, (avail_h - card_gap * n_items) // n_items))

        for idx, item in enumerate(p["lines"]):
            start_u = 0.16 + (idx / max(n_items, 1)) * 0.58
            k = _ease(_seg(norm_t, start_u, min(0.95, start_u + 0.18)), easing)
            slide_x = int((1.0 - k) * 90)
            cx0 = pad_x + slide_x
            cx1 = width - pad_x + slide_x
            cy0 = y_cursor + idx * (card_h + card_gap)
            draw.rounded_rectangle(
                [cx0, cy0, cx1, cy0 + card_h],
                radius=max(10, card_h // 5),
                fill=_blend(glow_bg, pal["surface"], k),
                outline=_blend(glow_bg, pal["accent"], 0.6 * k),
                width=max(2, width // 420),
            )
            pill_d = max(28, int(card_h * 0.48))
            px0 = cx0 + int(width * 0.025)
            py0 = cy0 + (card_h - pill_d) // 2
            draw.ellipse([px0, py0, px0 + pill_d, py0 + pill_d], fill=_blend(glow_bg, pal["accent"], k))
            num_font = _load_font(pill_d * 0.56)
            num_txt = str(idx + 1)
            nb = draw.textbbox((0, 0), num_txt, font=num_font)
            draw.text(
                (px0 + (pill_d - (nb[2] - nb[0])) // 2, py0 + (pill_d - (nb[3] - nb[1])) // 2 - 2),
                num_txt,
                font=num_font,
                fill=pal["bg"],
            )
            tx = px0 + pill_d + int(width * 0.025)
            wrapped = _wrap_text(draw, item, b_font, max(100, (cx1 - tx) - 20))
            draw.text(
                (tx, cy0 + int(card_h * 0.25)),
                wrapped[0] if wrapped else item,
                font=b_font,
                fill=_blend(glow_bg, pal["fg"], k),
            )

    elif layout == "stat_callout":
        k_num = _ease(_seg(norm_t, 0.08, 0.68), easing)
        target_val = p["stat_value"] if p["stat_value"] is not None else 0.0
        cur_val = target_val * _clamp(k_num, 0.0, 1.0)
        is_int = abs(target_val - round(target_val)) < 1e-6
        formatted = f"{int(round(cur_val)):,}" if is_int else f"{cur_val:,.1f}"
        stat_str = f"{p['stat_prefix']}{formatted}{p['stat_suffix']}"

        t_font = _load_font(base_scale * 0.052)
        s_font = _load_font(base_scale * 0.16)
        l_font = _load_font(base_scale * 0.044)

        k_hdr = _ease(_seg(norm_t, 0.0, 0.25), easing)
        tb = draw.textbbox((0, 0), p["title"], font=t_font)
        draw.text(
            ((width - (tb[2] - tb[0])) // 2, int(height * 0.26) + int((1.0 - k_hdr) * 30)),
            p["title"],
            font=t_font,
            fill=_blend(glow_bg, pal["muted"], k_hdr),
        )

        # Animated radial/horizontal ring card behind metric
        card_y0 = int(height * 0.36)
        card_y1 = int(height * 0.60)
        draw.rounded_rectangle(
            [pad_x, card_y0, width - pad_x, card_y1],
            radius=max(18, int(base_scale * 0.03)),
            fill=pal["surface"],
            outline=pal["accent"],
            width=max(3, width // 270),
        )
        sb = draw.textbbox((0, 0), stat_str, font=s_font)
        draw.text(
            ((width - (sb[2] - sb[0])) // 2, card_y0 + (card_y1 - card_y0 - (sb[3] - sb[1])) // 2 - 8),
            stat_str,
            font=s_font,
            fill=pal["accent"],
        )

        if p["stat_label"]:
            k_lbl = _ease(_seg(norm_t, 0.45, 0.78), easing)
            lb = draw.textbbox((0, 0), p["stat_label"], font=l_font)
            draw.text(
                ((width - (lb[2] - lb[0])) // 2, card_y1 + int(height * 0.05) + int((1.0 - k_lbl) * 28)),
                p["stat_label"],
                font=l_font,
                fill=_blend(glow_bg, pal["fg"], k_lbl),
            )

    else:  # quote
        k_mark = _ease(_seg(norm_t, 0.0, 0.25), easing)
        q_font = _load_font(base_scale * 0.18)
        draw.text((pad_x, int(height * 0.20)), "“", font=q_font, fill=_blend(glow_bg, pal["accent"], k_mark))

        k_body = _ease(_seg(norm_t, 0.12, 0.55), easing)
        body_font = _load_font(base_scale * 0.062)
        y_cursor = int(height * 0.34)
        for line in _wrap_text(draw, p["title"], body_font, content_w)[:6]:
            draw.text(
                (pad_x, y_cursor + int((1.0 - k_body) * 40)),
                line,
                font=body_font,
                fill=_blend(glow_bg, pal["fg"], k_body),
            )
            y_cursor += int(base_scale * 0.082)

        if p["attribution"]:
            k_attr = _ease(_seg(norm_t, 0.50, 0.80), easing)
            attr_font = _load_font(base_scale * 0.04)
            draw.rectangle(
                [pad_x, y_cursor + 24, pad_x + int(80 * k_attr), y_cursor + 30],
                fill=pal["accent"],
            )
            draw.text(
                (pad_x, y_cursor + 46),
                f"— {p['attribution']}",
                font=attr_font,
                fill=_blend(glow_bg, pal["muted"], k_attr),
            )

    return img


def render_document(spec: SceneSpec) -> str:
    """Compile a sandbox-safe HTML5 Canvas/JS document for headless-Chromium `graphics.render`."""
    p = validate_kinetic_text_params(dict(spec.params))
    payload_json = json.dumps(
        {**p, "width": spec.width, "height": spec.height, "duration_s": spec.duration_s},
        ensure_ascii=False,
        sort_keys=True,
    ).replace("<", "\\u003c")

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <style>
    html, body {{ margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden;
      background: {p["palette"]["bg"]}; }}
    canvas {{ display: block; width: 100vw; height: 100vh; }}
  </style>
</head>
<body>
  <canvas id="stage" width="{spec.width}" height="{spec.height}"></canvas>
  <script id="kinetic-data" type="application/json">{payload_json}</script>
  <script>
    (function () {{
      const cfg = JSON.parse(document.getElementById("kinetic-data").textContent);
      const canvas = document.getElementById("stage");
      const g = canvas.getContext("2d");
      const W = cfg.width, H = cfg.height, D = Math.max(0.001, cfg.duration_s);
      const pal = cfg.palette;
      const clamp = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
      const seg = (t, a, b) => (b <= a ? (t >= b ? 1 : 0) : clamp((t - a) / (b - a)));
      const ease = (u) => {{
        const t = clamp(u);
        if (cfg.easing === "linear") return t;
        if (cfg.easing === "ease_in_out") return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
        if (cfg.easing === "spring") {{
          return t <= 0 ? 0 : (t >= 1 ? 1 : clamp(1 - Math.exp(-6 * t) * Math.cos(10 * t), 0, 1.08));
        }}
        return 1 - Math.pow(1 - t, 3);
      }};
      function wrap(text, maxW) {{
        const words = String(text || "").split(/\\s+/).filter(Boolean);
        if (!words.length) return [];
        const out = [];
        let cur = words[0];
        for (let i = 1; i < words.length; i++) {{
          const cand = cur + " " + words[i];
          if (g.measureText(cand).width <= maxW) cur = cand;
          else {{ out.push(cur); cur = words[i]; }}
        }}
        out.push(cur);
        return out;
      }}
      window.__vsSeek = (t) => {{
        const u = clamp(t / D);
        const base = Math.min(W, H);
        const padX = W * 0.11, contentW = W - padX * 2;
        g.fillStyle = pal.bg;
        g.fillRect(0, 0, W, H);
        g.fillStyle = pal.surface;
        g.beginPath();
        g.roundRect(W * 0.05, H * 0.04, W * 0.90, H * 0.92, Math.max(16, base * 0.03));
        g.fill();
        g.fillStyle = pal.accent;
        g.fillRect(W * 0.10, H * 0.065, (W * 0.80) * u, Math.max(4, H / 240));

        g.textBaseline = "top";
        g.fillStyle = pal.fg;
        if (cfg.layout === "stat_callout") {{
          const k = ease(seg(u, 0.08, 0.68));
          const val = (cfg.stat_value || 0) * clamp(k);
          const str = (cfg.stat_prefix || "") + Math.round(val).toLocaleString("en-US") + (cfg.stat_suffix || "");
          g.textAlign = "center";
          g.font = `700 ${{Math.round(base * 0.052)}}px system-ui, sans-serif`;
          g.fillStyle = pal.muted;
          g.fillText(cfg.title, W / 2, H * 0.26);
          g.font = `800 ${{Math.round(base * 0.15)}}px system-ui, sans-serif`;
          g.fillStyle = pal.accent;
          g.fillText(str, W / 2, H * 0.42);
          g.textAlign = "left";
        }} else {{
          const k = ease(seg(u, 0.06, 0.42));
          g.globalAlpha = clamp(k);
          g.font = `800 ${{Math.round(base * 0.078)}}px system-ui, sans-serif`;
          let y = H * 0.28 + (1 - k) * 60;
          for (const ln of wrap(cfg.title, contentW).slice(0, 4)) {{
            g.fillText(ln, padX, y);
            y += base * 0.095;
          }}
          g.globalAlpha = 1;
          if (cfg.lines && cfg.lines.length) {{
            g.font = `600 ${{Math.round(base * 0.04)}}px system-ui, sans-serif`;
            cfg.lines.forEach((ln, idx) => {{
              const lk = ease(seg(u, 0.2 + idx * 0.12, 0.38 + idx * 0.12));
              g.globalAlpha = clamp(lk);
              g.fillStyle = pal.fg;
              g.fillText(`${{idx + 1}}. ${{ln}}`, padX + (1 - lk) * 60, y + 24 + idx * base * 0.075);
            }});
            g.globalAlpha = 1;
          }} else if (cfg.subtitle) {{
            const sk = ease(seg(u, 0.35, 0.68));
            g.globalAlpha = clamp(sk);
            g.fillStyle = pal.muted;
            g.font = `500 ${{Math.round(base * 0.044)}}px system-ui, sans-serif`;
            g.fillText(cfg.subtitle, padX, y + 28);
            g.globalAlpha = 1;
          }}
        }}
      }};
      window.__vsSeek(0);
    }})();
  </script>
</body>
</html>
"""
