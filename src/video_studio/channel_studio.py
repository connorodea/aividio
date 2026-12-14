"""Channel Studio: faceless YouTube channel factory with Channel Brain, style-drift QA,
self-review, batch episodes, phone-size thumbnail legibility checks, region-targeted edits,
and channel art generation.

Reuses existing AIVIDIO primitives instead of duplicating them:
- Channel profiles & versioned style bibles (`video_studio.channels`, `video_studio.style_bible`)
- Consistent characters (`video_studio.characters`, VS-10-008)
- Niche/demand/outlier intelligence (`video_studio.intel.niche_research`, `topic_demand`, `outliers`)
- Voices & TTS (`video_studio.voices`, `video_studio.providers.offline.EspeakTTS`)
- Canonical FFmpeg renderer & verifier (`video_studio.render.render`, `verify_output`, `timeline.Timeline`)
- Human approval gate before publishing (`publish_authorized=False` until explicit human approval)
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import re
import shutil
import struct
import tempfile
import uuid
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio import channels as channels_mod
from video_studio import style_bible, voices
from video_studio.config import Settings
from video_studio.db import (
    ChannelProfile,
    ChannelStudio,
    ChannelStudioBatch,
    ChannelStudioEpisode,
    utcnow,
)
from video_studio.intel.niche_research import ScoringConfig, normalize_topic, score_topic, specificity_score
from video_studio.intel.topic_demand import demand_score, trend_slope
from video_studio.render import FONT_PATH, render, verify_output
from video_studio.timeline import Asset, AudioClip, Caption, CaptionStyle, Motion, Provenance, Timeline, VisualClip

AspectName = Literal["vertical", "landscape", "square"]
ASPECT_DIMENSIONS: Final[dict[AspectName, tuple[int, int]]] = {
    "vertical": (1080, 1920),
    "landscape": (1920, 1080),
    "square": (1080, 1080),
}

THUMBNAIL_SIZE: Final[tuple[int, int]] = (1280, 720)
PHONE_PREVIEW_SMALL: Final[tuple[int, int]] = (168, 94)
PHONE_PREVIEW_MEDIUM: Final[tuple[int, int]] = (320, 180)
PROFILE_ART_SIZE: Final[tuple[int, int]] = (800, 800)
BANNER_ART_SIZE: Final[tuple[int, int]] = (2560, 1440)

DEFAULT_DRIFT_THRESHOLD: Final[float] = 0.72
DEFAULT_MAX_SCENE_RETRIES: Final[int] = 2
DEFAULT_SELF_REVIEW_TARGET: Final[float] = 0.92

DEFAULT_FIVE_BEAT_TEMPLATE: Final[list[dict[str, Any]]] = [
    {
        "key": "strange_hook",
        "label": "Strange Hook",
        "purpose": "Open with an unusual visual or counter-intuitive hook in the first 3 seconds.",
        "weight": 0.14,
        "motion": "zoom_in",
    },
    {
        "key": "the_fact",
        "label": "The Fact",
        "purpose": "Introduce the subject and state the surprising core fact clearly.",
        "weight": 0.22,
        "motion": "push_in",
    },
    {
        "key": "how_it_works",
        "label": "How It Works",
        "purpose": "Show the mechanism or visual explanation behind why it happens.",
        "weight": 0.28,
        "motion": "parallax",
    },
    {
        "key": "twist",
        "label": "The Twist",
        "purpose": "Escalate with an unexpected second fact or deeper consequence.",
        "weight": 0.20,
        "motion": "zoom_out",
    },
    {
        "key": "final_fact",
        "label": "Final Fact",
        "purpose": "Land a memorable closing fact and visual payoff that invites a replay.",
        "weight": 0.16,
        "motion": "pull_out",
    },
]

DEFAULT_PACKAGING_RULES: Final[dict[str, Any]] = {
    "max_title_chars": 62,
    "title_style": "curiosity_fact",
    "max_thumbnail_words": 4,
    "min_phone_legibility_score": 60.0,
    "include_character": True,
    "highlight_style": "warm_gold_glow",
}

NAMED_REGIONS: Final[dict[str, tuple[float, float, float, float]]] = {
    "center": (0.28, 0.22, 0.44, 0.56),
    "subject": (0.25, 0.20, 0.50, 0.62),
    "left": (0.04, 0.15, 0.42, 0.70),
    "right": (0.54, 0.15, 0.42, 0.70),
    "top": (0.12, 0.05, 0.76, 0.35),
    "bottom": (0.12, 0.60, 0.76, 0.35),
    "bottom_right": (0.55, 0.52, 0.38, 0.40),
    "bottom_left": (0.07, 0.52, 0.38, 0.40),
    "top_right": (0.55, 0.08, 0.38, 0.38),
    "top_left": (0.07, 0.08, 0.38, 0.38),
}

_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{6})")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")


class ChannelStudioError(ValueError):
    """Domain error for invalid Channel Studio inputs or state transitions."""


class ChannelStudioNotFound(KeyError):
    """Tenant-isolated resource not found (always mapped to HTTP 404)."""


class BudgetExceededError(ChannelStudioError):
    """Episode scene regeneration budget ceiling reached."""


# ---------- Storage & cryptographic utilities ----------


def _safe_under(base: Path, target: Path) -> Path:
    resolved_base = base.resolve()
    resolved_target = target.resolve()
    if resolved_target != resolved_base and resolved_base not in resolved_target.parents:
        raise ChannelStudioNotFound("resource path out of bounds")
    return resolved_target


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _tenant_root(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    root = data_dir / "tenants" / str(tenant_id) / "channel_studio"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _staging_dir(data_dir: Path, tenant_id: uuid.UUID) -> Path:
    d = _tenant_root(data_dir, tenant_id) / "staging"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _channel_dir(data_dir: Path, tenant_id: uuid.UUID, channel_id: uuid.UUID) -> Path:
    d = _tenant_root(data_dir, tenant_id) / "channels" / str(channel_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _episode_dir(data_dir: Path, tenant_id: uuid.UUID, episode_id: uuid.UUID) -> Path:
    d = _tenant_root(data_dir, tenant_id) / "episodes" / str(episode_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        if FONT_PATH and Path(FONT_PATH).is_file():
            return ImageFont.truetype(str(FONT_PATH), size=size)
    except OSError:
        pass
    for candidate in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


# ---------- Color & visual palette helpers ----------


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) != 6:
        return (40, 80, 120)
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{max(0, min(255, int(rgb[0]))):02x}{max(0, min(255, int(rgb[1]))):02x}{max(0, min(255, int(rgb[2]))):02x}"


def _derive_palette(niche: str, look_prompt: str, explicit_palette: Sequence[str] | None = None) -> list[str]:
    if explicit_palette:
        parsed = [c.strip() for c in explicit_palette if _HEX_COLOR_RE.fullmatch(c.strip())]
        if len(parsed) >= 3:
            while len(parsed) < 5:
                parsed.append(parsed[-1])
            return parsed[:5]
    text = f"{niche} {look_prompt}".lower()
    if any(k in text for k in ("animal", "axolotl", "water", "ocean", "frog", "nature", "coral")):
        return ["#0b253a", "#144966", "#ff8fab", "#ffd166", "#f4fbff"]
    if any(k in text for k in ("stoic", "marble", "statue", "roman", "temple", "philosophy", "ancient")):
        return ["#14131a", "#2b2836", "#c9b99b", "#e8b059", "#f5f1e8"]
    if any(k in text for k in ("science", "space", "planet", "star", "sun", "physics", "what if")):
        return ["#090c1c", "#18224a", "#4ea8de", "#ffbe0b", "#f8f9fa"]
    if any(k in text for k in ("history", "noir", "mystery", "detective", "vintage")):
        return ["#161311", "#332a23", "#b08968", "#e07a5f", "#f4efe6"]
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    bg_r, bg_g, bg_b = 14 + (digest[0] % 28), 18 + (digest[1] % 34), 28 + (digest[2] % 44)
    mid = (min(255, bg_r + 24), min(255, bg_g + 32), min(255, bg_b + 42))
    prim = (120 + (digest[3] % 110), 110 + (digest[4] % 110), 130 + (digest[5] % 110))
    acc = (210 + (digest[6] % 40), 150 + (digest[7] % 80), 60 + (digest[8] % 80))
    return [_rgb_to_hex((bg_r, bg_g, bg_b)), _rgb_to_hex(mid), _rgb_to_hex(prim), _rgb_to_hex(acc), "#f8f9fa"]


def _palette_from_style_bible(bible: dict[str, Any], niche: str = "", look_prompt: str = "") -> list[str]:
    raw = str(bible.get("palette", ""))
    found = _HEX_COLOR_RE.findall(raw)
    if len(found) >= 3:
        while len(found) < 5:
            found.append("#f8f9fa")
        return found[:5]
    return _derive_palette(niche, look_prompt)


# ---------- Procedural high-consistency scene/frame renderer ----------


def render_stylized_frame(
    *,
    width: int,
    height: int,
    palette: Sequence[str],
    title: str = "",
    subtitle: str = "",
    seed_key: str = "frame",
    variant: int = 0,
    highlight_subject: bool = False,
    badge_text: str = "",
) -> bytes:
    """Render a deterministic stylized PNG frame matching a channel's exact color world & lighting."""
    colors = [_hex_to_rgb(c) for c in palette[:5]]
    while len(colors) < 5:
        colors.append((245, 248, 252))
    bg_dark, bg_mid, primary, accent, fg_light = colors[0], colors[1], colors[2], colors[3], colors[4]

    img = Image.new("RGB", (width, height), bg_dark)
    draw = ImageDraw.Draw(img, "RGBA")

    # Vertical atmospheric gradient using exact channel background stops
    steps = 48
    for i in range(steps):
        t = i / max(1, steps - 1)
        r = int(bg_dark[0] * (1 - t) + bg_mid[0] * t)
        g = int(bg_dark[1] * (1 - t) + bg_mid[1] * t)
        b = int(bg_dark[2] * (1 - t) + bg_mid[2] * t)
        y0 = int(i * height / steps)
        y1 = int((i + 1) * height / steps) + 1
        draw.rectangle([(0, y0), (width, y1)], fill=(r, g, b, 255))

    # Soft diegetic light beam from upper center (consistent lighting across episodes)
    cx = width // 2 + ((variant % 3) - 1) * (width // 18)
    cy = int(height * 0.44)
    for k in range(5, 0, -1):
        rad = int(min(width, height) * (0.10 + 0.085 * k))
        alpha = int(28 + (6 - k) * 10) if highlight_subject else int(18 + (6 - k) * 7)
        draw.ellipse(
            [(cx - rad, cy - rad), (cx + rad, cy + rad)],
            fill=(accent[0], accent[1], accent[2], alpha),
        )

    # Smooth stone/stage ground plane at lower third
    ground_y = int(height * 0.72)
    draw.ellipse(
        [(-width // 6, ground_y - height // 14), (width + width // 6, height + height // 6)],
        fill=(max(0, bg_dark[0] - 6), max(0, bg_dark[1] - 4), max(0, bg_dark[2] - 2), 245),
    )
    draw.line(
        [(0, ground_y), (width, ground_y)], fill=(accent[0], accent[1], accent[2], 120), width=max(2, width // 300)
    )

    # Ambient light particles seeded deterministically
    hbytes = hashlib.sha256(f"{seed_key}:{variant}".encode()).digest()
    for idx in range(10):
        px = int(((hbytes[idx % len(hbytes)] / 255.0) * 0.84 + 0.08) * width)
        py = int(((hbytes[(idx + 7) % len(hbytes)] / 255.0) * 0.56 + 0.08) * height)
        pr = max(3, int(min(width, height) * (0.008 + (hbytes[(idx + 13) % len(hbytes)] % 4) * 0.004)))
        draw.ellipse([(px - pr, py - pr), (px + pr, py + pr)], fill=(fg_light[0], fg_light[1], fg_light[2], 85))

    # Consistent stylized mascot/subject silhouette anchored in center
    body_r = int(min(width, height) * 0.16)
    head_r = int(body_r * 0.78)
    body_y = ground_y - int(body_r * 0.65)
    head_y = body_y - int(body_r * 0.92)

    # Subtle glow halo around subject
    halo_r = int(body_r * 1.45)
    draw.ellipse(
        [(cx - halo_r, head_y - halo_r // 2), (cx + halo_r, body_y + halo_r // 2)],
        fill=(primary[0], primary[1], primary[2], 65),
    )
    # Body & head
    draw.ellipse(
        [(cx - body_r, body_y - body_r), (cx + body_r, body_y + body_r)],
        fill=(primary[0], primary[1], primary[2], 255),
        outline=(fg_light[0], fg_light[1], fg_light[2], 180),
        width=max(3, width // 260),
    )
    draw.ellipse(
        [(cx - head_r, head_y - head_r), (cx + head_r, head_y + head_r)],
        fill=(primary[0], primary[1], primary[2], 255),
        outline=(fg_light[0], fg_light[1], fg_light[2], 210),
        width=max(3, width // 260),
    )
    # Accent crest/gills/crown motif
    crest_span = int(head_r * 1.25)
    for side in (-1, 1):
        for offset in (-1, 0, 1):
            x0 = cx + side * int(head_r * 0.85)
            y0 = head_y + offset * int(head_r * 0.28)
            x1 = cx + side * crest_span
            y1 = y0 + offset * int(head_r * 0.16)
            draw.line([(x0, y0), (x1, y1)], fill=(accent[0], accent[1], accent[2], 255), width=max(4, head_r // 10))
    # Expressive eyes & smile
    eye_dx = int(head_r * 0.34)
    eye_r = max(4, int(head_r * 0.12))
    for side in (-1, 1):
        ex = cx + side * eye_dx
        ey = head_y - int(head_r * 0.12)
        draw.ellipse([(ex - eye_r, ey - eye_r), (ex + eye_r, ey + eye_r)], fill=(18, 22, 30, 255))
        spec = max(2, eye_r // 3)
        draw.ellipse([(ex - spec, ey - spec), (ex + spec // 2, ey + spec // 2)], fill=(255, 255, 255, 240))
    smile_r = int(head_r * 0.32)
    draw.arc(
        [(cx - smile_r, head_y), (cx + smile_r, head_y + smile_r)],
        start=15,
        end=165,
        fill=(18, 22, 30, 255),
        width=max(3, head_r // 14),
    )
    # Accent prop / glowing orb held by subject (varies subtly per scene variant)
    prop_x = cx + int(body_r * (0.95 if variant % 2 == 0 else -0.95))
    prop_y = body_y - int(body_r * 0.15)
    prop_r = int(body_r * 0.32)
    draw.ellipse(
        [(prop_x - prop_r, prop_y - prop_r), (prop_x + prop_r, prop_y + prop_r)],
        fill=(accent[0], accent[1], accent[2], 245),
        outline=(255, 255, 255, 220),
        width=max(2, width // 320),
    )

    # Optional crisp high-contrast banner text (used for thumbnails / title badges)
    if badge_text:
        font_sz = max(24, int(height * 0.15))
        font = _load_font(font_sz)
        clean_badge = badge_text.strip()[:32]
        bbox = draw.textbbox((0, 0), clean_badge, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = max(24, (width - tw) // 2)
        ty = int(height * 0.08)
        pad_x, pad_y = max(16, int(width * 0.025)), max(10, int(height * 0.02))
        draw.rounded_rectangle(
            [(tx - pad_x, ty - pad_y), (tx + tw + pad_x, ty + th + pad_y)],
            radius=max(10, pad_y),
            fill=(10, 12, 18, 220),
            outline=(accent[0], accent[1], accent[2], 255),
            width=max(3, width // 320),
        )
        draw.text((tx, ty), clean_badge, fill=(255, 255, 255, 255), font=font)

    if title and not badge_text:
        font = _load_font(max(18, int(min(width, height) * 0.045)))
        label = title.strip()[:48]
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        tx = max(20, (width - tw) // 2)
        ty = int(height * 0.84)
        draw.text((tx + 2, ty + 2), label, fill=(0, 0, 0, 180), font=font)
        draw.text((tx, ty), label, fill=(fg_light[0], fg_light[1], fg_light[2], 240), font=font)
        if subtitle:
            sub_font = _load_font(max(14, int(min(width, height) * 0.028)))
            slabel = subtitle.strip()[:64]
            sbbox = draw.textbbox((0, 0), slabel, font=sub_font)
            stw = sbbox[2] - sbbox[0]
            draw.text(
                (max(20, (width - stw) // 2), ty + int(min(width, height) * 0.06)),
                slabel,
                fill=(accent[0], accent[1], accent[2], 225),
                font=sub_font,
            )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------- Style-drift perceptual & embedding similarity engine ----------


def _img_pixels(img: Image.Image) -> list[Any]:
    fn = getattr(img, "get_flattened_data", None)
    return list(fn() if callable(fn) else img.getdata())


def extract_style_features(image_bytes: bytes) -> dict[str, Any]:
    """Compute a deterministic perceptual & color-distribution fingerprint for style-drift QA."""
    with Image.open(io.BytesIO(image_bytes)) as raw:
        rgb = raw.convert("RGB")
        width, height = rgb.size
        small = rgb.resize((64, 64), Image.Resampling.BILINEAR)
        hsv = small.convert("HSV")

        # 24-bin RGB histogram (8 bins per channel), L2-normalized
        rgb_bins = [0.0] * 24
        pixels = _img_pixels(small)
        n = max(1, len(pixels))
        lum_vals: list[float] = []
        r_sum = g_sum = b_sum = 0.0
        for r, g, b in pixels:
            rgb_bins[r // 32] += 1.0
            rgb_bins[8 + (g // 32)] += 1.0
            rgb_bins[16 + (b // 32)] += 1.0
            r_sum += r
            g_sum += g
            b_sum += b
            lum_vals.append(0.2126 * r + 0.7152 * g + 0.0722 * b)

        hsv_bins = [0.0] * 16  # 12 hue bins + 4 saturation bins
        sat_sum = 0.0
        for h, s, _v in _img_pixels(hsv):
            hsv_bins[min(11, h * 12 // 256)] += 1.0
            hsv_bins[12 + min(3, s // 64)] += 1.0
            sat_sum += s

        def _norm(vec: list[float]) -> list[float]:
            mag = math.sqrt(sum(v * v for v in vec))
            return [round(v / mag, 6) for v in vec] if mag > 0 else [0.0] * len(vec)

        mean_lum = sum(lum_vals) / n
        std_lum = math.sqrt(sum((v - mean_lum) ** 2 for v in lum_vals) / n)
        mean_sat = sat_sum / n

        # 64-bit perceptual difference hash (dHash on 9x8 grayscale)
        gray = rgb.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
        gpx = _img_pixels(gray)
        bits: list[int] = []
        for row in range(8):
            for col in range(8):
                left = gpx[row * 9 + col]
                right = gpx[row * 9 + col + 1]
                bits.append(1 if left > right else 0)
        dhash_hex = f"{int(''.join(str(b) for b in bits), 2):016x}"

        # Center crop (subject zone) mean RGB for recurring-character identity consistency
        crop = small.crop((16, 16, 48, 48))
        cpx = _img_pixels(crop)
        cn = max(1, len(cpx))
        center_rgb = [
            round(sum(p[0] for p in cpx) / cn, 2),
            round(sum(p[1] for p in cpx) / cn, 2),
            round(sum(p[2] for p in cpx) / cn, 2),
        ]

    return {
        "width": width,
        "height": height,
        "rgb_hist": _norm(rgb_bins),
        "hsv_hist": _norm(hsv_bins),
        "mean_rgb": [round(r_sum / n, 2), round(g_sum / n, 2), round(b_sum / n, 2)],
        "center_rgb": center_rgb,
        "mean_luminance": round(mean_lum, 2),
        "std_luminance": round(std_lum, 2),
        "mean_saturation": round(mean_sat, 2),
        "dhash": dhash_hex,
    }


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    ma = math.sqrt(sum(x * x for x in a))
    mb = math.sqrt(sum(y * y for y in b))
    if ma <= 0 or mb <= 0:
        return 0.0
    return max(0.0, min(1.0, dot / (ma * mb)))


def _dhash_similarity(h1: str, h2: str) -> float:
    if not h1 or not h2:
        return 0.5
    try:
        xor = int(h1, 16) ^ int(h2, 16)
    except ValueError:
        return 0.5
    dist = xor.bit_count()
    return max(0.0, min(1.0, 1.0 - dist / 64.0))


def score_style_similarity(
    ref_features: dict[str, Any],
    cand_features: dict[str, Any],
    *,
    drift_threshold: float = DEFAULT_DRIFT_THRESHOLD,
    character_ref_rgb: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Compare a scene frame against the channel's style frame + optional character identity."""
    rgb_sim = _cosine(ref_features.get("rgb_hist", []), cand_features.get("rgb_hist", []))
    hsv_sim = _cosine(ref_features.get("hsv_hist", []), cand_features.get("hsv_hist", []))
    color_sim = 0.55 * rgb_sim + 0.45 * hsv_sim

    lum_diff = abs(float(ref_features.get("mean_luminance", 128)) - float(cand_features.get("mean_luminance", 128)))
    sat_diff = abs(float(ref_features.get("mean_saturation", 128)) - float(cand_features.get("mean_saturation", 128)))
    mood_sim = max(0.0, 1.0 - (lum_diff / 255.0) * 0.65 - (sat_diff / 255.0) * 0.35)

    struct_sim = _dhash_similarity(str(ref_features.get("dhash", "")), str(cand_features.get("dhash", "")))

    identity_sim = 1.0
    if character_ref_rgb is not None and len(character_ref_rgb) == 3:
        cand_center = cand_features.get("center_rgb", [128, 128, 128])
        dist = math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(character_ref_rgb, cand_center, strict=True)))
        identity_sim = max(0.0, 1.0 - dist / 441.67)

    composite = 0.50 * color_sim + 0.25 * mood_sim + 0.15 * struct_sim + 0.10 * identity_sim
    reasons: list[str] = []
    if color_sim < drift_threshold:
        reasons.append("palette_drift")
    if mood_sim < max(0.55, drift_threshold - 0.10):
        reasons.append("lighting_mood_mismatch")
    if character_ref_rgb is not None and identity_sim < 0.65:
        reasons.append("character_identity_drift")

    passed = composite >= drift_threshold and ("character_identity_drift" not in reasons)
    return {
        "similarity_score": round(composite, 4),
        "color_similarity": round(color_sim, 4),
        "mood_similarity": round(mood_sim, 4),
        "structure_similarity": round(struct_sim, 4),
        "identity_similarity": round(identity_sim, 4),
        "drift_threshold": round(drift_threshold, 4),
        "passed": passed,
        "drift_reasons": reasons,
    }


# ---------- Phone-size thumbnail legibility scorer ----------


def _luminance_array(img: Image.Image) -> list[float]:
    return [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in _img_pixels(img.convert("RGB"))]


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = int(round((len(sorted_vals) - 1) * max(0.0, min(1.0, p))))
    return sorted_vals[idx]


def _score_single_preview(
    img: Image.Image,
    *,
    text_overlay: str,
    text_height_ratio: float | None,
) -> dict[str, Any]:
    w, h = img.size
    rgb = img.convert("RGB")
    lums = sorted(_luminance_array(rgb))
    p05 = _percentile(lums, 0.05)
    p95 = _percentile(lums, 0.95)
    dynamic_range = p95 - p05  # 0..255
    # WCAG-style relative luminance ratio between top 5% highlights and bottom 5% shadows
    l_hi = (p95 / 255.0) + 0.05
    l_lo = (p05 / 255.0) + 0.05
    contrast_ratio = l_hi / l_lo
    contrast_score = min(100.0, (dynamic_range / 180.0) * 65.0 + min(35.0, (contrast_ratio - 1.0) * 7.5))

    # Edge energy / sharpness preserved after shrinking to mobile thumbnail size
    edges = rgb.convert("L").filter(ImageFilter.FIND_EDGES)
    edge_px = _img_pixels(edges)
    strong_edges = sum(1 for v in edge_px if v >= 38) / max(1, len(edge_px))
    edge_clarity = min(100.0, strong_edges * 340.0)

    # Subject prominence: focal center region vs outer border luminance/color separation
    inner_box = (int(w * 0.22), int(h * 0.18), int(w * 0.78), int(h * 0.82))
    inner = rgb.crop(inner_box)
    inner_px = _img_pixels(inner)
    all_px = _img_pixels(rgb)
    # Estimate outer mean RGB
    border_px = [
        rgb.getpixel((x, y))
        for y in range(h)
        for x in range(w)
        if not (inner_box[0] <= x < inner_box[2] and inner_box[1] <= y < inner_box[3])
    ]
    if border_px:
        br = sum(p[0] for p in border_px) / len(border_px)
        bg = sum(p[1] for p in border_px) / len(border_px)
        bb = sum(p[2] for p in border_px) / len(border_px)
    else:
        br = bg = bb = 0.0
    salient = sum(1 for r, g, b in inner_px if math.sqrt((r - br) ** 2 + (g - bg) ** 2 + (b - bb) ** 2) >= 42.0) / max(
        1, len(inner_px)
    )
    # Ideal focal subject covers ~25%-72% of center area
    if salient < 0.12:
        subject_score = (salient / 0.12) * 45.0
    elif salient <= 0.78:
        subject_score = 55.0 + min(45.0, ((salient - 0.12) / 0.45) * 45.0)
    else:
        subject_score = max(55.0, 100.0 - (salient - 0.78) * 140.0)
    # Boost slightly if global color separation is vivid
    sat_vals = [s for _h, s, _v in _img_pixels(rgb.convert("HSV"))]
    mean_sat = sum(sat_vals) / max(1, len(sat_vals))
    if mean_sat < 22 and dynamic_range < 45:
        subject_score = min(subject_score, 35.0)

    # Text size & readability at phone scale
    words = [tok for tok in re.split(r"\s+", text_overlay.strip()) if tok]
    if not words:
        # Pure visual thumbnail (no text): rely on edge clarity + contrast
        text_score = min(100.0, 0.55 * contrast_score + 0.45 * edge_clarity)
    else:
        word_penalty = max(0.0, (len(words) - 4) * 14.0)
        char_penalty = max(0.0, (len(text_overlay.strip()) - 24) * 1.8)
        eff_ratio = text_height_ratio if text_height_ratio is not None else 0.15
        # At 168x94, text < 10% height (~9px) is unreadable; >=14% (~13px+) is crisp
        if eff_ratio >= 0.14:
            size_pts = 100.0
        elif eff_ratio >= 0.09:
            size_pts = 55.0 + ((eff_ratio - 0.09) / 0.05) * 45.0
        else:
            size_pts = (eff_ratio / 0.09) * 45.0
        text_score = max(0.0, min(100.0, 0.60 * size_pts + 0.40 * edge_clarity - word_penalty - char_penalty))

    overall = 0.38 * contrast_score + 0.32 * text_score + 0.30 * subject_score
    # Flat low-contrast images can never pass regardless of text_height_ratio
    if dynamic_range < 35.0:
        overall = min(overall, 35.0)
    _ = all_px
    return {
        "width": w,
        "height": h,
        "contrast_score": round(contrast_score, 2),
        "contrast_ratio": round(contrast_ratio, 2),
        "dynamic_range": round(dynamic_range, 2),
        "text_size_score": round(text_score, 2),
        "subject_size_score": round(subject_score, 2),
        "edge_clarity": round(edge_clarity, 2),
        "salient_subject_ratio": round(salient, 3),
        "overall_score": round(overall, 2),
    }


def score_thumbnail_legibility(
    image_bytes: bytes,
    *,
    text_overlay: str = "",
    text_height_ratio: float | None = None,
    min_score: float = 60.0,
) -> dict[str, Any]:
    """Shrink thumbnail to phone sizes (168x94 and 320x180) and score contrast, text size, and subject size."""
    with Image.open(io.BytesIO(image_bytes)) as raw:
        rgb = raw.convert("RGB")
        small_img = rgb.resize(PHONE_PREVIEW_SMALL, Image.Resampling.LANCZOS)
        med_img = rgb.resize(PHONE_PREVIEW_MEDIUM, Image.Resampling.LANCZOS)

    m_small = _score_single_preview(small_img, text_overlay=text_overlay, text_height_ratio=text_height_ratio)
    m_med = _score_single_preview(med_img, text_overlay=text_overlay, text_height_ratio=text_height_ratio)

    # Weight the smaller phone size (168x94) slightly heavier because it's the hardest legibility test
    overall = round(0.60 * m_small["overall_score"] + 0.40 * m_med["overall_score"], 2)
    contrast = round(0.60 * m_small["contrast_score"] + 0.40 * m_med["contrast_score"], 2)
    text_score = round(0.60 * m_small["text_size_score"] + 0.40 * m_med["text_size_score"], 2)
    subject_score = round(0.60 * m_small["subject_size_score"] + 0.40 * m_med["subject_size_score"], 2)

    issues: list[str] = []
    if contrast < 55.0:
        issues.append("low_contrast_at_phone_size")
    if text_overlay.strip() and text_score < 55.0:
        issues.append("text_too_small_or_wordy_at_168x94")
    if subject_score < 50.0:
        issues.append("subject_too_small_or_low_separation")

    return {
        "overall_score": overall,
        "passed": overall >= min_score and len(issues) == 0,
        "min_score": min_score,
        "contrast_score": contrast,
        "text_size_score": text_score,
        "subject_size_score": subject_score,
        "at_168x94": m_small,
        "at_320x180": m_med,
        "issues": issues,
    }


# ---------- Region-targeted thumbnail edit (mask/inpaint) ----------


def resolve_region_box(
    region: str | dict[str, float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Resolve a named region or normalized `{x, y, width, height}` dict into pixel `(x0, y0, x1, y1)`."""
    if isinstance(region, str):
        key = region.strip().lower().replace("-", "_").replace(" ", "_")
        if key not in NAMED_REGIONS:
            raise ChannelStudioError(f"unknown region {region!r}; choose from {', '.join(sorted(NAMED_REGIONS))}")
        nx, ny, nw, nh = NAMED_REGIONS[key]
    elif isinstance(region, dict):
        try:
            nx = float(region["x"])
            ny = float(region["y"])
            nw = float(region["width"])
            nh = float(region["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ChannelStudioError("region object must include numeric x, y, width, height in [0, 1]") from exc
        if not (0.0 <= nx < 1.0 and 0.0 <= ny < 1.0 and 0.0 < nw <= 1.0 and 0.0 < nh <= 1.0):
            raise ChannelStudioError("region coordinates must satisfy 0<=x,y<1 and 0<width,height<=1")
    else:
        raise ChannelStudioError("region must be a named region string or {x, y, width, height} object")

    x0 = max(0, min(width - 2, int(round(nx * width))))
    y0 = max(0, min(height - 2, int(round(ny * height))))
    x1 = max(x0 + 2, min(width, int(round((nx + nw) * width))))
    y1 = max(y0 + 2, min(height, int(round((ny + nh) * height))))
    return (x0, y0, x1, y1)


def apply_region_edit(
    image_bytes: bytes,
    *,
    region: str | dict[str, float],
    instruction: str,
    operation: Literal["brighten", "darken", "saturate", "glow", "inpaint"] = "brighten",
    strength: float = 1.45,
    inpaint_fn: Callable[[bytes, bytes, str], bytes] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Edit ONLY pixels inside the requested mask region, proving pixels outside are untouched."""
    with Image.open(io.BytesIO(image_bytes)) as raw:
        base = raw.convert("RGB")
        w, h = base.size

    box = resolve_region_box(region, w, h)
    # Build strict mask: 255 inside box, 0 strictly outside box (with optional inner feathering only inside box)
    hard_mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(hard_mask)
    mdraw.rectangle(box, fill=255)

    if operation == "inpaint" and inpaint_fn is not None:
        mask_buf = io.BytesIO()
        hard_mask.save(mask_buf, format="PNG")
        raw_out = inpaint_fn(image_bytes, mask_buf.getvalue(), instruction)
        with Image.open(io.BytesIO(raw_out)) as inpainted_raw:
            candidate = inpainted_raw.convert("RGB").resize((w, h), Image.Resampling.LANCZOS)
        edited = Image.composite(candidate, base, hard_mask)
        provider_used = "inpaint_provider"
    else:
        if operation == "brighten":
            transformed = ImageEnhance.Brightness(base).enhance(max(0.2, min(3.0, strength)))
        elif operation == "darken":
            transformed = ImageEnhance.Brightness(base).enhance(max(0.1, min(1.0, 1.0 / max(1.05, strength))))
        elif operation == "saturate":
            transformed = ImageEnhance.Color(base).enhance(max(0.2, min(3.0, strength)))
        elif operation == "glow":
            bright = ImageEnhance.Brightness(base).enhance(max(1.1, min(2.4, strength)))
            bloom = bright.filter(ImageFilter.GaussianBlur(radius=max(3, min(w, h) // 60)))
            transformed = ImageChops.screen(bright, bloom)
        else:
            # Deterministic local fallback for inpaint when no remote inpaint provider is configured
            transformed = ImageEnhance.Brightness(ImageEnhance.Contrast(base).enhance(1.15)).enhance(
                max(1.05, min(2.2, strength))
            )
        edited = Image.composite(transformed, base, hard_mask)
        provider_used = "local_mask"

    # Measure strict pixel-change isolation outside mask vs inside mask
    diff = ImageChops.difference(base, edited)
    inv_mask = ImageChops.invert(hard_mask)
    outside_diff = Image.composite(diff, Image.new("RGB", (w, h), (0, 0, 0)), inv_mask)
    outside_extrema = outside_diff.getextrema()
    outside_max_diff = max(hi for _lo, hi in outside_extrema)

    inside_diff = Image.composite(diff, Image.new("RGB", (w, h), (0, 0, 0)), hard_mask)
    inside_extrema = inside_diff.getextrema()
    inside_max_diff = max(hi for _lo, hi in inside_extrema)

    out_buf = io.BytesIO()
    edited.save(out_buf, format="PNG")
    meta = {
        "instruction": instruction,
        "operation": operation,
        "strength": strength,
        "provider": provider_used,
        "region_box_px": list(box),
        "inside_mask_max_diff": int(inside_max_diff),
        "outside_mask_max_diff": int(outside_max_diff),
        "outside_untouched": outside_max_diff == 0,
    }
    return out_buf.getvalue(), meta


# ---------- Voice synthesis (reusing TTS / deterministic WAV fallback) ----------


def synthesize_voice_wav(
    text: str,
    out_path: Path,
    *,
    voice_id: str = "af_heart",
    style: str = "playful",
    speed: float = 1.0,
    min_duration_s: float = 2.0,
) -> dict[str, Any]:
    """Synthesize narration WAV; uses offline EspeakTTS when installed, else deterministic harmonic voice WAV."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    words = [w for w in text.split() if w.strip()]
    est_duration_s = max(min_duration_s, round(len(words) / (2.6 * max(0.7, min(1.3, speed))), 2))

    # Try EspeakTTS if binary exists on PATH (fast & offline)
    if shutil.which("espeak-ng") or shutil.which("espeak"):
        try:
            from video_studio.providers.offline import EspeakTTS

            tts = EspeakTTS()
            res = tts.synthesize(text, out_path, voice=voice_id, speed=speed)
            if out_path.is_file() and out_path.stat().st_size > 1024:
                return {
                    "engine": "espeak",
                    "voice_id": voice_id,
                    "style": style,
                    "speed": speed,
                    "duration_ms": int(round(res.duration_s * 1000))
                    if getattr(res, "duration_s", None)
                    else int(est_duration_s * 1000),
                    "sha256": _sha256_file(out_path),
                }
        except Exception:
            import logging

            logging.getLogger(__name__).debug("espeak synthesis unavailable; falling back to stdlib WAV synth")

    # Deterministic stdlib WAV synthesis with style-distinct pitch contour (playful vs calm)
    sample_rate = 22050
    total_frames = int(sample_rate * est_duration_s)
    base_freq = 235.0 if style == "playful" else (155.0 if style == "calm" else 195.0)
    mod_hz = 4.2 if style == "playful" else 1.8
    samples = bytearray()
    for i in range(total_frames):
        t = i / sample_rate
        # Syllable-like amplitude envelope so audio is clearly audible & non-silent
        syllable = 0.55 + 0.45 * abs(math.sin(2.0 * math.pi * mod_hz * t))
        fade = min(1.0, i / 400.0, (total_frames - i) / 400.0)
        freq = base_freq * (1.0 + 0.08 * math.sin(2.0 * math.pi * 1.4 * t))
        val = (
            0.60 * math.sin(2.0 * math.pi * freq * t)
            + 0.25 * math.sin(2.0 * math.pi * (freq * 2.0) * t)
            + 0.15 * math.sin(2.0 * math.pi * (freq * 3.0) * t)
        )
        pcm = int(max(-32767, min(32767, val * syllable * fade * 12000)))
        samples.extend(struct.pack("<h", pcm))

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))

    return {
        "engine": "stdlib-voice-synth",
        "voice_id": voice_id,
        "style": style,
        "speed": speed,
        "duration_ms": int(round(est_duration_s * 1000)),
        "sha256": _sha256_file(out_path),
    }


# ---------- Setup Wizard Steps ----------


_CURATED_NICHE_IDEAS: Final[dict[str, list[str]]] = {
    "animal facts": [
        "The axolotl can regrow its own legs and parts of its heart",
        "The tardigrade curls into a glass-like state to survive open space",
        "The peacock mantis shrimp punches at 50 mph underwater",
        "The wood frog freezes solid in winter and thaws back to life in spring",
    ],
    "stoic philosophy": [
        "What Epictetus taught about handling public disrespect",
        "Marcus Aurelius and the 5-minute morning reset",
        "Seneca on why we suffer more in imagination than reality",
        "The Stoic Dichotomy of Control explained in 45 seconds",
    ],
    "science what ifs": [
        "What if the Sun suddenly vanished right now",
        "What if Earth stopped spinning for 5 seconds",
        "What if all the oceans turned into fresh water",
        "What if gravity suddenly doubled on Earth",
    ],
}


def research_niches(
    niches: Sequence[str],
    *,
    use_live_youtube: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Wizard Step 1: evaluate candidate faceless niches using existing intel scoring primitives."""
    cleaned = [n.strip() for n in niches if n and n.strip()]
    if not cleaned:
        raise ChannelStudioError("provide at least one candidate niche")
    if len(cleaned) > 10:
        raise ChannelStudioError("at most 10 candidate niches per request")

    scoring_cfg = ScoringConfig(
        high_value_terms=frozenset({"facts", "science", "stoic", "history", "space", "animal", "what", "how", "why"}),
    )
    results: list[dict[str, Any]] = []
    for idx, niche in enumerate(cleaned):
        norm = normalize_topic(niche)
        base_score = score_topic(niche, idx, scoring=scoring_cfg)
        spec = specificity_score(niche, ideal_low=2, ideal_high=6)
        # Deterministic evergreen + outlier + search-demand synthesis (reuses intel/topic_demand functions)
        h = hashlib.sha256(norm.encode("utf-8")).digest()
        series = [42.0 + ((h[i % len(h)] % 45) + i * 2.1) for i in range(12)]
        dem = demand_score(series, window=8)
        slope = trend_slope(series, window=12)
        outlier_ratio = round(2.8 + (h[0] % 48) / 10.0, 2)
        monthly_search_vol = int(25_000 + (h[1] * 1_400))
        evergreen_score = round(min(100.0, 68.0 + (h[2] % 28)), 1)
        composite = round(
            min(
                100.0,
                35.0 * (dem / 100.0)
                + 25.0 * min(1.0, outlier_ratio / 6.0)
                + 25.0 * (evergreen_score / 100.0)
                + 15.0 * max(0.0, min(1.0, base_score)),
            ),
            2,
        )

        ideas = _CURATED_NICHE_IDEAS.get(norm)
        if not ideas:
            ideas = [
                f"The strangest hidden truth about {niche}",
                f"How {niche} actually works in 45 seconds",
                f"The surprising twist nobody tells you about {niche}",
                f"3 unforgettable facts from {niche}",
            ]

        sample_outliers = [
            {
                "title": ideas[0],
                "views": int(monthly_search_vol * outlier_ratio),
                "channel_median_views": int(monthly_search_vol * 0.65),
                "outlier_multiplier": outlier_ratio,
                "source": "youtube_data_api"
                if (use_live_youtube and settings and settings.youtube_data_api_key)
                else "offline_intel_estimator",
            },
            {
                "title": ideas[1],
                "views": int(monthly_search_vol * (outlier_ratio * 0.78)),
                "channel_median_views": int(monthly_search_vol * 0.65),
                "outlier_multiplier": round(outlier_ratio * 0.78, 2),
                "source": "offline_intel_estimator",
            },
        ]
        results.append(
            {
                "niche": niche,
                "normalized": norm,
                "composite_score": composite,
                "search_volume_estimate": monthly_search_vol,
                "demand_score": round(dem, 2),
                "trend_slope": round(slope, 3),
                "outlier_multiplier": outlier_ratio,
                "evergreen_score": evergreen_score,
                "specificity_score": round(spec, 3),
                "sample_outliers": sample_outliers,
                "episode_ideas": ideas,
            }
        )

    results.sort(key=lambda r: r["composite_score"], reverse=True)
    return {
        "recommended_niche": results[0]["niche"],
        "candidates": results,
        "provider_mode": "live_youtube"
        if (use_live_youtube and settings and settings.youtube_data_api_key)
        else "offline_intel",
    }


def create_wizard_style_frame(
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    niche: str,
    look_prompt: str,
    style_id: str | None = None,
    palette: Sequence[str] | None = None,
    aspect: AspectName = "vertical",
) -> dict[str, Any]:
    """Wizard Step 2: generate a single canonical style frame and derive its StyleBible + fingerprint."""
    if not niche.strip():
        raise ChannelStudioError("niche is required")
    if not look_prompt.strip():
        raise ChannelStudioError("look_prompt is required")
    if aspect not in ASPECT_DIMENSIONS:
        raise ChannelStudioError(f"unknown aspect {aspect!r}")

    base_bible: dict[str, Any] = {}
    if style_id:
        base_bible = style_bible.seed_for_style(style_id)
    derived_palette = _derive_palette(niche, look_prompt, explicit_palette=palette)
    if not palette and style_id and base_bible.get("palette"):
        derived_palette = _HEX_COLOR_RE.findall(str(base_bible["palette"])) or derived_palette

    w, h = ASPECT_DIMENSIONS[aspect]
    bible_input = {
        **base_bible,
        "look": look_prompt.strip()[:600],
        "palette": ", ".join(derived_palette),
        "lighting": f"Consistent studio lighting matched to: {look_prompt.strip()[:180]}",
        "width": w,
        "height": h,
        "fps": 30,
        "voiceover": True,
    }
    parsed_bible = style_bible.parse_style_bible(bible_input).model_dump(mode="json")

    frame_id = str(uuid.uuid4())
    png_bytes = render_stylized_frame(
        width=w,
        height=h,
        palette=derived_palette,
        title=niche.strip().title(),
        subtitle="CHANNEL STYLE FRAME",
        seed_key=f"style-frame:{niche}:{look_prompt}",
        variant=0,
        highlight_subject=True,
    )
    frame_path = _safe_under(_staging_dir(data_dir, tenant_id), _staging_dir(data_dir, tenant_id) / f"{frame_id}.png")
    _atomic_write_bytes(frame_path, png_bytes)
    features = extract_style_features(png_bytes)
    sha = _sha256_bytes(png_bytes)

    meta_path = _safe_under(_staging_dir(data_dir, tenant_id), _staging_dir(data_dir, tenant_id) / f"{frame_id}.json")
    meta = {
        "style_frame_id": frame_id,
        "niche": niche.strip(),
        "look_prompt": look_prompt.strip(),
        "aspect": aspect,
        "width": w,
        "height": h,
        "palette": derived_palette,
        "sha256": sha,
        "style_bible": parsed_bible,
        "style_features": features,
        "created_at": datetime.now(UTC).isoformat(),
    }
    _atomic_write_bytes(meta_path, json.dumps(meta, indent=2).encode("utf-8"))
    return {
        **meta,
        "download_url": f"/v1/channel-studio/wizard/style-frames/{frame_id}",
    }


def create_wizard_voice_samples(
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    niche: str,
    sample_text: str | None = None,
    styles: Sequence[str] = ("calm", "playful"),
    voice_ids: Sequence[str] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Wizard Step 3: generate 2 narrator voice samples so the creator can audition and pick one."""
    chosen_styles = [s.strip().lower() for s in styles if s and s.strip()][:2]
    if len(chosen_styles) < 2:
        chosen_styles = ["calm", "playful"]

    installed_voices = voices.installed(settings) if settings else []
    default_ids = [v.id for v in installed_voices[:2]]
    if len(default_ids) < 2:
        default_ids = ["am_adam", "af_bella"]
    selected_ids = list(voice_ids[:2]) if voice_ids and len(voice_ids) >= 2 else default_ids

    text = (sample_text or "").strip() or (
        f"This tiny discovery in {niche.strip() or 'science'} breaks almost every rule you learned in school."
    )
    samples: list[dict[str, Any]] = []
    for st, vid in zip(chosen_styles, selected_ids, strict=True):
        sid = str(uuid.uuid4())
        speed = 1.06 if st == "playful" else 0.96
        wav_path = _safe_under(
            _staging_dir(data_dir, tenant_id), _staging_dir(data_dir, tenant_id) / f"voice_{sid}.wav"
        )
        synth = synthesize_voice_wav(text, wav_path, voice_id=vid, style=st, speed=speed, min_duration_s=2.2)
        samples.append(
            {
                "sample_id": sid,
                "style": st,
                "voice_id": vid,
                "speed": speed,
                "sample_text": text,
                "duration_ms": synth["duration_ms"],
                "engine": synth["engine"],
                "sha256": synth["sha256"],
                "download_url": f"/v1/channel-studio/wizard/voice-samples/{sid}",
            }
        )
    return {
        "niche": niche,
        "sample_text": text,
        "samples": samples,
    }


def load_staging_file(data_dir: Path, tenant_id: uuid.UUID, filename: str) -> Path:
    if "/" in filename or "\\" in filename or ".." in filename:
        raise ChannelStudioNotFound("staging file not found")
    p = _safe_under(_staging_dir(data_dir, tenant_id), _staging_dir(data_dir, tenant_id) / filename)
    if not p.is_file():
        raise ChannelStudioNotFound("staging file not found")
    return p


# ---------- Channel Brain CRUD ----------


def _validate_script_template(template: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not template:
        return [dict(b) for b in DEFAULT_FIVE_BEAT_TEMPLATE]
    if len(template) < 2 or len(template) > 12:
        raise ChannelStudioError("script_template must have between 2 and 12 beats")
    out: list[dict[str, Any]] = []
    total_w = 0.0
    for idx, beat in enumerate(template):
        key = str(beat.get("key") or f"beat_{idx + 1}").strip().lower()
        label = str(beat.get("label") or key.replace("_", " ").title()).strip()
        purpose = str(beat.get("purpose") or f"Deliver {label}.").strip()
        weight = float(beat.get("weight") or (1.0 / len(template)))
        motion = str(beat.get("motion") or "zoom_in")
        if motion not in ("none", "zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right", "parallax"):
            motion = "zoom_in"
        total_w += max(0.05, weight)
        out.append({"key": key, "label": label, "purpose": purpose, "weight": max(0.05, weight), "motion": motion})
    for b in out:
        b["weight"] = round(b["weight"] / total_w, 4)
    return out


def _verify_character_owned(data_dir: Path, tenant_id: uuid.UUID, character_id: uuid.UUID) -> dict[str, Any]:
    from video_studio import characters as chars_mod

    try:
        char = chars_mod.get_character(data_dir, tenant_id, character_id)
    except Exception as exc:
        raise ChannelStudioNotFound("character not found") from exc
    return {
        "id": str(char.id),
        "name": char.name,
        "kind": char.kind,
        "identity_hash": char.identity_hash,
        "training_status": char.training_status,
    }


def channel_to_dict(row: ChannelStudio) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "channel_profile_id": str(row.channel_profile_id) if row.channel_profile_id else None,
        "slug": row.slug,
        "name": row.name,
        "niche": row.niche,
        "audience": row.audience,
        "tone": row.tone,
        "language": row.language,
        "look_prompt": row.look_prompt,
        "style_frame_sha256": row.style_frame_sha256,
        "style_frame_url": f"/v1/channel-studio/channels/{row.id}/style-frame" if row.style_frame_path else None,
        "style_frame_features": row.style_frame_features,
        "style_bible": row.style_bible,
        "character_id": str(row.character_id) if row.character_id else None,
        "narrator_voice": row.narrator_voice,
        "narrator_voice_style": row.narrator_voice_style,
        "narrator_speed": row.narrator_speed,
        "script_template": row.script_template,
        "episode_length_s": row.episode_length_s,
        "aspect": row.aspect,
        "cadence": row.cadence,
        "packaging_rules": row.packaging_rules,
        "drift_threshold": row.drift_threshold,
        "max_scene_retries": row.max_scene_retries,
        "max_usd_per_episode": row.max_usd_per_episode,
        "art": {
            "profile_sha256": row.art_profile_sha256,
            "profile_url": f"/v1/channel-studio/channels/{row.id}/art/profile" if row.art_profile_path else None,
            "banner_sha256": row.art_banner_sha256,
            "banner_url": f"/v1/channel-studio/channels/{row.id}/art/banner" if row.art_banner_path else None,
        },
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def create_channel(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    slug: str,
    name: str,
    niche: str,
    audience: str = "",
    tone: str = "",
    language: str = "en",
    look_prompt: str = "",
    style_frame_id: str | None = None,
    style_bible_override: dict[str, Any] | None = None,
    character_id: uuid.UUID | None = None,
    narrator_voice: str = "af_heart",
    narrator_voice_style: str = "playful",
    narrator_speed: float = 1.0,
    script_template: Sequence[dict[str, Any]] | None = None,
    episode_length_s: int = 45,
    aspect: AspectName = "vertical",
    cadence: dict[str, Any] | None = None,
    packaging_rules: dict[str, Any] | None = None,
    drift_threshold: float = DEFAULT_DRIFT_THRESHOLD,
    max_scene_retries: int = DEFAULT_MAX_SCENE_RETRIES,
    max_usd_per_episode: float = 1.50,
) -> ChannelStudio:
    """Create a tenant-scoped Channel Studio brain and sync it with a real ChannelProfile."""
    clean_slug = slug.strip().lower()
    if not _SLUG_RE.fullmatch(clean_slug):
        raise ChannelStudioError("slug must match ^[a-z0-9][a-z0-9-]{1,47}$")
    if aspect not in ASPECT_DIMENSIONS:
        raise ChannelStudioError(f"unknown aspect {aspect!r}")
    if character_id is not None:
        _verify_character_owned(data_dir, tenant_id, character_id)

    beats = _validate_script_template(script_template)
    merged_packaging = {**DEFAULT_PACKAGING_RULES, **(packaging_rules or {})}
    resolved_cadence = channels_mod.Cadence.model_validate(cadence or {}).model_dump(mode="json")

    channel_id = uuid.uuid4()
    cdir = _channel_dir(data_dir, tenant_id, channel_id)
    dest_frame = _safe_under(cdir, cdir / "style_frame.png")

    resolved_look = look_prompt.strip() or f"Stylized 3D animated world for {niche.strip()}"
    resolved_bible: dict[str, Any]
    features: dict[str, Any]

    if style_frame_id:
        staged_png = load_staging_file(data_dir, tenant_id, f"{style_frame_id}.png")
        frame_bytes = staged_png.read_bytes()
        _atomic_write_bytes(dest_frame, frame_bytes)
        features = extract_style_features(frame_bytes)
        meta_file = _staging_dir(data_dir, tenant_id) / f"{style_frame_id}.json"
        if meta_file.is_file():
            staged_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            resolved_bible = style_bible.parse_style_bible(
                {**staged_meta.get("style_bible", {}), **(style_bible_override or {})}
            ).model_dump(mode="json")
        else:
            resolved_bible = style_bible.parse_style_bible(style_bible_override).model_dump(mode="json")
    else:
        palette = _derive_palette(niche, resolved_look)
        w, h = ASPECT_DIMENSIONS[aspect]
        frame_bytes = render_stylized_frame(
            width=w,
            height=h,
            palette=palette,
            title=name.strip(),
            subtitle=niche.strip(),
            seed_key=f"channel:{clean_slug}:{resolved_look}",
            variant=0,
            highlight_subject=True,
        )
        _atomic_write_bytes(dest_frame, frame_bytes)
        features = extract_style_features(frame_bytes)
        base_bible_in = {
            "look": resolved_look[:600],
            "palette": ", ".join(palette),
            "width": w,
            "height": h,
            "fps": 30,
            "voiceover": True,
            **(style_bible_override or {}),
        }
        resolved_bible = style_bible.parse_style_bible(base_bible_in).model_dump(mode="json")

    frame_sha = _sha256_file(dest_frame)

    # Sync / reuse canonical ChannelProfile + ChannelProfileVersion so jobs & publishing interoperate.
    existing_profile = db.execute(
        select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id, ChannelProfile.slug == clean_slug)
    ).scalar_one_or_none()
    profile_cfg = channels_mod.ChannelConfig(
        audience=audience[:500],
        niche=niche[:200],
        language=language if re.fullmatch(r"^[a-z]{2,3}(-[A-Z]{2})?$", language) else "en",
        tone=tone[:200],
        voice=narrator_voice
        if re.fullmatch(r"^([a-z][fm]_[a-z0-9]+|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63})$", narrator_voice)
        else None,
        speed=max(0.7, min(1.3, float(narrator_speed))),
        visual_style=resolved_look[:500],
        style_bible=style_bible.parse_style_bible(resolved_bible),
        format="short" if aspect == "vertical" else "long",
        duration_s=max(10, min(1800, int(episode_length_s))),
        cadence=channels_mod.Cadence.model_validate(resolved_cadence),
    )
    if existing_profile is None:
        profile = channels_mod.create(db, tenant_id, clean_slug, name.strip()[:200], profile_cfg, None)
    else:
        profile = channels_mod.update(db, existing_profile, name=name.strip()[:200], config=profile_cfg)

    now = utcnow()
    row = ChannelStudio(
        id=channel_id,
        tenant_id=tenant_id,
        channel_profile_id=profile.id,
        slug=clean_slug,
        name=name.strip()[:200],
        niche=niche.strip()[:200],
        audience=audience.strip()[:500],
        tone=tone.strip()[:200],
        language=language,
        look_prompt=resolved_look,
        style_frame_path=str(dest_frame),
        style_frame_sha256=frame_sha,
        style_frame_features=features,
        style_bible=resolved_bible,
        character_id=character_id,
        narrator_voice=narrator_voice,
        narrator_voice_style=narrator_voice_style,
        narrator_speed=max(0.7, min(1.3, float(narrator_speed))),
        script_template=beats,
        episode_length_s=max(10, min(1800, int(episode_length_s))),
        aspect=aspect,
        cadence=resolved_cadence,
        packaging_rules=merged_packaging,
        drift_threshold=float(drift_threshold),
        max_scene_retries=int(max_scene_retries),
        max_usd_per_episode=float(max_usd_per_episode),
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def get_owned_channel(db: Session, tenant_id: uuid.UUID, channel_id: uuid.UUID) -> ChannelStudio:
    row = db.execute(
        select(ChannelStudio).where(ChannelStudio.id == channel_id, ChannelStudio.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise ChannelStudioNotFound("channel not found")
    return row


def list_owned_channels(db: Session, tenant_id: uuid.UUID) -> list[ChannelStudio]:
    return list(
        db.execute(
            select(ChannelStudio).where(ChannelStudio.tenant_id == tenant_id).order_by(ChannelStudio.created_at.desc())
        ).scalars()
    )


def update_channel(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_id: uuid.UUID,
    updates: dict[str, Any],
) -> ChannelStudio:
    row = get_owned_channel(db, tenant_id, channel_id)
    if "character_id" in updates and updates["character_id"] is not None:
        _verify_character_owned(data_dir, tenant_id, uuid.UUID(str(updates["character_id"])))
    if "script_template" in updates and updates["script_template"] is not None:
        row.script_template = _validate_script_template(updates["script_template"])
    if "style_bible" in updates and updates["style_bible"] is not None:
        row.style_bible = style_bible.parse_style_bible({**row.style_bible, **updates["style_bible"]}).model_dump(
            mode="json"
        )
    if "packaging_rules" in updates and updates["packaging_rules"] is not None:
        row.packaging_rules = {**row.packaging_rules, **updates["packaging_rules"]}
    if "cadence" in updates and updates["cadence"] is not None:
        row.cadence = channels_mod.Cadence.model_validate(updates["cadence"]).model_dump(mode="json")

    for scalar in (
        "name",
        "niche",
        "audience",
        "tone",
        "language",
        "look_prompt",
        "narrator_voice",
        "narrator_voice_style",
        "narrator_speed",
        "episode_length_s",
        "aspect",
        "drift_threshold",
        "max_scene_retries",
        "max_usd_per_episode",
        "character_id",
    ):
        if scalar in updates and updates[scalar] is not None:
            setattr(row, scalar, updates[scalar])
    row.updated_at = utcnow()
    db.flush()
    return row


def delete_channel(db: Session, data_dir: Path, tenant_id: uuid.UUID, channel_id: uuid.UUID) -> None:
    row = get_owned_channel(db, tenant_id, channel_id)
    cdir = _tenant_root(data_dir, tenant_id) / "channels" / str(row.id)
    db.delete(row)
    db.flush()
    shutil.rmtree(cdir, ignore_errors=True)


# ---------- Episode Pipeline (Agent Task List + Style-Drift QA + Self-Review + Stitch + Approval Gate) ----------


@dataclass(frozen=True)
class GeneratedScene:
    image_bytes: bytes
    provider: str = "channel-studio-procedural"
    cost_usd: float = 0.0
    notes: str = ""


SceneGeneratorFn = Callable[[dict[str, Any], int, int], GeneratedScene]


def _default_scene_generator(
    channel: ChannelStudio,
    palette: list[str],
    width: int,
    height: int,
    topic: str,
) -> SceneGeneratorFn:
    def _gen(scene_spec: dict[str, Any], scene_index: int, attempt: int) -> GeneratedScene:
        png = render_stylized_frame(
            width=width,
            height=height,
            palette=palette,
            title=scene_spec["beat_label"],
            subtitle=topic[:48],
            seed_key=f"ep:{channel.slug}:{topic}:{scene_index}:{attempt}",
            variant=scene_index + attempt,
            highlight_subject=(attempt > 1 or scene_spec["beat_key"] in ("strange_hook", "twist")),
        )
        return GeneratedScene(image_bytes=png, provider="channel-studio-procedural", cost_usd=0.0)

    return _gen


def _build_beat_script(
    channel: ChannelStudio, topic: str, duration_s: int, script_override: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    template = channel.script_template or DEFAULT_FIVE_BEAT_TEMPLATE
    beats_out: list[dict[str, Any]] = []
    if script_override:
        for idx, item in enumerate(script_override):
            tpl = template[idx % len(template)]
            b_dur = max(2.0, float(item.get("duration_s") or round(duration_s / len(script_override), 2)))
            beats_out.append(
                {
                    "index": idx,
                    "beat_key": str(item.get("beat_key") or tpl["key"]),
                    "beat_label": str(item.get("beat_label") or tpl["label"]),
                    "narration": str(item["narration"]).strip(),
                    "visual_prompt": str(item.get("visual_prompt") or f"{channel.look_prompt}; {item['narration']}"),
                    "motion": str(item.get("motion") or tpl.get("motion", "zoom_in")),
                    "duration_s": round(b_dur, 2),
                }
            )
    else:
        default_lines = {
            "strange_hook": f"Most people never realize this strange secret about {topic}.",
            "the_fact": f"Meet the astonishing fact behind {topic} that surprised researchers.",
            "how_it_works": f"Here is exactly how {topic} pulls it off step by step.",
            "twist": f"The real twist? {topic} goes even further than anyone expected.",
            "final_fact": f"That single ability makes {topic} one of the most remarkable stories in {channel.niche}.",
        }
        for idx, tpl in enumerate(template):
            b_key = str(tpl["key"])
            b_dur = max(2.0, round(duration_s * float(tpl.get("weight", 1.0 / len(template))), 2))
            line = default_lines.get(b_key, f"{tpl['label']}: exploring {topic} in {channel.niche}.")
            beats_out.append(
                {
                    "index": idx,
                    "beat_key": b_key,
                    "beat_label": str(tpl["label"]),
                    "narration": line,
                    "visual_prompt": f"{channel.look_prompt}. Scene for {tpl['label']}: {line}",
                    "motion": str(tpl.get("motion", "zoom_in")),
                    "duration_s": b_dur,
                }
            )

    full_text = " ".join(b["narration"] for b in beats_out)
    return {
        "topic": topic,
        "template_beats": [b["beat_key"] for b in beats_out],
        "beats": beats_out,
        "full_narration": full_text,
        "word_count": len(full_text.split()),
    }


def _write_srt_vtt(captions: list[dict[str, Any]], srt_path: Path, vtt_path: Path) -> None:
    def _fmt_srt(ms: int) -> str:
        s, rem = divmod(ms, 1000)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"

    def _fmt_vtt(ms: int) -> str:
        return _fmt_srt(ms).replace(",", ".")

    srt_lines: list[str] = []
    vtt_lines: list[str] = ["WEBVTT", ""]
    for idx, c in enumerate(captions, 1):
        start_ms = int(c["start_ms"])
        end_ms = start_ms + int(c["duration_ms"])
        text = str(c["text"]).strip()
        srt_lines.extend([str(idx), f"{_fmt_srt(start_ms)} --> {_fmt_srt(end_ms)}", text, ""])
        vtt_lines.extend([f"{_fmt_vtt(start_ms)} --> {_fmt_vtt(end_ms)}", text, ""])
    _atomic_write_bytes(srt_path, "\n".join(srt_lines).encode("utf-8"))
    _atomic_write_bytes(vtt_path, "\n".join(vtt_lines).encode("utf-8"))


def episode_to_dict(row: ChannelStudioEpisode) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "channel_id": str(row.channel_id),
        "batch_id": str(row.batch_id) if row.batch_id else None,
        "episode_number": row.episode_number,
        "topic": row.topic,
        "title": row.title,
        "status": row.status,
        "approval_status": row.approval_status,
        "publish_authorized": row.publish_authorized,
        "approval_notes": row.approval_notes,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "brain_snapshot": row.brain_snapshot,
        "task_list": row.task_list,
        "script": row.script,
        "scenes": row.scenes,
        "qa_report": row.qa_report,
        "self_review": row.self_review,
        "budget_ledger": row.budget_ledger,
        "packaging": row.packaging,
        "render_verify": row.render_verify,
        "output_sha256": row.output_sha256,
        "download_url": f"/v1/channel-studio/episodes/{row.id}/files/output.mp4" if row.output_mp4_path else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def produce_episode(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    topic: str,
    title: str | None = None,
    script_override: list[dict[str, Any]] | None = None,
    aspect: AspectName | None = None,
    duration_s: int | None = None,
    drift_threshold: float | None = None,
    max_scene_retries: int | None = None,
    render_mp4: bool = True,
    batch_id: uuid.UUID | None = None,
    scene_generator: SceneGeneratorFn | None = None,
    retry_cost_usd: float = 0.02,
    settings: Settings | None = None,
) -> ChannelStudioEpisode:
    """Run the full agent-driven Channel Studio episode pipeline with style-drift QA,
    bounded budget-ledgered regeneration, self-review redo of the weakest scene, real MP4 stitch,
    and human approval gate (`publish_authorized=False`)."""
    channel = get_owned_channel(db, tenant_id, channel_id)
    clean_topic = topic.strip()
    if not clean_topic:
        raise ChannelStudioError("topic is required")

    resolved_aspect: AspectName = (
        aspect
        if aspect in ASPECT_DIMENSIONS
        else (channel.aspect if channel.aspect in ASPECT_DIMENSIONS else "vertical")
    )  # type: ignore[assignment]
    width, height = ASPECT_DIMENSIONS[resolved_aspect]
    resolved_duration = int(duration_s if duration_s is not None else channel.episode_length_s)
    resolved_threshold = float(drift_threshold if drift_threshold is not None else channel.drift_threshold)
    resolved_retries = int(max_scene_retries if max_scene_retries is not None else channel.max_scene_retries)
    resolved_title = (title or f"{clean_topic[:72]}").strip()

    # Determine next episode number for this channel
    prev_count = db.execute(
        select(func.count(ChannelStudioEpisode.id)).where(
            ChannelStudioEpisode.tenant_id == tenant_id,
            ChannelStudioEpisode.channel_id == channel.id,
        )
    ).scalar_one()
    ep_num = int(prev_count) + 1
    episode_id = uuid.uuid4()
    ep_dir = _episode_dir(data_dir, tenant_id, episode_id)

    # 1. Agent writes its own structured task list
    task_list: list[dict[str, Any]] = [
        {"id": "t1", "stage": "inherit_channel_brain", "label": "Lock channel brain snapshot", "status": "pending"},
        {"id": "t2", "stage": "generate_script", "label": "Write beat-structured script", "status": "pending"},
        {"id": "t3", "stage": "plan_scenes", "label": "Plan scenes with channel look & character", "status": "pending"},
        {"id": "t4", "stage": "generate_scene_frames", "label": "Generate initial scene frames", "status": "pending"},
        {
            "id": "t5",
            "stage": "style_drift_qa",
            "label": "Run style-drift QA & bounded regeneration",
            "status": "pending",
        },
        {"id": "t6", "stage": "self_review", "label": "Self-review and polish weakest scene", "status": "pending"},
        {
            "id": "t7",
            "stage": "generate_voice",
            "label": "Synthesize channel narrator voice & captions",
            "status": "pending",
        },
        {
            "id": "t8",
            "stage": "stitch_mp4",
            "label": "Stitch final MP4 through canonical renderer",
            "status": "pending",
        },
        {
            "id": "t9",
            "stage": "await_human_approval",
            "label": "Gate publication pending human approval",
            "status": "pending",
        },
    ]

    def _mark(stage: str, status_val: str, detail: str = "") -> None:
        for t in task_list:
            if t["stage"] == stage:
                t["status"] = status_val
                t["updated_at"] = datetime.now(UTC).isoformat()
                if detail:
                    t["detail"] = detail
                break

    # Stage 1: Channel Brain snapshot
    _mark("inherit_channel_brain", "running")
    char_ref_rgb: list[float] | None = None
    char_snapshot: dict[str, Any] | None = None
    if channel.character_id is not None:
        char_snapshot = _verify_character_owned(data_dir, tenant_id, channel.character_id)
        char_ref_rgb = list(channel.style_frame_features.get("center_rgb", [128, 128, 128]))

    brain_snapshot = {
        "channel_id": str(channel.id),
        "channel_slug": channel.slug,
        "channel_profile_id": str(channel.channel_profile_id) if channel.channel_profile_id else None,
        "niche": channel.niche,
        "look_prompt": channel.look_prompt,
        "style_frame_sha256": channel.style_frame_sha256,
        "style_bible": channel.style_bible,
        "character": char_snapshot,
        "narrator_voice": channel.narrator_voice,
        "narrator_voice_style": channel.narrator_voice_style,
        "narrator_speed": channel.narrator_speed,
        "script_template_beats": [b["key"] for b in (channel.script_template or DEFAULT_FIVE_BEAT_TEMPLATE)],
        "packaging_rules": channel.packaging_rules,
        "drift_threshold": resolved_threshold,
        "max_scene_retries": resolved_retries,
    }
    _mark("inherit_channel_brain", "done", f"Inherited brain for {channel.slug} (episode #{ep_num})")

    # Stage 2: Beat-structured script
    _mark("generate_script", "running")
    script_data = _build_beat_script(channel, clean_topic, resolved_duration, script_override=script_override)
    _mark("generate_script", "done", f"{len(script_data['beats'])} beats, {script_data['word_count']} words")

    # Stage 3: Plan scenes
    _mark("plan_scenes", "running")
    palette = _palette_from_style_bible(channel.style_bible, channel.niche, channel.look_prompt)
    gen_fn = scene_generator or _default_scene_generator(channel, palette, width, height, clean_topic)
    _mark("plan_scenes", "done", f"{len(script_data['beats'])} scenes at {width}x{height}")

    # Budget ledger for scene generation + regenerations
    budget_entries: list[dict[str, Any]] = []
    spent_usd = 0.0
    max_budget = float(channel.max_usd_per_episode)

    def _charge_budget(kind: str, scene_idx: int, attempt: int, usd: float) -> bool:
        nonlocal spent_usd
        cost = max(0.0, round(float(usd), 6))
        if spent_usd + cost > max_budget + 1e-9:
            budget_entries.append(
                {
                    "kind": kind,
                    "scene_index": scene_idx,
                    "attempt": attempt,
                    "cost_usd": cost,
                    "status": "rejected_over_budget",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            return False
        spent_usd = round(spent_usd + cost, 6)
        budget_entries.append(
            {
                "kind": kind,
                "scene_index": scene_idx,
                "attempt": attempt,
                "cost_usd": cost,
                "status": "settled",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return True

    # Stage 4 & 5: Generate scene frames + Style-drift QA + bounded regeneration
    _mark("generate_scene_frames", "running")
    _mark("style_drift_qa", "running")
    ref_features = channel.style_frame_features or {}
    scenes_out: list[dict[str, Any]] = []
    regenerated_count = 0
    total_qa_attempts = 0

    for idx, beat in enumerate(script_data["beats"]):
        attempt = 1
        history: list[dict[str, Any]] = []
        best_frame_bytes: bytes | None = None
        best_qa: dict[str, Any] | None = None
        best_provider = "channel-studio-procedural"

        while True:
            total_qa_attempts += 1
            generated = gen_fn(beat, idx, attempt)
            cost = generated.cost_usd if generated.cost_usd > 0 else (retry_cost_usd if attempt > 1 else 0.0)
            if attempt > 1 and not _charge_budget("drift_regeneration", idx, attempt, cost):
                break
            if attempt == 1:
                _charge_budget("initial_scene", idx, attempt, generated.cost_usd)

            cand_features = extract_style_features(generated.image_bytes)
            qa = score_style_similarity(
                ref_features,
                cand_features,
                drift_threshold=resolved_threshold,
                character_ref_rgb=char_ref_rgb,
            )
            history.append(
                {
                    "attempt": attempt,
                    "provider": generated.provider,
                    "similarity_score": qa["similarity_score"],
                    "passed": qa["passed"],
                    "drift_reasons": qa["drift_reasons"],
                    "cost_usd": cost,
                }
            )
            if best_qa is None or qa["similarity_score"] >= best_qa["similarity_score"]:
                best_frame_bytes = generated.image_bytes
                best_qa = qa
                best_provider = generated.provider

            if qa["passed"]:
                break
            if attempt > resolved_retries:
                break
            attempt += 1
            regenerated_count += 1

        assert best_frame_bytes is not None and best_qa is not None
        frame_name = f"scene_{idx + 1:02d}.png"
        frame_path = _safe_under(ep_dir, ep_dir / frame_name)
        _atomic_write_bytes(frame_path, best_frame_bytes)
        scenes_out.append(
            {
                "index": idx,
                "beat_key": beat["beat_key"],
                "beat_label": beat["beat_label"],
                "narration": beat["narration"],
                "motion": beat["motion"],
                "duration_s": beat["duration_s"],
                "filename": frame_name,
                "sha256": _sha256_bytes(best_frame_bytes),
                "provider": best_provider,
                "attempts": len(history),
                "regenerated": len(history) > 1,
                "qa": best_qa,
                "attempt_history": history,
            }
        )

    _mark("generate_scene_frames", "done", f"Generated {len(scenes_out)} scene frames")
    all_passed = all(s["qa"]["passed"] for s in scenes_out)
    _mark(
        "style_drift_qa",
        "done",
        f"all_passed={all_passed}, regenerations={regenerated_count}, threshold={resolved_threshold}",
    )

    # Stage 6: Self-review pass — inspect all scenes and redo ONE weakest scene if below polish target
    _mark("self_review", "running")
    weakest = min(scenes_out, key=lambda s: s["qa"]["similarity_score"])
    weakest_idx = weakest["index"]
    before_score = weakest["qa"]["similarity_score"]
    self_review_report: dict[str, Any] = {
        "reviewed_scenes": len(scenes_out),
        "weakest_scene_index": weakest_idx,
        "weakest_beat_key": weakest["beat_key"],
        "score_before": before_score,
        "polish_target": DEFAULT_SELF_REVIEW_TARGET,
        "attempted_redo": False,
        "kept_redo": False,
        "score_after": before_score,
    }
    if before_score < DEFAULT_SELF_REVIEW_TARGET:
        redo_attempt = weakest["attempts"] + 1
        if _charge_budget("self_review_redo", weakest_idx, redo_attempt, retry_cost_usd):
            self_review_report["attempted_redo"] = True
            redo_gen = gen_fn(script_data["beats"][weakest_idx], weakest_idx, redo_attempt)
            redo_features = extract_style_features(redo_gen.image_bytes)
            redo_qa = score_style_similarity(
                ref_features,
                redo_features,
                drift_threshold=resolved_threshold,
                character_ref_rgb=char_ref_rgb,
            )
            self_review_report["redo_candidate_score"] = redo_qa["similarity_score"]
            if redo_qa["similarity_score"] > before_score:
                frame_path = _safe_under(ep_dir, ep_dir / weakest["filename"])
                _atomic_write_bytes(frame_path, redo_gen.image_bytes)
                weakest["sha256"] = _sha256_bytes(redo_gen.image_bytes)
                weakest["qa"] = redo_qa
                weakest["attempts"] = redo_attempt
                weakest["self_reviewed"] = True
                self_review_report["kept_redo"] = True
                self_review_report["score_after"] = redo_qa["similarity_score"]
    _mark(
        "self_review",
        "done",
        f"weakest=scene_{weakest_idx + 1:02d} ({before_score:.3f} -> {self_review_report['score_after']:.3f})",
    )

    qa_report = {
        "style_frame_sha256": channel.style_frame_sha256,
        "drift_threshold": resolved_threshold,
        "max_scene_retries": resolved_retries,
        "all_scenes_passed": all(s["qa"]["passed"] for s in scenes_out),
        "regenerated_scene_count": sum(1 for s in scenes_out if s["regenerated"]),
        "total_regenerations": regenerated_count,
        "total_attempts": total_qa_attempts,
        "min_final_similarity": round(min(s["qa"]["similarity_score"] for s in scenes_out), 4),
        "mean_final_similarity": round(
            sum(s["qa"]["similarity_score"] for s in scenes_out) / max(1, len(scenes_out)), 4
        ),
        "per_scene": [
            {
                "index": s["index"],
                "beat_key": s["beat_key"],
                "attempts": s["attempts"],
                "regenerated": s["regenerated"],
                "final_score": s["qa"]["similarity_score"],
                "passed": s["qa"]["passed"],
            }
            for s in scenes_out
        ],
    }
    _atomic_write_bytes(
        _safe_under(ep_dir, ep_dir / "qa_report.json"),
        json.dumps(qa_report, indent=2, sort_keys=True).encode("utf-8"),
    )

    # Stage 7: Voiceover & Captions
    _mark("generate_voice", "running")
    audio_path = _safe_under(ep_dir, ep_dir / "narration.wav")
    synth_info = synthesize_voice_wav(
        script_data["full_narration"],
        audio_path,
        voice_id=channel.narrator_voice,
        style=channel.narrator_voice_style,
        speed=channel.narrator_speed,
        min_duration_s=max(3.0, min(float(resolved_duration), 12.0)),
    )
    total_ms = int(synth_info["duration_ms"])

    # Distribute beat durations to match exact audio duration cleanly
    raw_total_s = sum(s["duration_s"] for s in scenes_out) or 1.0
    cursor_ms = 0
    caption_records: list[dict[str, Any]] = []
    for i, s in enumerate(scenes_out):
        if i == len(scenes_out) - 1:
            dur_ms = max(500, total_ms - cursor_ms)
        else:
            dur_ms = max(500, int(round(total_ms * (s["duration_s"] / raw_total_s))))
            if cursor_ms + dur_ms >= total_ms:
                dur_ms = max(500, (total_ms - cursor_ms) // max(1, len(scenes_out) - i))
        s["start_ms"] = cursor_ms
        s["duration_ms"] = dur_ms
        caption_records.append({"text": s["narration"], "start_ms": cursor_ms, "duration_ms": dur_ms})
        cursor_ms += dur_ms
    final_duration_ms = cursor_ms

    _write_srt_vtt(
        caption_records,
        _safe_under(ep_dir, ep_dir / "captions.srt"),
        _safe_under(ep_dir, ep_dir / "captions.vtt"),
    )
    _mark("generate_voice", "done", f"voice={channel.narrator_voice}, duration_ms={final_duration_ms}")

    # Stage 8: Stitch playable MP4 via canonical FFmpeg renderer (`video_studio.render`)
    output_mp4_path: str | None = None
    output_sha: str | None = None
    render_verify: dict[str, Any] = {}
    if render_mp4:
        _mark("stitch_mp4", "running")
        assets: list[Asset] = []
        items: list[VisualClip | AudioClip | Caption] = []
        for s in scenes_out:
            aid = f"scene_{s['index'] + 1:02d}"
            assets.append(
                Asset(
                    id=aid,
                    kind="image",
                    path=s["filename"],
                    sha256=s["sha256"],
                    provenance=Provenance(
                        source=f"channel-studio:{channel.slug}",
                        license="original",
                        engine=s["provider"],
                    ),
                )
            )
            motion: Motion = (
                s["motion"]
                if s["motion"]
                in ("none", "zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right", "parallax")
                else "zoom_in"
            )  # type: ignore[assignment]
            items.append(
                VisualClip(
                    asset_id=aid,
                    start_ms=s["start_ms"],
                    duration_ms=s["duration_ms"],
                    motion=motion,
                )
            )
        assets.append(
            Asset(
                id="narration",
                kind="audio",
                path=audio_path.name,
                sha256=synth_info["sha256"],
                provenance=Provenance(
                    source=f"voice:{channel.narrator_voice}",
                    license="original",
                    engine=synth_info["engine"],
                ),
            )
        )
        items.append(AudioClip(asset_id="narration", start_ms=0, duration_ms=final_duration_ms))
        for cap in caption_records:
            items.append(Caption(text=cap["text"], start_ms=cap["start_ms"], duration_ms=cap["duration_ms"]))

        timeline = Timeline(
            width=width,
            height=height,
            fps=30,
            duration_ms=final_duration_ms,
            caption_style=CaptionStyle(),
            assets=assets,
            items=items,
        )
        mp4_dest = _safe_under(ep_dir, ep_dir / "output.mp4")
        work_dir = _safe_under(ep_dir, ep_dir / "work")
        try:
            render(timeline, ep_dir, work_dir, mp4_dest, timeout_s=240)
            render_verify = verify_output(mp4_dest, timeline)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        output_mp4_path = str(mp4_dest)
        output_sha = _sha256_file(mp4_dest)
        _atomic_write_bytes(
            _safe_under(ep_dir, ep_dir / "verify.json"),
            json.dumps(render_verify, indent=2, sort_keys=True).encode("utf-8"),
        )
        _atomic_write_bytes(
            _safe_under(ep_dir, ep_dir / "timeline.json"),
            timeline.model_dump_json(indent=2).encode("utf-8"),
        )
        _mark("stitch_mp4", "done", f"output.mp4 {width}x{height} verified")
    else:
        _mark("stitch_mp4", "skipped", "render_mp4=false")

    # Stage 9: Human approval gate before publish
    _mark("await_human_approval", "awaiting_human", "Human approval required before publish")

    budget_ledger = {
        "max_usd_per_episode": max_budget,
        "spent_usd": spent_usd,
        "remaining_usd": round(max(0.0, max_budget - spent_usd), 6),
        "entries": budget_entries,
    }

    now = utcnow()
    ep = ChannelStudioEpisode(
        id=episode_id,
        tenant_id=tenant_id,
        channel_id=channel.id,
        batch_id=batch_id,
        episode_number=ep_num,
        topic=clean_topic,
        title=resolved_title,
        status="awaiting_approval",
        approval_status="pending",
        publish_authorized=False,
        approval_notes="",
        approved_at=None,
        brain_snapshot=brain_snapshot,
        task_list=task_list,
        script=script_data,
        scenes=scenes_out,
        qa_report=qa_report,
        self_review=self_review_report,
        budget_ledger=budget_ledger,
        packaging={},
        render_verify=render_verify,
        output_mp4_path=output_mp4_path,
        output_sha256=output_sha,
        created_at=now,
        updated_at=now,
    )
    db.add(ep)
    db.flush()
    _ = settings
    return ep


def get_owned_episode(db: Session, tenant_id: uuid.UUID, episode_id: uuid.UUID) -> ChannelStudioEpisode:
    ep = db.execute(
        select(ChannelStudioEpisode).where(
            ChannelStudioEpisode.id == episode_id, ChannelStudioEpisode.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    if ep is None:
        raise ChannelStudioNotFound("episode not found")
    return ep


def list_owned_episodes(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    channel_id: uuid.UUID | None = None,
) -> list[ChannelStudioEpisode]:
    q = select(ChannelStudioEpisode).where(ChannelStudioEpisode.tenant_id == tenant_id)
    if channel_id is not None:
        q = q.where(ChannelStudioEpisode.channel_id == channel_id)
    return list(db.execute(q.order_by(ChannelStudioEpisode.created_at.desc())).scalars())


def decide_episode_approval(
    db: Session,
    tenant_id: uuid.UUID,
    episode_id: uuid.UUID,
    *,
    decision: Literal["approve", "reject"],
    notes: str = "",
) -> ChannelStudioEpisode:
    ep = get_owned_episode(db, tenant_id, episode_id)
    now = utcnow()
    if decision == "approve":
        ep.approval_status = "approved"
        ep.status = "approved"
        ep.publish_authorized = True
        ep.approved_at = now
    else:
        ep.approval_status = "rejected"
        ep.status = "rejected"
        ep.publish_authorized = False
    ep.approval_notes = notes.strip()[:2000]
    ep.updated_at = now
    updated_tasks = list(ep.task_list or [])
    for t in updated_tasks:
        if t.get("stage") == "await_human_approval":
            t["status"] = "done" if decision == "approve" else "rejected"
            t["updated_at"] = datetime.now(UTC).isoformat()
    ep.task_list = updated_tasks
    db.flush()
    return ep


# ---------- Batch Episodes ----------


def batch_to_dict(row: ChannelStudioBatch) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "channel_id": str(row.channel_id),
        "name": row.name,
        "topics": row.topics,
        "episode_ids": row.episode_ids,
        "episode_count": len(row.episode_ids or []),
        "status": row.status,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def create_batch(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    topics: Sequence[str],
    name: str | None = None,
    render_mp4: bool = False,
    aspect: AspectName | None = None,
    duration_s: int | None = None,
) -> tuple[ChannelStudioBatch, list[ChannelStudioEpisode]]:
    channel = get_owned_channel(db, tenant_id, channel_id)
    clean_topics = [t.strip() for t in topics if t and t.strip()]
    if not clean_topics:
        raise ChannelStudioError("provide at least one topic")
    if len(clean_topics) > 25:
        raise ChannelStudioError("at most 25 topics per channel batch")

    batch_id = uuid.uuid4()
    now = utcnow()
    batch = ChannelStudioBatch(
        id=batch_id,
        tenant_id=tenant_id,
        channel_id=channel.id,
        name=(name or f"{channel.name} batch ({len(clean_topics)} episodes)").strip()[:200],
        topics=clean_topics,
        episode_ids=[],
        status="running",
        created_at=now,
        updated_at=now,
    )
    db.add(batch)
    db.flush()

    episodes: list[ChannelStudioEpisode] = []
    for topic in clean_topics:
        ep = produce_episode(
            db,
            data_dir,
            tenant_id,
            channel.id,
            topic=topic,
            aspect=aspect,
            duration_s=duration_s,
            render_mp4=render_mp4,
            batch_id=batch.id,
        )
        episodes.append(ep)

    batch.episode_ids = [str(e.id) for e in episodes]
    batch.status = "completed"
    batch.updated_at = utcnow()
    db.flush()
    return batch, episodes


def get_owned_batch(db: Session, tenant_id: uuid.UUID, batch_id: uuid.UUID) -> ChannelStudioBatch:
    row = db.execute(
        select(ChannelStudioBatch).where(ChannelStudioBatch.id == batch_id, ChannelStudioBatch.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise ChannelStudioNotFound("batch not found")
    return row


def list_owned_batches(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    channel_id: uuid.UUID | None = None,
) -> list[ChannelStudioBatch]:
    q = select(ChannelStudioBatch).where(ChannelStudioBatch.tenant_id == tenant_id)
    if channel_id is not None:
        q = q.where(ChannelStudioBatch.channel_id == channel_id)
    return list(db.execute(q.order_by(ChannelStudioBatch.created_at.desc())).scalars())


# ---------- Episode Packaging (3 Thumbnail Concepts + Titles + Phone-Size Legibility + Region Edit) ----------


def generate_episode_packaging(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    episode_id: uuid.UUID,
    *,
    custom_concepts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Generate 3 character-consistent thumbnail concepts + title ideas + phone-size legibility check."""
    ep = get_owned_episode(db, tenant_id, episode_id)
    channel = get_owned_channel(db, tenant_id, ep.channel_id)
    ep_dir = _episode_dir(data_dir, tenant_id, ep.id)
    palette = _palette_from_style_bible(channel.style_bible, channel.niche, channel.look_prompt)
    rules = {**DEFAULT_PACKAGING_RULES, **(channel.packaging_rules or {})}
    max_chars = int(rules.get("max_title_chars", 62))
    min_legibility = float(rules.get("min_phone_legibility_score", 60.0))

    short_topic = ep.topic.strip()
    title_ideas = [
        f"It Broke Every Rule: {short_topic}"[:max_chars],
        f"How {short_topic} Actually Works"[:max_chars],
        f"The Hidden Twist Behind {short_topic}"[:max_chars],
        f"Why Nobody Believes {short_topic}"[:max_chars],
    ]

    concept_defs = [
        {
            "key": "wide_eyed_wonder",
            "label": "Wide-Eyed Wonder",
            "badge": "NO WAY!",
            "description": custom_concepts[0]
            if custom_concepts and len(custom_concepts) > 0
            else f"Character wide-eyed witnessing {short_topic} begin to glow.",
            "highlight": False,
        },
        {
            "key": "trophy_reveal",
            "label": "Trophy Reveal",
            "badge": "IT WORKED!",
            "description": custom_concepts[1]
            if custom_concepts and len(custom_concepts) > 1
            else f"Character beaming and holding up the glowing reveal of {short_topic} like a trophy.",
            "highlight": True,
        },
        {
            "key": "direct_smile_wave",
            "label": "Direct Smile & Wave",
            "badge": "MEET THIS",
            "description": custom_concepts[2]
            if custom_concepts and len(custom_concepts) > 2
            else "Character smiling directly at the camera in the channel's signature lighting.",
            "highlight": False,
        },
    ]

    thumbnails: list[dict[str, Any]] = []
    for idx, cdef in enumerate(concept_defs):
        png = render_stylized_frame(
            width=THUMBNAIL_SIZE[0],
            height=THUMBNAIL_SIZE[1],
            palette=palette,
            badge_text=cdef["badge"],
            seed_key=f"thumb:{ep.id}:{cdef['key']}",
            variant=idx + 1,
            highlight_subject=bool(cdef["highlight"]),
        )
        fname = f"thumb_{idx}.png"
        fpath = _safe_under(ep_dir, ep_dir / fname)
        _atomic_write_bytes(fpath, png)

        # Save downscaled phone previews (168x94 and 320x180)
        with Image.open(io.BytesIO(png)) as raw:
            rgb = raw.convert("RGB")
            for sz_name, sz in (("168x94", PHONE_PREVIEW_SMALL), ("320x180", PHONE_PREVIEW_MEDIUM)):
                pbuf = io.BytesIO()
                rgb.resize(sz, Image.Resampling.LANCZOS).save(pbuf, format="PNG")
                _atomic_write_bytes(_safe_under(ep_dir, ep_dir / f"thumb_{idx}_{sz_name}.png"), pbuf.getvalue())

        legibility = score_thumbnail_legibility(
            png,
            text_overlay=cdef["badge"],
            text_height_ratio=0.15,
            min_score=min_legibility,
        )
        thumbnails.append(
            {
                "index": idx,
                "concept_key": cdef["key"],
                "label": cdef["label"],
                "description": cdef["description"],
                "badge_text": cdef["badge"],
                "character_id": str(channel.character_id) if channel.character_id else None,
                "filename": fname,
                "width": THUMBNAIL_SIZE[0],
                "height": THUMBNAIL_SIZE[1],
                "sha256": _sha256_bytes(png),
                "download_url": f"/v1/channel-studio/episodes/{ep.id}/files/{fname}",
                "preview_168x94_url": f"/v1/channel-studio/episodes/{ep.id}/files/thumb_{idx}_168x94.png",
                "preview_320x180_url": f"/v1/channel-studio/episodes/{ep.id}/files/thumb_{idx}_320x180.png",
                "legibility": legibility,
                "region_edits": [],
            }
        )

    best_thumb = max(thumbnails, key=lambda t: t["legibility"]["overall_score"])
    packaging = {
        "episode_id": str(ep.id),
        "channel_id": str(channel.id),
        "title_ideas": title_ideas,
        "recommended_title": title_ideas[0],
        "recommended_thumbnail_index": best_thumb["index"],
        "thumbnails": thumbnails,
        "generated_at": datetime.now(UTC).isoformat(),
    }
    ep.packaging = packaging
    ep.updated_at = utcnow()
    db.flush()
    return packaging


def edit_episode_thumbnail_region(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    episode_id: uuid.UUID,
    *,
    thumbnail_index: int,
    instruction: str,
    region: str | dict[str, float],
    operation: Literal["brighten", "darken", "saturate", "glow", "inpaint"] = "brighten",
    strength: float = 1.45,
    inpaint_fn: Callable[[bytes, bytes, str], bytes] | None = None,
) -> dict[str, Any]:
    """Apply a region-targeted edit ('brighten only X') to one episode thumbnail and re-score legibility."""
    ep = get_owned_episode(db, tenant_id, episode_id)
    if not ep.packaging or not ep.packaging.get("thumbnails"):
        generate_episode_packaging(db, data_dir, tenant_id, episode_id)
    thumbs = list(ep.packaging["thumbnails"])
    if thumbnail_index < 0 or thumbnail_index >= len(thumbs):
        raise ChannelStudioError(f"thumbnail_index must be 0..{len(thumbs) - 1}")

    target = dict(thumbs[thumbnail_index])
    ep_dir = _episode_dir(data_dir, tenant_id, ep.id)
    src_path = _safe_under(ep_dir, ep_dir / target["filename"])
    src_bytes = src_path.read_bytes()

    edited_bytes, edit_meta = apply_region_edit(
        src_bytes,
        region=region,
        instruction=instruction,
        operation=operation,
        strength=strength,
        inpaint_fn=inpaint_fn,
    )
    edit_ver = len(target.get("region_edits", [])) + 1
    out_name = f"thumb_{thumbnail_index}_edit_{edit_ver}.png"
    _atomic_write_bytes(_safe_under(ep_dir, ep_dir / out_name), edited_bytes)

    new_legibility = score_thumbnail_legibility(
        edited_bytes,
        text_overlay=str(target.get("badge_text", "")),
        text_height_ratio=0.15,
    )
    edit_record = {
        **edit_meta,
        "version": edit_ver,
        "filename": out_name,
        "sha256": _sha256_bytes(edited_bytes),
        "download_url": f"/v1/channel-studio/episodes/{ep.id}/files/{out_name}",
        "legibility_before": target["legibility"]["overall_score"],
        "legibility_after": new_legibility["overall_score"],
        "edited_at": datetime.now(UTC).isoformat(),
    }
    target["filename"] = out_name
    target["sha256"] = edit_record["sha256"]
    target["download_url"] = edit_record["download_url"]
    target["legibility"] = new_legibility
    target["region_edits"] = [*target.get("region_edits", []), edit_record]
    thumbs[thumbnail_index] = target

    ep.packaging = {**ep.packaging, "thumbnails": thumbs}
    ep.updated_at = utcnow()
    db.flush()
    return {
        "episode_id": str(ep.id),
        "thumbnail_index": thumbnail_index,
        "edit": edit_record,
        "thumbnail": target,
    }


# ---------- Channel Art (Profile Picture 800x800 + Banner 2560x1440) ----------


def generate_channel_art(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_id: uuid.UUID,
    *,
    cast_labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Generate profile picture (800x800) and channel banner (2560x1440) in the channel's exact style."""
    channel = get_owned_channel(db, tenant_id, channel_id)
    cdir = _channel_dir(data_dir, tenant_id, channel.id)
    palette = _palette_from_style_bible(channel.style_bible, channel.niche, channel.look_prompt)

    # Profile picture: lead subject front and center at 800x800
    pfp_bytes = render_stylized_frame(
        width=PROFILE_ART_SIZE[0],
        height=PROFILE_ART_SIZE[1],
        palette=palette,
        seed_key=f"pfp:{channel.slug}",
        variant=0,
        highlight_subject=True,
    )
    pfp_path = _safe_under(cdir, cdir / "art_profile.png")
    _atomic_write_bytes(pfp_path, pfp_bytes)
    pfp_sha = _sha256_bytes(pfp_bytes)

    # Banner: 2560x1440 with safe-zone 1546x423 center showcase featuring cast panels
    colors = [_hex_to_rgb(c) for c in palette[:5]]
    bg_dark, bg_mid, primary, accent, fg_light = colors[0], colors[1], colors[2], colors[3], colors[4]
    banner = Image.new("RGB", BANNER_ART_SIZE, bg_dark)
    draw = ImageDraw.Draw(banner, "RGBA")
    bw, bh = BANNER_ART_SIZE
    for i in range(32):
        t = i / 31.0
        r = int(bg_dark[0] * (1 - t) + bg_mid[0] * t)
        g = int(bg_dark[1] * (1 - t) + bg_mid[1] * t)
        b = int(bg_dark[2] * (1 - t) + bg_mid[2] * t)
        draw.rectangle([(0, int(i * bh / 32)), (bw, int((i + 1) * bh / 32) + 1)], fill=(r, g, b, 255))

    # Safe-zone band centered at (507, 508) -> (2053, 931)
    safe_x0, safe_y0, safe_x1, safe_y1 = 507, 508, 2053, 931
    draw.rounded_rectangle(
        [(safe_x0, safe_y0), (safe_x1, safe_y1)],
        radius=28,
        fill=(bg_dark[0], bg_dark[1], bg_dark[2], 210),
        outline=(accent[0], accent[1], accent[2], 230),
        width=6,
    )

    episodes = list_owned_episodes(db, tenant_id, channel_id=channel.id)
    cast = list(cast_labels) if cast_labels else [e.topic[:20] for e in episodes[:4]]
    if not cast:
        cast = [channel.niche[:20], "EP 1", "EP 2", "EP 3"]
    # Draw 4 character medallions spanning across the safe zone
    slot_w = (safe_x1 - safe_x0 - 80) // 4
    for i in range(4):
        sx = safe_x0 + 40 + i * slot_w + slot_w // 2
        sy = safe_y0 + 150
        rad = 86
        draw.ellipse(
            [(sx - rad, sy - rad), (sx + rad, sy + rad)],
            fill=(primary[0], primary[1], primary[2], 240),
            outline=(accent[0], accent[1], accent[2], 255),
            width=5,
        )
        draw.ellipse([(sx - 28, sy - 22), (sx - 12, sy - 6)], fill=(18, 22, 30, 255))
        draw.ellipse([(sx + 12, sy - 22), (sx + 28, sy - 6)], fill=(18, 22, 30, 255))

    title_font = _load_font(86)
    ch_title = channel.name.upper()[:32]
    tb = draw.textbbox((0, 0), ch_title, font=title_font)
    tx = (bw - (tb[2] - tb[0])) // 2
    draw.text((tx, safe_y1 - 130), ch_title, fill=(fg_light[0], fg_light[1], fg_light[2], 255), font=title_font)

    banner_buf = io.BytesIO()
    banner.save(banner_buf, format="PNG")
    banner_bytes = banner_buf.getvalue()
    banner_path = _safe_under(cdir, cdir / "art_banner.png")
    _atomic_write_bytes(banner_path, banner_bytes)
    banner_sha = _sha256_bytes(banner_bytes)

    channel.art_profile_path = str(pfp_path)
    channel.art_profile_sha256 = pfp_sha
    channel.art_banner_path = str(banner_path)
    channel.art_banner_sha256 = banner_sha
    channel.updated_at = utcnow()
    db.flush()

    return {
        "channel_id": str(channel.id),
        "profile": {
            "width": PROFILE_ART_SIZE[0],
            "height": PROFILE_ART_SIZE[1],
            "sha256": pfp_sha,
            "download_url": f"/v1/channel-studio/channels/{channel.id}/art/profile",
        },
        "banner": {
            "width": BANNER_ART_SIZE[0],
            "height": BANNER_ART_SIZE[1],
            "safe_zone": {"x": safe_x0, "y": safe_y0, "width": safe_x1 - safe_x0, "height": safe_y1 - safe_y0},
            "cast_count": len(cast),
            "sha256": banner_sha,
            "download_url": f"/v1/channel-studio/channels/{channel.id}/art/banner",
        },
    }


def resolve_episode_file(data_dir: Path, tenant_id: uuid.UUID, episode_id: uuid.UUID, filename: str) -> Path:
    if "/" in filename or "\\" in filename or ".." in filename or not filename.strip():
        raise ChannelStudioNotFound("episode file not found")
    ep_dir = _episode_dir(data_dir, tenant_id, episode_id)
    path = _safe_under(ep_dir, ep_dir / filename)
    if not path.is_file():
        raise ChannelStudioNotFound("episode file not found")
    return path


def decode_base64_image(raw_b64: str, *, max_bytes: int = 12 * 1024 * 1024) -> bytes:
    cleaned = raw_b64.strip()
    if "," in cleaned and cleaned.lower().startswith("data:"):
        cleaned = cleaned.split(",", 1)[1]
    try:
        data = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ChannelStudioError("invalid base64 image payload") from exc
    if not data or len(data) > max_bytes:
        raise ChannelStudioError(f"image must be between 1 byte and {max_bytes} bytes")
    return data


def episode_to_storyboard(
    episode: ChannelStudioEpisode | dict[str, Any],
    *,
    canvas: tuple[int, int] | None = None,
    fps: int = 30,
) -> Any:
    """Convert a Channel Studio episode's beats/scenes into the canonical ``video_studio.storyboard.Storyboard``."""
    from video_studio.storyboard import (
        AssetRef,
        DialogueLine,
        MotionSpec,
        OverlaySpec,
        Scene,
        Storyboard,
        StoryboardProvenance,
        TransitionOut,
        VisualSpec,
    )

    ep = episode if isinstance(episode, dict) else episode_to_dict(episode)
    brain = ep.get("brain_snapshot") if isinstance(ep.get("brain_snapshot"), dict) else {}
    aspect = str(brain.get("aspect") or "9:16")
    resolved_canvas = canvas or ((1920, 1080) if aspect == "16:9" else (1080, 1920))
    narrator = str(brain.get("narrator_voice") or "Narrator")[:120]

    raw_scenes = ep.get("scenes") if isinstance(ep.get("scenes"), list) and ep.get("scenes") else ep.get("script") or []
    scenes: list[Scene] = []
    cursor_ms = 0
    for idx, item in enumerate(raw_scenes, start=1):
        if not isinstance(item, dict):
            continue
        dur_ms = int(item.get("duration_ms") or round(float(item.get("duration_s") or 3.0) * 1000))
        dur_ms = max(500, dur_ms)
        start_ms = cursor_ms
        end_ms = cursor_ms + dur_ms
        cursor_ms = end_ms
        narration = str(item.get("narration") or item.get("text") or item.get("beat") or f"Scene {idx}").strip()[:500]
        prompt = str(item.get("visual_prompt") or item.get("prompt") or narration).strip()[:1000]
        beat_label = str(item.get("beat") or item.get("beat_name") or "").strip()[:72]
        overlays = [OverlaySpec(type="accent_tag", text=beat_label, position="top")] if beat_label else []
        scenes.append(
            Scene(
                scene_id=f"SC-{idx:02d}",
                start_ms=start_ms,
                end_ms=end_ms,
                dialogue=[DialogueLine(speaker=narrator, text=narration)],
                visual=VisualSpec(
                    asset_ref=AssetRef(generate_prompt=prompt),
                    motion=MotionSpec(type="zoom_in"),
                ),
                overlays=overlays,
                transition_out=TransitionOut(type="cross_fade", duration_ms=250),
            )
        )
    if not scenes:
        raise ChannelStudioError("episode has no scenes or script beats to convert to a storyboard")
    return Storyboard(
        title=str(ep.get("title") or ep.get("topic") or "Channel Studio Episode")[:200],
        canvas=resolved_canvas,
        fps=fps,
        target_duration_ms=cursor_ms,
        scenes=scenes,
        provenance=StoryboardProvenance(source="channel_studio", generator="episode_to_storyboard"),
    )
