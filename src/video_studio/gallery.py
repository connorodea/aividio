"""First-party example gallery and remixable sample projects (task 09-006).

Provides a curated catalog of Video Studio-owned showcase projects across diverse
vertical-video categories, 100% verified first-party Asset Provenance (no third-party
platform media), deterministic 540x960 poster cards, 'Use this' job prefill payloads,
a 404-isolated SQLite WAL tenant remix workspace store, and playable 1080x1920@30fps
H.264+AAC MP4 rendering via the canonical Timeline renderer.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import uuid
import wave
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageStat
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from video_studio import captions, pilot, proc, render, templates, timeline, voices

ALLOWED_GALLERY_PROVENANCE_SOURCES: frozenset[str] = frozenset({"procedural", "tts", "video-studio-gallery"})

VisualMotif = Literal["orbital", "bars", "frame", "grid", "pulse", "waves"]

_SAFE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SECRET_SCRUB_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{6,}|\bghp_[A-Za-z0-9]{6,}|\bgithub_pat_[A-Za-z0-9_]{6,}|"
    r"\bAKIA[0-9A-Z]{12,}|\bwhsec_[A-Za-z0-9_-]{6,}|\b(?i:bearer)\s+[A-Za-z0-9._~+/=-]{6,})"
)
_PROHIBITED_PLATFORM_RE = re.compile(
    r"(?:https?://(?:www\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com|tiktok\.com|vm\.tiktok\.com|"
    r"instagram\.com|instagr\.am|twitter\.com|x\.com|t\.co|vimeo\.com|twitch\.tv|clips\.twitch\.tv|"
    r"reddit\.com|redd\.it|v\.redd\.it|facebook\.com|fb\.watch)\b|"
    r"\b(?:youtube\.com|youtu\.be|tiktok\.com|instagram\.com|twitter\.com|x\.com|vimeo\.com|"
    r"twitch\.tv|reddit\.com|redd\.it|facebook\.com|fb\.watch)\b)",
    re.IGNORECASE,
)
_PROHIBITED_SOURCE_NAMES: frozenset[str] = frozenset(
    {
        "youtube",
        "tiktok",
        "instagram",
        "twitter",
        "x",
        "vimeo",
        "twitch",
        "reddit",
        "facebook",
    }
)


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def _scrub_secrets(text: str) -> str:
    if not text:
        return ""
    return _SECRET_SCRUB_RE.sub("[REDACTED]", str(text))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


# ---------------------------------------------------------------------------
# Exceptions & Guardrails
# ---------------------------------------------------------------------------


class GalleryError(ValueError):
    """Base validation or provenance error for gallery samples and remixes (HTTP 422)."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        if status_code is not None:
            self.status_code = status_code
        super().__init__(_scrub_secrets(message))


class GalleryNotFoundError(GalleryError):
    """Raised when a sample or tenant remix draft is missing or cross-tenant (HTTP 404)."""

    status_code: int = 404


class _GalleryBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            for err in exc.errors():
                cause = err.get("ctx", {}).get("error")
                if isinstance(cause, GalleryError):
                    raise cause from None
            raise GalleryError(_scrub_secrets(str(exc))) from None


def validate_tenant_id(tenant_id: str) -> str:
    """Enforce a safe non-empty tenant identifier with zero path traversal or control bytes."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise GalleryError("tenant_id must be a non-empty string")
    if (
        tenant_id.strip() != tenant_id
        or any(ch.isspace() for ch in tenant_id)
        or ".." in tenant_id
        or "/" in tenant_id
        or "\\" in tenant_id
        or "\x00" in tenant_id
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in tenant_id)
        or len(tenant_id) > 128
    ):
        raise GalleryError("invalid tenant_id")
    return tenant_id


def _guard_first_party_text(value: Any, *, field_name: str) -> None:
    if value is None:
        return
    if isinstance(value, str):
        if _PROHIBITED_PLATFORM_RE.search(value):
            raise GalleryError(
                f"{field_name} references a prohibited third-party platform URL or domain per docs/MEDIA_RIGHTS.md"
            )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _guard_first_party_text(k, field_name=f"{field_name}.key")
            _guard_first_party_text(v, field_name=f"{field_name}.{k}")
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _guard_first_party_text(item, field_name=f"{field_name}[{idx}]")


def validate_first_party_provenance(prov: timeline.Provenance, *, label: str = "provenance") -> None:
    """Verify that a Provenance record is strictly first-party owned and clear of third-party rips."""
    src = (prov.source or "").strip()
    lic = (prov.license or "").strip()
    auth = (prov.author or "").strip()
    if not src or src.lower() in _PROHIBITED_SOURCE_NAMES or src not in ALLOWED_GALLERY_PROVENANCE_SOURCES:
        allowed = ", ".join(sorted(ALLOWED_GALLERY_PROVENANCE_SOURCES))
        raise GalleryError(
            f"{label}.source {src!r} is not permitted; gallery assets must use first-party sources ({allowed})"
        )
    if not lic:
        raise GalleryError(f"{label}.license must be non-empty")
    if not auth:
        raise GalleryError(f"{label}.author must be non-empty")
    if prov.url:
        _guard_first_party_text(prov.url, field_name=f"{label}.url")


# ---------------------------------------------------------------------------
# Sample Gallery Models & Curated First-Party Catalog
# ---------------------------------------------------------------------------


class GallerySceneSpec(_GalleryBaseModel):
    """One deterministic scene in a first-party gallery showcase project."""

    scene_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    heading: str = Field(min_length=2, max_length=80)
    narration_text: str = Field(min_length=8, max_length=320)
    visual_motif: VisualMotif = "orbital"
    visual_description: str = Field(min_length=6, max_length=180)
    duration_ms: int = Field(default=2400, ge=800, le=20000)


class GallerySample(_GalleryBaseModel):
    """Curated first-party Video Studio showcase project ready to preview or remix."""

    sample_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    title: str = Field(min_length=3, max_length=100)
    category: str = Field(pattern=r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
    topic: str = Field(min_length=5, max_length=240)
    summary: str = Field(min_length=10, max_length=280)
    template_id: str
    voice_id: str
    palette: tuple[str, str, str]
    scenes: list[GallerySceneSpec] = Field(min_length=2, max_length=12)
    provenance: timeline.Provenance

    @model_validator(mode="after")
    def _check_colors(self) -> GallerySample:
        for hex_col in self.palette:
            if not _HEX_COLOR_RE.match(hex_col):
                raise GalleryError(f"invalid hex palette color {hex_col!r}")
        return self

    @property
    def duration_target_s(self) -> int:
        return max(3, round(sum(s.duration_ms for s in self.scenes) / 1000))

    def formatted_script(self) -> str:
        return "\n\n".join(f"[visual: {sc.visual_description}]\n{sc.narration_text}" for sc in self.scenes)


def validate_gallery_sample(sample: GallerySample) -> GallerySample:
    """Validate template, Kokoro voice, provenance, scene structure, and media-rights compliance."""
    if not _SAFE_SLUG_RE.match(sample.sample_id):
        raise GalleryError(f"invalid sample_id {sample.sample_id!r}")
    if sample.template_id not in templates.TEMPLATES:
        valid = ", ".join(sorted(templates.TEMPLATES))
        raise GalleryError(f"unknown template_id {sample.template_id!r}; valid ids: {valid}")
    if voices.parse_voice_id(sample.voice_id) is None:
        raise GalleryError(f"invalid Kokoro voice_id {sample.voice_id!r}")

    validate_first_party_provenance(sample.provenance, label=f"sample({sample.sample_id}).provenance")
    _guard_first_party_text(
        {
            "title": sample.title,
            "topic": sample.topic,
            "summary": sample.summary,
            "scenes": [sc.model_dump() for sc in sample.scenes],
        },
        field_name=f"sample({sample.sample_id})",
    )
    if len(sample.scenes) < 2:
        raise GalleryError("gallery sample must contain at least 2 scenes")
    return sample


_FIRST_PARTY_PROV = timeline.Provenance(
    source="video-studio-gallery",
    license="CC0-1.0-first-party",
    author="Video Studio Editorial",
)

GALLERY_SAMPLES: dict[str, GallerySample] = {
    s.sample_id: validate_gallery_sample(s)
    for s in (
        GallerySample(
            sample_id="stem-thermohaline-conveyor",
            title="Deep Ocean Conveyor Belt",
            category="stem_explainer",
            topic="How deep ocean currents regulate planetary heat transport",
            summary="Three-scene science explainer pairing procedural ocean circulation visuals with cinematic pacing.",
            template_id="cinematic",
            voice_id="am_michael",
            palette=("#081C34", "#0F4C75", "#38BDF8"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="polar-sink",
                    heading="Polar Brine Sink",
                    narration_text=(
                        "Freezing polar winds leave salt behind, making cold surface water "
                        "dense enough to plunge miles deep."
                    ),
                    visual_motif="waves",
                    visual_description="procedural deep-blue convection arcs descending from polar ice shelves",
                    duration_ms=2600,
                ),
                GallerySceneSpec(
                    scene_id="abyssal-flow",
                    heading="Abyssal Transit",
                    narration_text=(
                        "That dense bottom current glides southward along ocean basins, "
                        "moving more water than every river combined."
                    ),
                    visual_motif="orbital",
                    visual_description="luminous cyan flow lines sweeping across dark bathymetric contours",
                    duration_ms=2600,
                ),
                GallerySceneSpec(
                    scene_id="upwelling-loop",
                    heading="Upwelling Return",
                    narration_text=(
                        "Centuries later, nutrient-rich water rises into sunlit tropics "
                        "and completes the planetary heat loop."
                    ),
                    visual_motif="waves",
                    visual_description="warm amber and teal upwelling currents closing the global loop",
                    duration_ms=2400,
                ),
            ],
        ),
        GallerySample(
            sample_id="founder-cohort-retention",
            title="Why Net Retention Beats Ad Spend",
            category="founder_metrics",
            topic="How compounding cohort retention outpaces paid acquisition",
            summary="Crisp metric breakdown with bold typography and procedural bar-chart progressions.",
            template_id="bold",
            voice_id="af_heart",
            palette=("#111827", "#1E3A8A", "#F59E0B"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="leaky-bucket",
                    heading="The Leaky Funnel Trap",
                    narration_text=(
                        "Pouring budget into top-of-funnel acquisition stalls fast when "
                        "monthly churn quietly drains forty percent."
                    ),
                    visual_motif="bars",
                    visual_description="procedural amber vs slate cohort bars illustrating early churn decay",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="expansion-curve",
                    heading="Flattening the Curve",
                    narration_text=(
                        "Lifting ninety-day retention by fifteen points turns every past "
                        "cohort into a compounding revenue layer."
                    ),
                    visual_motif="bars",
                    visual_description="stacked ascending retention bands locking into a steady baseline",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="focus-metric",
                    heading="One Weekly Habit",
                    narration_text=(
                        "Instrument time-to-first-value before scaling spend so growth "
                        "stacks instead of resetting each quarter."
                    ),
                    visual_motif="grid",
                    visual_description="clean KPI scorecard highlighting activation velocity",
                    duration_ms=2400,
                ),
            ],
        ),
        GallerySample(
            sample_id="history-movable-type",
            title="Sixty Days Inside Mainz, 1450",
            category="history_micro_story",
            topic="How oil-based ink and lead alloy unlocked movable type",
            summary="Warm 16mm-inspired historical micro-story about metallurgy and printing precision.",
            template_id="vintage-film",
            voice_id="bm_george",
            palette=("#261710", "#4A2C18", "#F4D06F"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="water-ink-problem",
                    heading="Why Woodblocks Smeared",
                    narration_text=(
                        "Water-based Medieval inks beaded right off metal stamps, "
                        "leaving blotchy pages nobody could read."
                    ),
                    visual_motif="frame",
                    visual_description="warm parchment frame with geometric metal type matrices",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="alloy-breakthrough",
                    heading="Lead, Tin, and Antimony",
                    narration_text=(
                        "Blending antimony into lead and tin expanded slightly on cooling, "
                        "casting razor-sharp reusable letters."
                    ),
                    visual_motif="frame",
                    visual_description="golden cross-section of precision hand-cast type slugs",
                    duration_ms=2600,
                ),
                GallerySceneSpec(
                    scene_id="linseed-varnish",
                    heading="Varnish Changed Everything",
                    narration_text=(
                        "Pairing that alloy with walnut-oil varnish printed crisp folio "
                        "sheets ten times faster overnight."
                    ),
                    visual_motif="orbital",
                    visual_description="concentric press impression rings radiating across cream stock",
                    duration_ms=2400,
                ),
            ],
        ),
        GallerySample(
            sample_id="devtools-blue-green-cutover",
            title="Zero-Downtime Schema Rollouts",
            category="devtools_changelog",
            topic="Expand-and-contract database migrations without maintenance windows",
            summary="Minimalist engineering walkthrough showing dual-write expand-and-contract deploys.",
            template_id="minimal",
            voice_id="af_sky",
            palette=("#0B132B", "#1C2541", "#5BC0BE"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="expand-column",
                    heading="Phase 1: Additive Expand",
                    narration_text=(
                        "Never rename a live column in place; add the nullable target "
                        "column first while old readers keep running."
                    ),
                    visual_motif="grid",
                    visual_description="crisp architectural grid showing side-by-side schema columns",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="backfill-dual-write",
                    heading="Phase 2: Batched Backfill",
                    narration_text=(
                        "Dual-write new rows and backfill historical records in throttled "
                        "batches so replication lag stays flat."
                    ),
                    visual_motif="grid",
                    visual_description="teal progress blocks filling evenly across partitioned shards",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="contract-cleanly",
                    heading="Phase 3: Safe Contract",
                    narration_text=(
                        "Once every service reads the new column cleanly, drop the legacy field in a separate release."
                    ),
                    visual_motif="pulse",
                    visual_description="minimal emerald check signal over zero-error latency trace",
                    duration_ms=2300,
                ),
            ],
        ),
        GallerySample(
            sample_id="productivity-attention-residue",
            title="The Twenty-Minute Slack Tax",
            category="productivity_myth_buster",
            topic="Why quick message checks fragment deep cognitive work",
            summary="High-energy karaoke-caption myth-buster explaining attention residue in knowledge work.",
            template_id="karaoke",
            voice_id="af_bella",
            palette=("#1A103C", "#3B1E6D", "#FFE600"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="thirty-second-myth",
                    heading="Just Thirty Seconds?",
                    narration_text=(
                        "Glancing at one chat notification takes ten seconds on the clock, "
                        "yet leaves half your working memory behind."
                    ),
                    visual_motif="pulse",
                    visual_description="electric yellow pulse rings interrupted by sharp vertical cuts",
                    duration_ms=2400,
                ),
                GallerySceneSpec(
                    scene_id="residue-cost",
                    heading="Attention Residue",
                    narration_text=(
                        "Cognitive labs call that hangover attention residue: reloading "
                        "full problem context averages eighteen minutes."
                    ),
                    visual_motif="bars",
                    visual_description="contrasting fragmented blocks vs uninterrupted focus blocks",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="batched-windows",
                    heading="Batch Comms Twice Daily",
                    narration_text=(
                        "Protect two ninety-minute maker blocks and check messages on the boundary, never mid-thought."
                    ),
                    visual_motif="orbital",
                    visual_description="focused golden timer arc completing a ninety-minute block",
                    duration_ms=2300,
                ),
            ],
        ),
        GallerySample(
            sample_id="wellness-ultradian-cycles",
            title="Work With Your Ninety-Minute Brain",
            category="science_wellness",
            topic="How ultradian alertness cycles govern daytime focus and recovery",
            summary="Calm pastel-toned explainer on ninety-minute focus waves and deliberate rest.",
            template_id="calm",
            voice_id="af_nicole",
            palette=("#132A2E", "#1F4E5B", "#A7F3D0"),
            provenance=_FIRST_PARTY_PROV,
            scenes=[
                GallerySceneSpec(
                    scene_id="daytime-waves",
                    heading="Daytime Cycles",
                    narration_text=(
                        "Your brain runs ninety-minute alertness waves all day long, "
                        "mirroring the stages of nighttime sleep."
                    ),
                    visual_motif="waves",
                    visual_description="gentle mint sine waves breathing over deep slate-teal canvas",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="trough-signal",
                    heading="Read the Trough",
                    narration_text=(
                        "Restlessness at minute eighty is a biological trough signaling "
                        "recovery, not a personal willpower failure."
                    ),
                    visual_motif="orbital",
                    visual_description="soft concentric rings settling toward a calm center point",
                    duration_ms=2500,
                ),
                GallerySceneSpec(
                    scene_id="ten-minute-reset",
                    heading="Unfocused Reset",
                    narration_text=(
                        "Step outside for ten quiet minutes without screens so the next "
                        "focus wave climbs back to peak clarity."
                    ),
                    visual_motif="waves",
                    visual_description="warm horizon glow rising across tranquil teal waterlines",
                    duration_ms=2400,
                ),
            ],
        ),
    )
}


def list_gallery_samples(
    *,
    category: str | None = None,
    template_id: str | None = None,
) -> list[dict[str, Any]]:
    """List curated first-party gallery samples with optional category or template filtering."""
    out: list[dict[str, Any]] = []
    for sample in GALLERY_SAMPLES.values():
        if category is not None and sample.category != category:
            continue
        if template_id is not None and sample.template_id != template_id:
            continue
        out.append(
            {
                "sample_id": sample.sample_id,
                "title": sample.title,
                "category": sample.category,
                "topic": sample.topic,
                "summary": sample.summary,
                "template_id": sample.template_id,
                "voice_id": sample.voice_id,
                "duration_target_s": sample.duration_target_s,
                "scene_count": len(sample.scenes),
                "palette": list(sample.palette),
                "provenance": sample.provenance.model_dump(),
            }
        )
    return out


def sample_detail_dict(sample: GallerySample) -> dict[str, Any]:
    """Serialize a GallerySample with full scene specs, formatted script, and first-party provenance."""
    tpl = templates.get_template(sample.template_id)
    return {
        "sample_id": sample.sample_id,
        "title": sample.title,
        "category": sample.category,
        "topic": sample.topic,
        "summary": sample.summary,
        "template_id": sample.template_id,
        "voice_id": sample.voice_id,
        "duration_target_s": sample.duration_target_s,
        "scene_count": len(sample.scenes),
        "palette": list(sample.palette),
        "scenes": [sc.model_dump() for sc in sample.scenes],
        "script": sample.formatted_script(),
        "caption_style": tpl.caption_style.model_dump(),
        "provenance": sample.provenance.model_dump(),
    }


def get_gallery_sample(sample_id: str) -> GallerySample:
    """Return a validated first-party GallerySample by ID, or raise GalleryNotFoundError (404)."""
    if not isinstance(sample_id, str) or sample_id not in GALLERY_SAMPLES:
        raise GalleryNotFoundError(f"gallery sample {sample_id!r} not found")
    return GALLERY_SAMPLES[sample_id]


# ---------------------------------------------------------------------------
# Procedural Scene & Poster Artwork Generator (100% First-Party PIL + NumPy)
# ---------------------------------------------------------------------------


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(render.FONT_PATH), max(12, int(size)))


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, max_w: int, draw: ImageDraw.ImageDraw) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines = [words[0]]
    for word in words[1:]:
        candidate = f"{lines[-1]} {word}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_w:
            lines[-1] = candidate
        else:
            lines.append(word)
    return lines


def _draw_procedural_canvas(
    *,
    width: int,
    height: int,
    palette: tuple[str, str, str],
    motif: VisualMotif,
    heading: str,
    sublabel: str,
    category_badge: str,
    scene_index: int = 0,
    scene_total: int = 1,
) -> Image.Image:
    c_top = np.array(_hex_to_rgb(palette[0]), dtype=np.float32)
    c_bot = np.array(_hex_to_rgb(palette[1]), dtype=np.float32)
    accent = _hex_to_rgb(palette[2])

    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None, None]
    grad = np.clip((1.0 - ys) * c_top + ys * c_bot, 0, 255).astype(np.uint8)
    rgb = np.broadcast_to(grad, (height, width, 3)).copy()
    img = Image.fromarray(rgb, mode="RGB")
    draw = ImageDraw.Draw(img)

    cx, cy = width // 2, int(height * 0.43)
    scale = width / 1080.0
    lw = max(2, round(5 * scale))

    if motif == "orbital":
        for idx, r_ratio in enumerate((0.14, 0.24, 0.34)):
            rad = round(width * r_ratio) + scene_index * round(12 * scale)
            col = accent if idx == 1 else tuple(min(255, int(v * 0.72 + 45)) for v in accent)
            draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=col, width=lw)
        draw.ellipse(
            [cx - round(22 * scale), cy - round(22 * scale), cx + round(22 * scale), cy + round(22 * scale)],
            fill=accent,
        )
    elif motif == "bars":
        n_bars = 5
        bar_w = round(92 * scale)
        gap = round(34 * scale)
        total_w = n_bars * bar_w + (n_bars - 1) * gap
        x0 = cx - total_w // 2
        base_y = cy + round(220 * scale)
        heights = (0.35, 0.52, 0.68, 0.84, 1.0)
        for b_idx, h_fac in enumerate(heights):
            bh = round(360 * scale * h_fac)
            bx = x0 + b_idx * (bar_w + gap)
            fill_c = accent if b_idx >= 3 - (scene_index % 2) else (45, 72, 115)
            draw.rounded_rectangle([bx, base_y - bh, bx + bar_w, base_y], radius=round(14 * scale), fill=fill_c)
    elif motif == "frame":
        pad = round(84 * scale)
        draw.rounded_rectangle(
            [pad, round(height * 0.18), width - pad, round(height * 0.68)],
            radius=round(28 * scale),
            outline=accent,
            width=lw,
        )
        inner = pad + round(28 * scale)
        draw.rounded_rectangle(
            [inner, round(height * 0.18) + round(28 * scale), width - inner, round(height * 0.68) - round(28 * scale)],
            radius=round(18 * scale),
            outline=(235, 220, 185),
            width=max(1, lw // 2),
        )
    elif motif == "grid":
        step = max(24, round(90 * scale))
        y_top, y_bot = round(height * 0.20), round(height * 0.66)
        x_left, x_right = round(width * 0.10), round(width * 0.90)
        grid_col = tuple(max(30, int(v * 0.45)) for v in accent)
        for gx in range(x_left, x_right + 1, step):
            draw.line([(gx, y_top), (gx, y_bot)], fill=grid_col, width=max(1, lw // 2))
        for gy in range(y_top, y_bot + 1, step):
            draw.line([(x_left, gy), (x_right, gy)], fill=grid_col, width=max(1, lw // 2))
        draw.rounded_rectangle(
            [cx - round(220 * scale), cy - round(90 * scale), cx + round(220 * scale), cy + round(90 * scale)],
            radius=round(20 * scale),
            outline=accent,
            width=lw,
        )
    elif motif == "pulse":
        pts: list[tuple[int, int]] = []
        x_start, x_end = round(width * 0.08), round(width * 0.92)
        for px in range(x_start, x_end, max(4, round(10 * scale))):
            norm = (px - x_start) / max(1.0, float(x_end - x_start))
            amp = math.exp(-((norm - 0.5) ** 2) / 0.04) * 180.0 * scale
            py = round(cy + math.sin((norm * 10.0 + scene_index) * math.pi) * amp)
            pts.append((px, py))
        if len(pts) >= 2:
            draw.line(pts, fill=accent, width=lw + 2)
    else:  # waves
        for w_idx in range(4):
            pts = []
            y_base = cy - round(110 * scale) + w_idx * round(72 * scale)
            for px in range(round(width * 0.06), round(width * 0.94), max(4, round(12 * scale))):
                theta = (px / float(width)) * 4.0 * math.pi + w_idx * 0.8 + scene_index * 0.7
                py = round(y_base + math.sin(theta) * 38.0 * scale)
                pts.append((px, py))
            if len(pts) >= 2:
                draw.line(pts, fill=accent, width=lw)

    badge_font = _font(round(26 * scale))
    title_font = _font(round(56 * scale))
    sub_font = _font(round(30 * scale))

    # Category pill at top-left
    badge_txt = category_badge.upper().replace("_", " ")
    bb = draw.textbbox((0, 0), badge_txt, font=badge_font)
    bw = (bb[2] - bb[0]) + round(44 * scale)
    bh = (bb[3] - bb[1]) + round(24 * scale)
    bx, by = round(68 * scale), round(82 * scale)
    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=round(14 * scale), fill=accent)
    draw.text((bx + round(22 * scale), by + round(10 * scale)), badge_txt, font=badge_font, fill=(10, 16, 28))

    # Crisp centered heading card in upper-middle safe area
    max_text_w = round(width * 0.80)
    wrapped = _wrap_text(heading, title_font, max_text_w, draw)
    cur_y = round(height * 0.25)
    for line in wrapped[:3]:
        lb = draw.textbbox((0, 0), line, font=title_font)
        lx = (width - (lb[2] - lb[0])) // 2
        draw.text(
            (lx, cur_y),
            line,
            font=title_font,
            fill=(255, 255, 255),
            stroke_width=max(2, round(4 * scale)),
            stroke_fill=(8, 12, 22),
        )
        cur_y += round(68 * scale)

    # Subtitle / progress footer above caption zone
    footer_txt = f"{sublabel}  •  Scene {scene_index + 1}/{scene_total}"
    fb = draw.textbbox((0, 0), footer_txt, font=sub_font)
    fx = (width - (fb[2] - fb[0])) // 2
    draw.text((fx, round(height * 0.59)), footer_txt, font=sub_font, fill=(226, 232, 240))
    return img


def render_gallery_poster_png(
    sample: GallerySample | str,
    out_path: Path,
    *,
    width: int = 540,
    height: int = 960,
) -> tuple[Path, str]:
    """Render a deterministic 540x960 poster card for a gallery sample and return (path, sha256)."""
    if width < 180 or height < 320 or width % 2 or height % 2:
        raise GalleryError("poster dimensions must be even integers >= 180x320")
    resolved = get_gallery_sample(sample) if isinstance(sample, str) else validate_gallery_sample(sample)
    tpl = templates.get_template(resolved.template_id)

    img = _draw_procedural_canvas(
        width=width,
        height=height,
        palette=resolved.palette,
        motif=resolved.scenes[0].visual_motif,
        heading=resolved.title,
        sublabel=f"{tpl.name} • {resolved.voice_id}",
        category_badge=resolved.category,
        scene_index=0,
        scene_total=len(resolved.scenes),
    )
    draw = ImageDraw.Draw(img)
    scale = width / 1080.0
    cap_font = _font(round(tpl.caption_style.font_size * 0.62 * scale))
    preview_line = " ".join(resolved.scenes[0].narration_text.split()[:6]) + "…"
    cb = draw.textbbox((0, 0), preview_line, font=cap_font)
    cw, ch = cb[2] - cb[0], cb[3] - cb[1]
    cx = (width - cw) // 2
    cy = round(height * 0.78)
    pad_x, pad_y = round(24 * scale), round(16 * scale)
    draw.rounded_rectangle(
        [cx - pad_x, cy - pad_y, cx + cw + pad_x, cy + ch + pad_y],
        radius=round(14 * scale),
        fill=(10, 15, 28),
    )
    txt_rgb = _hex_to_rgb(tpl.caption_style.text_color[:7])
    draw.text((cx, cy), preview_line, font=cap_font, fill=txt_rgb)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.{threading.get_ident()}.png")
    try:
        img.save(tmp, format="PNG")
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)

    return out_path, _sha256_file(out_path)


# ---------------------------------------------------------------------------
# "Use This" Remix Prefill Builder & 404-Isolated Tenant Remix Workspace Store
# ---------------------------------------------------------------------------


def _adapt_scenes_for_topic(
    sample: GallerySample,
    topic_override: str | None,
) -> list[dict[str, Any]]:
    base_scenes = [sc.model_dump() for sc in sample.scenes]
    if topic_override is None:
        return base_scenes

    clean_topic = " ".join(topic_override.strip().split())
    if len(clean_topic) < 3 or len(clean_topic) > 240:
        raise GalleryError("topic_override must be between 3 and 240 characters")
    _guard_first_party_text(clean_topic, field_name="topic_override")

    remixed_scenes: list[dict[str, Any]] = []
    beats = (
        f"Look closely at {clean_topic}: one foundational mechanism drives the entire outcome.",
        f"Step by step, {clean_topic} compounds small structural advantages into reliable performance.",
        f"Apply this mental model to {clean_topic} on your next build and measure the difference.",
    )
    for idx, sc in enumerate(base_scenes):
        updated = dict(sc)
        updated["narration_text"] = beats[idx % len(beats)]
        updated["visual_description"] = f"procedural studio illustration of {clean_topic} (beat {idx + 1})"
        remixed_scenes.append(updated)
    return remixed_scenes


def build_remix_prefill(
    sample_id: str,
    *,
    topic_override: str | None = None,
    template_override: str | None = None,
    voice_override: str | None = None,
) -> dict[str, Any]:
    """Construct a validated 'Use this' job prefill payload from a first-party gallery sample."""
    sample = get_gallery_sample(sample_id)

    tpl_id = template_override if template_override is not None else sample.template_id
    if tpl_id not in templates.TEMPLATES:
        valid = ", ".join(sorted(templates.TEMPLATES))
        raise GalleryError(f"unknown template {tpl_id!r}; valid ids: {valid}")

    v_id = voice_override if voice_override is not None else sample.voice_id
    if voices.parse_voice_id(v_id) is None:
        raise GalleryError(f"invalid Kokoro voice {v_id!r}")

    scenes = _adapt_scenes_for_topic(sample, topic_override)
    effective_topic = " ".join(topic_override.strip().split()) if topic_override is not None else sample.topic
    script_text = "\n\n".join(f"[visual: {sc['visual_description']}]\n{sc['narration_text']}" for sc in scenes)
    tpl = templates.get_template(tpl_id)
    dur_s = max(3, round(sum(int(sc["duration_ms"]) for sc in scenes) / 1000))

    return {
        "source_sample_id": sample.sample_id,
        "category": sample.category,
        "title": f"{sample.title} (Remix)" if topic_override else sample.title,
        "topic": effective_topic,
        "script": script_text,
        "scenes": scenes,
        "template": tpl_id,
        "voice": v_id,
        "caption_style": tpl.caption_style.model_dump(),
        "duration_target_s": dur_s,
        "provenance_summary": sample.provenance.model_dump(),
    }


# ---------------------------------------------------------------------------
# Playable 1080x1920@30fps Sample & Remix MP4 Materializer + Provenance Verifier
# ---------------------------------------------------------------------------


def _synthesize_scene_narration_wav(
    narration_text: str,
    duration_ms: int,
    out_path: Path,
    *,
    voice_id: str,
    sample_rate: int = 24000,
) -> Path:
    """Synthesize clean, audible syllable-enveloped WAV audio matching scene duration_ms."""
    total_samples = max(1, round(duration_ms * sample_rate / 1000))
    t = np.arange(total_samples, dtype=np.float64) / float(sample_rate)
    words = [w for w in re.findall(r"[A-Za-z0-9']+", narration_text) if w]
    n_words = max(1, len(words))

    envelope = np.full(total_samples, 0.10, dtype=np.float64)
    seg_len = total_samples // n_words
    for idx in range(n_words):
        s0 = idx * seg_len
        s1 = total_samples if idx == n_words - 1 else (idx + 1) * seg_len
        voiced_end = s0 + max(1, int((s1 - s0) * 0.86))
        length = voiced_end - s0
        if length > 0:
            ramp = min(length // 3, max(2, int(0.025 * sample_rate)))
            local = np.ones(length, dtype=np.float64)
            if ramp > 0 and length >= 2 * ramp:
                win = np.hanning(2 * ramp)
                local[:ramp] = win[:ramp]
                local[-ramp:] = win[-ramp:]
            envelope[s0:voiced_end] = 0.18 + 0.82 * local

    voice_meta = voices.parse_voice_id(voice_id)
    base_f0 = 186.0 if (voice_meta and voice_meta.gender == "female") else 142.0
    f0 = base_f0 + 12.0 * np.sin(2.0 * math.pi * 1.3 * t)
    phase = 2.0 * math.pi * np.cumsum(f0) / float(sample_rate)
    wave_f = 0.58 * np.sin(phase) + 0.24 * np.sin(2.0 * phase) + 0.12 * np.sin(3.0 * phase) + 0.06 * np.sin(4.0 * phase)
    pcm = np.clip(wave_f * envelope * 0.72 * 32767.0, -32767.0, 32767.0).astype("<i2")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.wav")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    os.replace(tmp, out_path)
    return out_path


def verify_timeline_provenance(tl: timeline.Timeline, asset_root: Path) -> dict[str, Any]:
    """Verify 100% first-party Asset.provenance and exact on-disk SHA-256 digests."""
    if not tl.assets:
        raise GalleryError("timeline contains zero assets")
    root = asset_root.resolve()
    sources_seen: set[str] = set()

    for asset in tl.assets:
        validate_first_party_provenance(asset.provenance, label=f"asset({asset.id}).provenance")
        asset_path = (root / asset.path).resolve()
        if not asset_path.is_relative_to(root) or not asset_path.is_file():
            raise GalleryError(f"asset {asset.id!r} missing or outside asset_root: {asset.path!r}")
        actual_sha = _sha256_file(asset_path)
        if actual_sha != asset.sha256:
            raise GalleryError(f"asset {asset.id!r} sha256 mismatch: expected {asset.sha256}, got {actual_sha}")
        sources_seen.add(asset.provenance.source)

    return {
        "verified": True,
        "asset_count": len(tl.assets),
        "sources": sorted(sources_seen),
    }


def _measure_mean_volume_db(mp4_path: Path) -> float:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise GalleryError("ffmpeg is not installed", status_code=502)
    result = proc.run_bounded(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-i",
            str(mp4_path),
            "-map",
            "0:a:0",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        timeout=90,
        on_overflow="truncate",
    )
    stderr = result.stderr.decode(errors="replace")
    m = re.search(r"mean_volume:\s*(-?[\d.]+|-inf)\s*dB", stderr)
    if m is None or m.group(1) == "-inf":
        return float("-inf")
    return float(m.group(1))


def _extract_sample_frame_png(mp4_path: Path, ts_s: float, out_png: Path) -> float:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise GalleryError("ffmpeg is not installed", status_code=502)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    result = proc.run_bounded(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, ts_s):.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        timeout=60,
        on_overflow="truncate",
    )
    if result.returncode != 0 or not out_png.is_file():
        raise GalleryError(f"failed extracting verification frame at {ts_s:.2f}s", status_code=502)
    with Image.open(out_png) as im:
        return float(ImageStat.Stat(im.convert("L")).stddev[0])


def render_gallery_sample_mp4(
    sample: GallerySample | str,
    out_dir: Path,
    *,
    out_mp4: Path | None = None,
    fps: int = 30,
    scenes_override: Sequence[Mapping[str, Any] | GallerySceneSpec] | None = None,
    template_override: str | None = None,
    voice_override: str | None = None,
) -> dict[str, Any]:
    """Materialize procedural visuals + WAV narration + Timeline Provenance and render 1080x1920 MP4."""
    resolved = get_gallery_sample(sample) if isinstance(sample, str) else validate_gallery_sample(sample)

    tpl_id = template_override if template_override is not None else resolved.template_id
    if tpl_id not in templates.TEMPLATES:
        raise GalleryError(f"unknown template {tpl_id!r}")
    v_id = voice_override if voice_override is not None else resolved.voice_id
    if voices.parse_voice_id(v_id) is None:
        raise GalleryError(f"invalid Kokoro voice {v_id!r}")

    scene_specs: list[GallerySceneSpec]
    if scenes_override is not None:
        scene_specs = [
            sc if isinstance(sc, GallerySceneSpec) else GallerySceneSpec.model_validate(dict(sc))
            for sc in scenes_override
        ]
        if len(scene_specs) < 1:
            raise GalleryError("scenes_override must contain at least 1 scene")
        _guard_first_party_text([sc.model_dump() for sc in scene_specs], field_name="scenes_override")
    else:
        scene_specs = list(resolved.scenes)

    tpl = templates.get_template(tpl_id)
    out_root = Path(out_dir).resolve()
    assets_dir = out_root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    visual_prov = timeline.Provenance(
        source="procedural",
        license="CC0-1.0-first-party",
        author="Video Studio Editorial",
    )
    audio_prov = timeline.Provenance(
        source="tts",
        license="CC0-1.0-first-party",
        author="Video Studio Editorial",
        engine="procedural-cadence",
        voice=v_id,
        speed=1.0,
    )

    tl_assets: list[timeline.Asset] = []
    tl_items: list[timeline.Item] = []
    tl_cuts: list[timeline.CutFx] = []
    cursor_ms = 0

    for idx, sc in enumerate(scene_specs):
        img = _draw_procedural_canvas(
            width=1080,
            height=1920,
            palette=resolved.palette,
            motif=sc.visual_motif,
            heading=sc.heading,
            sublabel=resolved.title,
            category_badge=resolved.category,
            scene_index=idx,
            scene_total=len(scene_specs),
        )
        img_path = assets_dir / f"scene_{idx:02d}.png"
        img.save(img_path, format="PNG")

        wav_path = _synthesize_scene_narration_wav(
            sc.narration_text,
            sc.duration_ms,
            assets_dir / f"scene_{idx:02d}.wav",
            voice_id=v_id,
        )

        v_asset_id = f"gal_img_{idx:02d}"
        a_asset_id = f"gal_aud_{idx:02d}"
        tl_assets.append(
            timeline.Asset(
                id=v_asset_id,
                kind="image",
                path=str(img_path.relative_to(out_root)),
                sha256=_sha256_file(img_path),
                provenance=visual_prov,
            )
        )
        tl_assets.append(
            timeline.Asset(
                id=a_asset_id,
                kind="audio",
                path=str(wav_path.relative_to(out_root)),
                sha256=_sha256_file(wav_path),
                provenance=audio_prov,
            )
        )

        if idx > 0:
            prev_dur = scene_specs[idx - 1].duration_ms
            cut_dur = min(400, max(120, min(prev_dur, sc.duration_ms) // 3))
            tl_cuts.append(timeline.CutFx(at_ms=cursor_ms, name=tpl.transition, duration_ms=cut_dur))

        tl_items.append(
            timeline.VisualClip(
                asset_id=v_asset_id,
                start_ms=cursor_ms,
                duration_ms=sc.duration_ms,
                motion=tpl.motion_for(idx),
            )
        )
        tl_items.append(
            timeline.AudioClip(
                asset_id=a_asset_id,
                start_ms=cursor_ms,
                duration_ms=sc.duration_ms,
                gain_db=0.0,
            )
        )

        cues = captions.merge_short(
            captions.cues_for_sentence(
                sc.narration_text,
                cursor_ms,
                sc.duration_ms,
                max_words=tpl.words_per_caption,
            )
        )
        for cue in cues:
            clipped_dur = min(cue.duration_ms, cursor_ms + sc.duration_ms - cue.start_ms)
            if clipped_dur > 0:
                tl_items.append(
                    timeline.Caption(
                        text=cue.text,
                        start_ms=cue.start_ms,
                        duration_ms=clipped_dur,
                    )
                )

        cursor_ms += sc.duration_ms

    tl = timeline.Timeline(
        width=1080,
        height=1920,
        fps=fps,
        duration_ms=cursor_ms,
        assets=tl_assets,
        items=tl_items,
        caption_style=tpl.caption_style,
        effects=None,
        cuts=tl_cuts,
    )

    prov_report = verify_timeline_provenance(tl, out_root)
    tl_json_path = _atomic_write_text(out_root / "timeline.json", tl.model_dump_json(indent=2) + "\n")
    poster_path, poster_sha = render_gallery_poster_png(resolved, out_root / "poster_card.png")

    mp4_target = Path(out_mp4).resolve() if out_mp4 is not None else (out_root / "sample_showcase.mp4")
    render.render(tl, out_root, out_root / "work", mp4_target, effects_root=None)

    stream_summary = render.verify_output(mp4_target, tl, tolerance_ms=150)
    probe_data = render.probe(mp4_target)
    v_stream = next((s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"), {})
    fps_str = str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or f"{fps}/1")
    if "/" in fps_str:
        num_s, den_s = fps_str.split("/", 1)
        actual_fps = float(num_s) / max(1.0, float(den_s))
    else:
        actual_fps = float(fps_str)

    mean_db = _measure_mean_volume_db(mp4_target)
    samples_dir = out_root / "samples"
    stddevs: list[float] = []
    sampled_paths: list[str] = []
    t_cursor = 0
    for idx, sc in enumerate(scene_specs):
        mid_s = (t_cursor + sc.duration_ms * 0.5) / 1000.0
        frame_out = samples_dir / f"sampled_scene{idx + 1}.png"
        sd = _extract_sample_frame_png(mp4_target, mid_s, frame_out)
        stddevs.append(sd)
        sampled_paths.append(str(frame_out))
        t_cursor += sc.duration_ms

    min_sd = min(stddevs) if stddevs else 0.0
    if mean_db < pilot.MIN_MEAN_VOLUME_DB or min_sd < pilot.MIN_FRAME_STDDEV:
        raise GalleryError(f"rendered gallery MP4 failed quality gates: mean_db={mean_db:.2f}, min_stddev={min_sd:.2f}")

    verification = {
        **stream_summary,
        "fps": round(actual_fps, 2),
        "pix_fmt": str(v_stream.get("pix_fmt", "")),
        "mean_volume_db": round(mean_db, 2),
        "min_frame_stddev": round(min_sd, 3),
        "sampled_frames": sampled_paths,
        "provenance": prov_report,
        "ok": True,
    }
    verify_path = _atomic_write_text(
        out_root / "verify.json",
        json.dumps(verification, indent=2, sort_keys=True) + "\n",
    )

    return {
        "sample_id": resolved.sample_id,
        "template": tpl_id,
        "voice": v_id,
        "timeline_duration_ms": tl.duration_ms,
        "output_mp4": str(mp4_target),
        "poster_png": str(poster_path),
        "poster_sha256": poster_sha,
        "timeline_json": str(tl_json_path),
        "verify_json": str(verify_path),
        "verification": verification,
    }


# ---------------------------------------------------------------------------
# GalleryRemixStore (SQLite WAL + Strict 404 Tenant Isolation)
# ---------------------------------------------------------------------------


class GalleryRemixStore:
    """SQLite WAL store managing tenant 'Use this' remix drafts and rendered remix MP4s."""

    def __init__(self, root_or_db: Path | str) -> None:
        target = Path(root_or_db).resolve()
        if target.suffix in (".db", ".sqlite", ".sqlite3"):
            self.db_path = target
            self.workspace_root = target.parent / "remix_runs"
        else:
            self.workspace_root = target
            self.db_path = target / "gallery_remixes.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gallery_remixes (
                    remix_id         TEXT PRIMARY KEY,
                    tenant_id        TEXT NOT NULL,
                    source_sample_id TEXT NOT NULL,
                    title            TEXT NOT NULL,
                    topic            TEXT NOT NULL,
                    template         TEXT NOT NULL,
                    voice            TEXT NOT NULL,
                    script           TEXT NOT NULL,
                    scenes_json      TEXT NOT NULL,
                    status           TEXT NOT NULL,
                    output_mp4       TEXT,
                    timeline_json    TEXT,
                    verification_json TEXT,
                    created_at       TEXT NOT NULL,
                    updated_at       TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gallery_remixes_tenant ON gallery_remixes(tenant_id, created_at DESC)"
            )

    def _check_remix_id(self, remix_id: str) -> str:
        if (
            not isinstance(remix_id, str)
            or not _SAFE_ID_RE.match(remix_id)
            or ".." in remix_id
            or "/" in remix_id
            or "\\" in remix_id
        ):
            raise GalleryNotFoundError("remix draft not found")
        return remix_id

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "remix_id": row["remix_id"],
            "tenant_id": row["tenant_id"],
            "source_sample_id": row["source_sample_id"],
            "title": row["title"],
            "topic": row["topic"],
            "template": row["template"],
            "voice": row["voice"],
            "script": row["script"],
            "scenes": json.loads(row["scenes_json"]),
            "status": row["status"],
            "output_mp4": row["output_mp4"],
            "timeline_json": row["timeline_json"],
            "verification": json.loads(row["verification_json"]) if row["verification_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_remix_draft(
        self,
        tenant_id: str,
        sample_id: str,
        *,
        title: str | None = None,
        topic_override: str | None = None,
        template_override: str | None = None,
        voice_override: str | None = None,
        script_override: str | None = None,
        remix_id: str | None = None,
    ) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        prefill = build_remix_prefill(
            sample_id,
            topic_override=topic_override,
            template_override=template_override,
            voice_override=voice_override,
        )
        rid = self._check_remix_id(remix_id) if remix_id is not None else f"rmx_{uuid.uuid4().hex[:16]}"
        clean_title = " ".join((title or prefill["title"]).strip().split())
        if not clean_title or len(clean_title) > 140:
            raise GalleryError("remix title must be 1..140 characters")
        _guard_first_party_text(clean_title, field_name="title")

        effective_script = prefill["script"]
        if script_override is not None:
            clean_script = script_override.strip()
            if not clean_script:
                raise GalleryError("script_override cannot be empty")
            _guard_first_party_text(clean_script, field_name="script_override")
            effective_script = clean_script

        now = _utcnow_iso()
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT tenant_id FROM gallery_remixes WHERE remix_id = ?",
                (rid,),
            ).fetchone()
            if existing is not None:
                raise GalleryNotFoundError("remix draft not found")
            conn.execute(
                """
                INSERT INTO gallery_remixes (
                    remix_id, tenant_id, source_sample_id, title, topic, template, voice,
                    script, scenes_json, status, output_mp4, timeline_json, verification_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', NULL, NULL, NULL, ?, ?)
                """,
                (
                    rid,
                    tid,
                    prefill["source_sample_id"],
                    clean_title,
                    prefill["topic"],
                    prefill["template"],
                    prefill["voice"],
                    effective_script,
                    json.dumps(prefill["scenes"], sort_keys=True),
                    now,
                    now,
                ),
            )
        return self.get_remix_draft(tid, rid)

    def get_remix_draft(self, tenant_id: str, remix_id: str) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        rid = self._check_remix_id(remix_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM gallery_remixes WHERE remix_id = ? AND tenant_id = ?",
                (rid, tid),
            ).fetchone()
        if row is None:
            raise GalleryNotFoundError("remix draft not found")
        return self._row_to_dict(row)

    def list_remix_drafts(self, tenant_id: str) -> list[dict[str, Any]]:
        tid = validate_tenant_id(tenant_id)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM gallery_remixes WHERE tenant_id = ? ORDER BY created_at DESC",
                (tid,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def update_remix_draft(
        self,
        tenant_id: str,
        remix_id: str,
        *,
        title: str | None = None,
        topic: str | None = None,
        template: str | None = None,
        voice: str | None = None,
        script: str | None = None,
        scenes: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        current = self.get_remix_draft(tenant_id, remix_id)
        tid = current["tenant_id"]
        rid = current["remix_id"]

        new_title = current["title"]
        if title is not None:
            new_title = " ".join(title.strip().split())
            if not new_title or len(new_title) > 140:
                raise GalleryError("remix title must be 1..140 characters")
            _guard_first_party_text(new_title, field_name="title")

        new_topic = current["topic"]
        if topic is not None:
            new_topic = " ".join(topic.strip().split())
            if len(new_topic) < 3 or len(new_topic) > 240:
                raise GalleryError("topic must be 3..240 characters")
            _guard_first_party_text(new_topic, field_name="topic")

        new_tpl = current["template"]
        if template is not None:
            if template not in templates.TEMPLATES:
                raise GalleryError(f"unknown template {template!r}")
            new_tpl = template

        new_voice = current["voice"]
        if voice is not None:
            if voices.parse_voice_id(voice) is None:
                raise GalleryError(f"invalid Kokoro voice {voice!r}")
            new_voice = voice

        new_scenes = current["scenes"]
        if scenes is not None:
            validated_scenes = [GallerySceneSpec.model_validate(dict(sc)).model_dump() for sc in scenes]
            if not validated_scenes:
                raise GalleryError("scenes cannot be empty")
            _guard_first_party_text(validated_scenes, field_name="scenes")
            new_scenes = validated_scenes

        new_script = current["script"]
        if script is not None:
            clean_script = script.strip()
            if not clean_script:
                raise GalleryError("script cannot be empty")
            _guard_first_party_text(clean_script, field_name="script")
            new_script = clean_script

        now = _utcnow_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE gallery_remixes
                SET title = ?, topic = ?, template = ?, voice = ?, script = ?,
                    scenes_json = ?, updated_at = ?
                WHERE remix_id = ? AND tenant_id = ?
                """,
                (
                    new_title,
                    new_topic,
                    new_tpl,
                    new_voice,
                    new_script,
                    json.dumps(new_scenes, sort_keys=True),
                    now,
                    rid,
                    tid,
                ),
            )
        return self.get_remix_draft(tid, rid)

    def delete_remix_draft(self, tenant_id: str, remix_id: str) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        rid = self._check_remix_id(remix_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM gallery_remixes WHERE remix_id = ? AND tenant_id = ?",
                (rid, tid),
            )
            if cur.rowcount == 0:
                raise GalleryNotFoundError("remix draft not found")
        run_dir = (self.workspace_root / tid / rid).resolve()
        root_resolved = self.workspace_root.resolve()
        if run_dir.is_relative_to(root_resolved) and run_dir != root_resolved and run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        return {"remix_id": rid, "deleted": True}

    def render_remix_draft(
        self,
        tenant_id: str,
        remix_id: str,
        *,
        output_dir: Path | None = None,
    ) -> dict[str, Any]:
        draft = self.get_remix_draft(tenant_id, remix_id)
        tid = draft["tenant_id"]
        rid = draft["remix_id"]

        if output_dir is not None:
            run_dir = Path(output_dir).resolve()
        else:
            run_dir = (self.workspace_root / tid / rid).resolve()
            if not run_dir.is_relative_to(self.workspace_root.resolve()):
                raise GalleryNotFoundError("remix draft not found")
        run_dir.mkdir(parents=True, exist_ok=True)

        render_res = render_gallery_sample_mp4(
            draft["source_sample_id"],
            run_dir,
            out_mp4=run_dir / f"{rid}.mp4",
            scenes_override=draft["scenes"],
            template_override=draft["template"],
            voice_override=draft["voice"],
        )

        now = _utcnow_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE gallery_remixes
                SET status = 'rendered',
                    output_mp4 = ?,
                    timeline_json = ?,
                    verification_json = ?,
                    updated_at = ?
                WHERE remix_id = ? AND tenant_id = ?
                """,
                (
                    render_res["output_mp4"],
                    render_res["timeline_json"],
                    json.dumps(render_res["verification"], sort_keys=True),
                    now,
                    rid,
                    tid,
                ),
            )
        return self.get_remix_draft(tid, rid)


__all__ = [
    "ALLOWED_GALLERY_PROVENANCE_SOURCES",
    "GALLERY_SAMPLES",
    "GalleryError",
    "GalleryNotFoundError",
    "GalleryRemixStore",
    "GallerySample",
    "GallerySceneSpec",
    "VisualMotif",
    "build_remix_prefill",
    "get_gallery_sample",
    "list_gallery_samples",
    "render_gallery_poster_png",
    "render_gallery_sample_mp4",
    "sample_detail_dict",
    "validate_first_party_provenance",
    "validate_gallery_sample",
    "validate_tenant_id",
    "verify_timeline_provenance",
]
