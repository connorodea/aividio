"""Tenant brand kits: logo watermarks, caption colors & custom fonts, and intro/outro video clips.

Every brand kit is isolated per tenant under `<storage_root>/tenants/<tenant_uuid>/brand_kits/<kit_uuid>/`
with strict UUID-only file paths, SQLite WAL catalog persistence, and 404 cross-tenant isolation.
Applying a `BrandKit` to any canonical `Timeline` is non-mutating: it prepends/appends validated
intro/outro clips, shifts all body visual/audio/caption/word/card/cut/effect timings by `+intro_ms`,
renders an aspect-preserving transparent RGBA logo watermark canvas (`OverlayFx(blend="alpha")`),
and configures brand caption colors plus a subprocess-verified `.ttf`/`.otf` `CaptionFont`.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, UnidentifiedImageError

from video_studio import fonts, ingest
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import RenderError, render, verify_output
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionFont,
    CaptionStyle,
    CaptionWord,
    Card,
    EffectAsset,
    Effects,
    Item,
    OverlayFx,
    Provenance,
    SfxFx,
    Timeline,
    TransitionFx,
    VisualClip,
)

WatermarkPosition = Literal[
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "top-center",
    "bottom-center",
    "center",
]
WATERMARK_POSITIONS: Final[tuple[WatermarkPosition, ...]] = (
    "top-left",
    "top-right",
    "bottom-left",
    "bottom-right",
    "top-center",
    "bottom-center",
    "center",
)

LowerThirdPosition = Literal["bottom-left", "bottom-center", "bottom-right"]
LOWER_THIRD_POSITIONS: Final[tuple[LowerThirdPosition, ...]] = (
    "bottom-left",
    "bottom-center",
    "bottom-right",
)


def normalize_watermark_position(raw: str, *, default: WatermarkPosition = "top-right") -> WatermarkPosition:
    """Normalize underscore/space legacy placement names (e.g. ``top_right``) into canonical positions."""
    cleaned = str(raw or "").strip().lower().replace("_", "-").replace(" ", "-")
    if cleaned in WATERMARK_POSITIONS:
        return cleaned  # type: ignore[return-value]
    return default


def normalize_lower_third_position(raw: str, *, default: LowerThirdPosition = "bottom-left") -> LowerThirdPosition:
    """Normalize underscore/space lower-third placement names (e.g. ``bottom_left``)."""
    cleaned = str(raw or "").strip().lower().replace("_", "-").replace(" ", "-")
    if cleaned in LOWER_THIRD_POSITIONS:
        return cleaned  # type: ignore[return-value]
    return default


MAX_LOGO_BYTES: Final[int] = 25 * 1024 * 1024
MAX_FONT_BYTES: Final[int] = 25 * 1024 * 1024
MAX_CLIP_BYTES: Final[int] = 250 * 1024 * 1024
MAX_IMAGE_PIXELS: Final[int] = 25_000_000
MIN_CLIP_DURATION_MS: Final[int] = 500
MAX_CLIP_DURATION_MS: Final[int] = 15_000
PROBE_TIMEOUT_S: Final[int] = ingest.PROBE_TIMEOUT_S

_HEX_COLOR_RE: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
_SCRUBBED_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "TMPDIR", "LANG", "LC_ALL", "HOME")
_IMAGE_FORMATS: Final[dict[str, tuple[str, str]]] = {
    "png": ("PNG", ".png"),
    "jpeg": ("JPEG", ".jpg"),
    "webp": ("WEBP", ".webp"),
}


class BrandKitError(Exception):
    """Base error for tenant brand kit operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class BrandKitNotFoundError(BrandKitError):
    """404 error raised for missing, deleted, cross-tenant, traversal, or symlinked brand kits."""

    status_code: int = 404


class BrandKitTamperError(BrandKitNotFoundError):
    """404 error raised when stored brand kit files fail size or SHA-256 verification."""

    status_code: int = 404


class BrandKitValidationError(BrandKitError):
    """422 error raised when logo, color, font, or intro/outro clip validation fails."""

    status_code: int = 422


@dataclass(frozen=True, slots=True)
class LogoWatermarkInput:
    """Input payload for a tenant brand kit logo watermark."""

    data: bytes | Path
    filename: str = "logo.png"
    position: WatermarkPosition = "top-right"
    opacity: float = 0.85
    scale_width_ratio: float = 0.18
    margin_px: int = 48
    provenance: Provenance = field(default_factory=lambda: Provenance(source="brand-kit", license="customer-owned"))


@dataclass(frozen=True, slots=True)
class LogoWatermarkSpec:
    """Validated and stored logo watermark metadata."""

    asset_id: str
    rel_path: str
    canonical_ext: str
    sha256: str
    size_bytes: int
    width: int
    height: int
    has_alpha: bool
    position: WatermarkPosition
    opacity: float
    scale_width_ratio: float
    margin_px: int
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "rel_path": self.rel_path,
            "canonical_ext": self.canonical_ext,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "width": self.width,
            "height": self.height,
            "has_alpha": self.has_alpha,
            "position": self.position,
            "opacity": self.opacity,
            "scale_width_ratio": self.scale_width_ratio,
            "margin_px": self.margin_px,
            "provenance": self.provenance.model_dump(mode="json"),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LogoWatermarkSpec:
        return cls(
            asset_id=str(raw["asset_id"]),
            rel_path=str(raw["rel_path"]),
            canonical_ext=str(raw["canonical_ext"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
            has_alpha=bool(raw["has_alpha"]),
            position=raw["position"],
            opacity=float(raw["opacity"]),
            scale_width_ratio=float(raw["scale_width_ratio"]),
            margin_px=int(raw["margin_px"]),
            provenance=Provenance.model_validate(raw["provenance"]),
        )


@dataclass(frozen=True, slots=True)
class BrandColorsSpec:
    """Brand caption color palette and optional typography overrides."""

    primary_text_color: str = "#FFFFFF"
    stroke_color: str = "#000000"
    box_color: str | None = "#000000A0"
    highlight_color: str = "#FFE14D"
    font_size: int | None = None
    stroke_width: int | None = None
    y_ratio: float | None = None

    def validate(self) -> BrandColorsSpec:
        return validate_brand_colors(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_text_color": self.primary_text_color,
            "stroke_color": self.stroke_color,
            "box_color": self.box_color,
            "highlight_color": self.highlight_color,
            "font_size": self.font_size,
            "stroke_width": self.stroke_width,
            "y_ratio": self.y_ratio,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BrandColorsSpec:
        return cls(
            primary_text_color=str(raw["primary_text_color"]),
            stroke_color=str(raw["stroke_color"]),
            box_color=str(raw["box_color"]) if raw.get("box_color") is not None else None,
            highlight_color=str(raw["highlight_color"]),
            font_size=int(raw["font_size"]) if raw.get("font_size") is not None else None,
            stroke_width=int(raw["stroke_width"]) if raw.get("stroke_width") is not None else None,
            y_ratio=float(raw["y_ratio"]) if raw.get("y_ratio") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class BrandFontInput:
    """Input payload for a tenant custom .ttf / .otf brand font."""

    data: bytes | Path
    filename: str = "brand.ttf"
    provenance: Provenance = field(default_factory=lambda: Provenance(source="brand-kit", license="customer-owned"))


@dataclass(frozen=True, slots=True)
class BrandFontSpec:
    """Validated and stored custom brand font metadata."""

    font_id: uuid.UUID
    family: str
    format: Literal["ttf", "otf"]
    rel_path: str
    sha256: str
    size_bytes: int
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "font_id": str(self.font_id),
            "family": self.family,
            "format": self.format,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "provenance": self.provenance.model_dump(mode="json"),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BrandFontSpec:
        return cls(
            font_id=uuid.UUID(str(raw["font_id"])),
            family=str(raw["family"]),
            format=raw["format"],
            rel_path=str(raw["rel_path"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),
            provenance=Provenance.model_validate(raw["provenance"]),
        )


@dataclass(frozen=True, slots=True)
class BrandClipInput:
    """Input payload for a tenant brand intro or outro video clip."""

    data: bytes | Path
    filename: str = "clip.mp4"
    provenance: Provenance = field(default_factory=lambda: Provenance(source="brand-kit", license="customer-owned"))


@dataclass(frozen=True, slots=True)
class BrandClipSpec:
    """Validated and stored brand intro/outro clip metadata."""

    asset_id: str
    rel_path: str
    canonical_ext: str
    container: str
    sha256: str
    size_bytes: int
    duration_ms: int
    width: int
    height: int
    has_audio: bool
    video_codec: str
    audio_codec: str | None
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "rel_path": self.rel_path,
            "canonical_ext": self.canonical_ext,
            "container": self.container,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "duration_ms": self.duration_ms,
            "width": self.width,
            "height": self.height,
            "has_audio": self.has_audio,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "provenance": self.provenance.model_dump(mode="json"),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BrandClipSpec:
        return cls(
            asset_id=str(raw["asset_id"]),
            rel_path=str(raw["rel_path"]),
            canonical_ext=str(raw["canonical_ext"]),
            container=str(raw["container"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),
            duration_ms=int(raw["duration_ms"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
            has_audio=bool(raw["has_audio"]),
            video_codec=str(raw["video_codec"]),
            audio_codec=str(raw["audio_codec"]) if raw.get("audio_codec") is not None else None,
            provenance=Provenance.model_validate(raw["provenance"]),
        )


@dataclass(frozen=True, slots=True)
class LowerThirdStyleSpec:
    """Styling defaults for lower-third name/title overlays (G85)."""

    bg_color: str = "#000000CC"
    text_color: str = "#FFFFFF"
    font_name: str = "Montserrat-Bold"
    font_size: int = 36
    position: LowerThirdPosition = "bottom-left"
    padding: int = 20
    margin_bottom: int = 80

    def validate(self) -> LowerThirdStyleSpec:
        return validate_lower_third_style(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bg_color": self.bg_color,
            "text_color": self.text_color,
            "font_name": self.font_name,
            "font_size": self.font_size,
            "position": self.position,
            "padding": self.padding,
            "margin_bottom": self.margin_bottom,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LowerThirdStyleSpec:
        return cls(
            bg_color=str(raw.get("bg_color", "#000000CC")),
            text_color=str(raw.get("text_color", "#FFFFFF")),
            font_name=str(raw.get("font_name") or raw.get("font") or "Montserrat-Bold"),
            font_size=int(raw.get("font_size", 36)),
            position=normalize_lower_third_position(str(raw.get("position", "bottom-left"))),
            padding=int(raw.get("padding", 20)),
            margin_bottom=int(raw.get("margin_bottom", 80)),
        )


@dataclass(frozen=True, slots=True)
class LowerThirdOverlay:
    """Timed lower-third text banner to burn onto a timeline using a kit's LowerThirdStyleSpec."""

    text: str
    subtitle: str = ""
    start_ms: int = 0
    duration_ms: int = 5000


@dataclass(frozen=True, slots=True)
class BrandKit:
    """Complete tenant brand kit configuration."""

    kit_id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    slug: str
    is_default: bool
    logo: LogoWatermarkSpec | None
    colors: BrandColorsSpec
    font: BrandFontSpec | None
    intro_clip: BrandClipSpec | None
    outro_clip: BrandClipSpec | None
    created_at: datetime
    updated_at: datetime
    watermark: LogoWatermarkSpec | None = None
    lower_third: LowerThirdStyleSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kit_id": str(self.kit_id),
            "tenant_id": str(self.tenant_id),
            "name": self.name,
            "slug": self.slug,
            "is_default": self.is_default,
            "logo": self.logo.to_dict() if self.logo is not None else None,
            "watermark": self.watermark.to_dict() if self.watermark is not None else None,
            "lower_third": self.lower_third.to_dict() if self.lower_third is not None else None,
            "colors": self.colors.to_dict(),
            "font": self.font.to_dict() if self.font is not None else None,
            "intro_clip": self.intro_clip.to_dict() if self.intro_clip is not None else None,
            "outro_clip": self.outro_clip.to_dict() if self.outro_clip is not None else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class BrandedJobRenderResult:
    """Verified output summary for a job rendered with a tenant BrandKit."""

    output_path: Path
    timeline_path: Path
    verify_path: Path
    timeline: Timeline
    verify_summary: dict[str, Any]


def brand_kit_root(data_dir: Path) -> Path:
    """Canonical storage root for tenant brand kits under `data_dir`."""
    return Path(data_dir) / "brand_kits"


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _SCRUBBED_ENV_KEYS if k in os.environ}


def _parse_uuid_or_404(raw: uuid.UUID | str) -> uuid.UUID:
    if isinstance(raw, uuid.UUID):
        return raw
    if not isinstance(raw, str):
        raise BrandKitNotFoundError("brand kit not found")
    cleaned = raw.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise BrandKitNotFoundError("brand kit not found")
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError:
        raise BrandKitNotFoundError("brand kit not found") from None
    if str(parsed) != cleaned.lower():
        raise BrandKitNotFoundError("brand kit not found")
    return parsed


def _clean_kit_name_and_slug(name: str, slug: str | None) -> tuple[str, str]:
    clean_name = re.sub(r"[\x00-\x1f\x7f]+", " ", str(name or "")).strip()[:120]
    if not clean_name:
        raise BrandKitValidationError("brand kit name must not be empty")
    raw_slug = slug if slug is not None else clean_name
    clean_slug = re.sub(r"[^a-z0-9]+", "-", str(raw_slug).lower()).strip("-")[:80]
    if not clean_slug:
        clean_slug = "brand-kit"
    return clean_name, clean_slug


def validate_brand_colors(colors: BrandColorsSpec) -> BrandColorsSpec:
    """Validate hex color codes and optional caption style dimensions."""
    for label, val in (
        ("primary_text_color", colors.primary_text_color),
        ("stroke_color", colors.stroke_color),
        ("highlight_color", colors.highlight_color),
    ):
        if not isinstance(val, str) or not _HEX_COLOR_RE.match(val):
            raise BrandKitValidationError(f"{label} must be a #RRGGBB or #RRGGBBAA hex color")
    if colors.box_color is not None and (
        not isinstance(colors.box_color, str) or not _HEX_COLOR_RE.match(colors.box_color)
    ):
        raise BrandKitValidationError("box_color must be None or a #RRGGBB / #RRGGBBAA hex color")
    if colors.font_size is not None and not (16 <= int(colors.font_size) <= 200):
        raise BrandKitValidationError("font_size must be in 16..200")
    if colors.stroke_width is not None and not (0 <= int(colors.stroke_width) <= 20):
        raise BrandKitValidationError("stroke_width must be in 0..20")
    if colors.y_ratio is not None and not (0.0 <= float(colors.y_ratio) <= 1.0):
        raise BrandKitValidationError("y_ratio must be in 0.0..1.0")
    return BrandColorsSpec(
        primary_text_color=colors.primary_text_color.upper(),
        stroke_color=colors.stroke_color.upper(),
        box_color=colors.box_color.upper() if colors.box_color is not None else None,
        highlight_color=colors.highlight_color.upper(),
        font_size=int(colors.font_size) if colors.font_size is not None else None,
        stroke_width=int(colors.stroke_width) if colors.stroke_width is not None else None,
        y_ratio=float(colors.y_ratio) if colors.y_ratio is not None else None,
    )


def validate_lower_third_style(style: LowerThirdStyleSpec) -> LowerThirdStyleSpec:
    """Validate lower-third colors, typography bounds, padding, and position."""
    for label, val in (("bg_color", style.bg_color), ("text_color", style.text_color)):
        if not isinstance(val, str) or not _HEX_COLOR_RE.match(val):
            raise BrandKitValidationError(f"lower_third.{label} must be a #RRGGBB or #RRGGBBAA hex color")
    if style.position not in LOWER_THIRD_POSITIONS:
        raise BrandKitValidationError(f"lower_third.position must be one of {', '.join(LOWER_THIRD_POSITIONS)}")
    if not (14 <= int(style.font_size) <= 120):
        raise BrandKitValidationError("lower_third.font_size must be in 14..120")
    if not (0 <= int(style.padding) <= 100):
        raise BrandKitValidationError("lower_third.padding must be in 0..100")
    if not (0 <= int(style.margin_bottom) <= 400):
        raise BrandKitValidationError("lower_third.margin_bottom must be in 0..400")
    clean_font = re.sub(r"[\x00-\x1f\x7f]+", " ", str(style.font_name or "Montserrat-Bold")).strip()[:120]
    return LowerThirdStyleSpec(
        bg_color=style.bg_color.upper(),
        text_color=style.text_color.upper(),
        font_name=clean_font or "Montserrat-Bold",
        font_size=int(style.font_size),
        position=style.position,
        padding=int(style.padding),
        margin_bottom=int(style.margin_bottom),
    )


def _check_no_symlinks_under(
    storage_root: Path,
    relative_parts: tuple[str, ...],
    *,
    create_dirs: bool,
) -> Path:
    if storage_root.exists() and storage_root.is_symlink():
        raise BrandKitNotFoundError("brand kit not found")
    if create_dirs:
        storage_root.mkdir(parents=True, exist_ok=True)
    if not storage_root.exists():
        return storage_root.joinpath(*relative_parts)

    root_resolved = storage_root.resolve()
    cur = storage_root
    for idx, part in enumerate(relative_parts):
        if not part or part in (".", "..") or "/" in part or "\\" in part:
            raise BrandKitNotFoundError("brand kit not found")
        cur = cur / part
        if cur.is_symlink():
            raise BrandKitNotFoundError("brand kit not found")
        is_last = idx == len(relative_parts) - 1
        if create_dirs and not is_last:
            cur.mkdir(parents=True, exist_ok=True)
        if cur.exists() and not cur.resolve().is_relative_to(root_resolved):
            raise BrandKitNotFoundError("brand kit not found")
    return cur


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _read_bounded_bytes(source: bytes | Path, *, max_bytes: int, kind_label: str) -> bytes:
    if isinstance(source, bytes):
        if not source:
            raise BrandKitValidationError(f"{kind_label} file is empty")
        if len(source) > max_bytes:
            raise BrandKitValidationError(f"{kind_label} exceeds maximum size of {max_bytes} bytes")
        return source
    src_path = Path(source)
    if not src_path.is_file():
        raise BrandKitValidationError(f"{kind_label} source file does not exist")
    size = src_path.stat().st_size
    if size <= 0:
        raise BrandKitValidationError(f"{kind_label} file is empty")
    if size > max_bytes:
        raise BrandKitValidationError(f"{kind_label} exceeds maximum size of {max_bytes} bytes")
    return src_path.read_bytes()


def _ffprobe_isolated(path: Path, *, demuxer: str, timeout: int = PROBE_TIMEOUT_S) -> dict[str, Any]:
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("ffprobe is not installed")
    cmd = [
        exe,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-probesize",
        "50M",
        "-analyzeduration",
        "20M",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-f",
        demuxer,
        str(path),
    ]
    try:
        proc = run_bounded(
            cmd,
            timeout=float(timeout),
            env=_scrubbed_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise BrandKitValidationError("brand clip probe timed out") from exc
    except OutputLimitExceeded as exc:
        raise BrandKitValidationError("brand clip probe output exceeded limit") from exc
    if proc.returncode != 0:
        raise BrandKitValidationError("corrupt or unsupported brand video clip")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise BrandKitValidationError("unreadable brand clip metadata") from exc


def _store_and_validate_logo(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID,
    kit_id: uuid.UUID,
    spec_in: LogoWatermarkInput,
    role: Literal["logo", "watermark"] = "logo",
) -> LogoWatermarkSpec:
    if spec_in.position not in WATERMARK_POSITIONS:
        raise BrandKitValidationError(f"unsupported {role} watermark position")
    if not (0.05 <= float(spec_in.opacity) <= 1.0):
        raise BrandKitValidationError(f"{role} opacity must be between 0.05 and 1.0")
    if not (0.05 <= float(spec_in.scale_width_ratio) <= 0.40):
        raise BrandKitValidationError(f"{role} scale_width_ratio must be between 0.05 and 0.40")
    if not (0 <= int(spec_in.margin_px) <= 240):
        raise BrandKitValidationError(f"{role} margin_px must be between 0 and 240")

    raw = _read_bounded_bytes(spec_in.data, max_bytes=MAX_LOGO_BYTES, kind_label=role)
    kit_dir = _check_no_symlinks_under(
        storage_root,
        ("tenants", str(tenant_id), "brand_kits", str(kit_id)),
        create_dirs=True,
    )
    kit_dir.mkdir(parents=True, exist_ok=True)
    part = kit_dir / f".{uuid.uuid4().hex}.{role}.part"
    try:
        part.write_bytes(raw)
        try:
            family = ingest.sniff_image(part)
        except ingest.UploadRejected as exc:
            raise BrandKitValidationError(f"{role} must be a PNG, WebP, or JPEG image") from exc

        expected_pil_fmt, canonical_ext = _IMAGE_FORMATS[family]
        try:
            with Image.open(part) as probe_img:
                width, height = probe_img.size
                if (probe_img.format or "").upper() != expected_pil_fmt:
                    raise BrandKitValidationError(f"{role} header does not match image magic bytes")
                if not (1 <= width <= ingest.MAX_DIMENSION and 1 <= height <= ingest.MAX_DIMENSION):
                    raise BrandKitValidationError(
                        f"{role} dimensions {width}x{height} are outside 1..{ingest.MAX_DIMENSION} pixels"
                    )
                if width * height > MAX_IMAGE_PIXELS:
                    raise BrandKitValidationError(f"{role} pixel count exceeds decompression-bomb limit")
                probe_img.verify()
            with Image.open(part) as decode_img:
                decode_img.load()
                has_alpha = decode_img.mode in ("RGBA", "LA") or (
                    decode_img.mode == "P" and "transparency" in decode_img.info
                )
        except BrandKitValidationError:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
            raise BrandKitValidationError(f"corrupt or unreadable {role} image") from exc

        asset_uuid = uuid.uuid4()
        file_name = f"{role}_{asset_uuid.hex}{canonical_ext}"
        rel_parts = ("tenants", str(tenant_id), "brand_kits", str(kit_id), file_name)
        dest = _check_no_symlinks_under(storage_root, rel_parts, create_dirs=True)
        os.chmod(part, 0o644)
        sha256_hex = hashlib.sha256(raw).hexdigest()
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)

    return LogoWatermarkSpec(
        asset_id=f"brand_{role}_{asset_uuid.hex[:12]}",
        rel_path="/".join(rel_parts),
        canonical_ext=canonical_ext,
        sha256=sha256_hex,
        size_bytes=len(raw),
        width=width,
        height=height,
        has_alpha=has_alpha,
        position=spec_in.position,
        opacity=float(spec_in.opacity),
        scale_width_ratio=float(spec_in.scale_width_ratio),
        margin_px=int(spec_in.margin_px),
        provenance=spec_in.provenance,
    )


def _store_and_validate_font(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID,
    kit_id: uuid.UUID,
    spec_in: BrandFontInput,
) -> BrandFontSpec:
    raw = _read_bounded_bytes(spec_in.data, max_bytes=MAX_FONT_BYTES, kind_label="font")
    safe_filename = ingest.clean_filename(spec_in.filename or "brand.ttf")
    try:
        checked = fonts.check_font(raw, safe_filename, MAX_FONT_BYTES)
    except fonts.FontRejected as exc:
        raise BrandKitValidationError(str(exc)) from exc

    font_uuid = uuid.uuid4()
    fmt: Literal["ttf", "otf"] = "otf" if checked.format == "otf" else "ttf"
    file_name = f"font_{font_uuid}.{fmt}"
    rel_parts = ("tenants", str(tenant_id), "brand_kits", str(kit_id), file_name)
    dest = _check_no_symlinks_under(storage_root, rel_parts, create_dirs=True)
    part = dest.parent / f".{uuid.uuid4().hex}.font.part"
    try:
        part.write_bytes(raw)
        os.chmod(part, 0o644)
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)

    return BrandFontSpec(
        font_id=font_uuid,
        family=checked.family,
        format=fmt,
        rel_path="/".join(rel_parts),
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        provenance=spec_in.provenance,
    )


def _store_and_validate_clip(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID,
    kit_id: uuid.UUID,
    role: Literal["intro", "outro"],
    spec_in: BrandClipInput,
) -> BrandClipSpec:
    kit_dir = _check_no_symlinks_under(
        storage_root,
        ("tenants", str(tenant_id), "brand_kits", str(kit_id)),
        create_dirs=True,
    )
    kit_dir.mkdir(parents=True, exist_ok=True)
    part = kit_dir / f".{uuid.uuid4().hex}.{role}.part"
    digest = hashlib.sha256()
    size_bytes = 0
    try:
        if isinstance(spec_in.data, bytes):
            if not spec_in.data:
                raise BrandKitValidationError(f"{role} clip is empty")
            if len(spec_in.data) > MAX_CLIP_BYTES:
                raise BrandKitValidationError(f"{role} clip exceeds {MAX_CLIP_BYTES} byte limit")
            part.write_bytes(spec_in.data)
            digest.update(spec_in.data)
            size_bytes = len(spec_in.data)
        else:
            src_path = Path(spec_in.data)
            if not src_path.is_file():
                raise BrandKitValidationError(f"{role} clip source file does not exist")
            with src_path.open("rb") as reader, part.open("wb") as writer:
                for chunk in iter(lambda: reader.read(1 << 20), b""):
                    size_bytes += len(chunk)
                    if size_bytes > MAX_CLIP_BYTES:
                        writer.close()
                        raise BrandKitValidationError(f"{role} clip exceeds {MAX_CLIP_BYTES} byte limit")
                    digest.update(chunk)
                    writer.write(chunk)
            if size_bytes <= 0:
                raise BrandKitValidationError(f"{role} clip is empty")

        try:
            family = ingest.sniff(part)
        except ingest.UploadRejected as exc:
            raise BrandKitValidationError(f"{role} clip is not an MP4, MOV, WebM, or MKV video") from exc

        demuxer = ingest.FAMILY_DEMUXERS[family]
        info = _ffprobe_isolated(part, demuxer=demuxer)
        fmt = info.get("format") or {}
        container = ingest.CONTAINERS.get(fmt.get("format_name", ""))
        if container is None or container != demuxer:
            raise BrandKitValidationError(f"{role} clip container does not match magic bytes")

        streams = info.get("streams") or []
        video_streams = [
            s
            for s in streams
            if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
        ]
        if not video_streams:
            raise BrandKitValidationError(f"{role} clip has no video stream")
        v_stream = video_streams[0]
        v_codec = str(v_stream.get("codec_name") or "")
        if v_codec not in ingest.VIDEO_CODECS:
            raise BrandKitValidationError(f"unsupported {role} video codec; use {ingest.VIDEO_CODEC_HINT}")

        width = int(v_stream.get("width") or 0)
        height = int(v_stream.get("height") or 0)
        if not (16 <= width <= ingest.MAX_DIMENSION and 16 <= height <= ingest.MAX_DIMENSION):
            raise BrandKitValidationError(
                f"{role} clip dimensions {width}x{height} are outside 16..{ingest.MAX_DIMENSION} pixels"
            )

        try:
            duration_ms = round(float(fmt.get("duration") or v_stream.get("duration")) * 1000)
        except (TypeError, ValueError) as exc:
            raise BrandKitValidationError(f"{role} clip has no readable duration") from exc
        if not (MIN_CLIP_DURATION_MS <= duration_ms <= MAX_CLIP_DURATION_MS):
            raise BrandKitValidationError(
                f"{role} clip duration {duration_ms}ms must be between "
                f"{MIN_CLIP_DURATION_MS}ms and {MAX_CLIP_DURATION_MS}ms"
            )

        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        has_audio = bool(audio_streams)
        a_codec: str | None = None
        if has_audio:
            a_codec = str(audio_streams[0].get("codec_name") or "")
            if a_codec not in ingest.AUDIO_CODECS:
                raise BrandKitValidationError(f"unsupported {role} audio codec")

        canonical_ext = ".mp4" if container == "mov" else ".webm"
        asset_uuid = uuid.uuid4()
        file_name = f"{role}_{asset_uuid.hex}{canonical_ext}"
        rel_parts = ("tenants", str(tenant_id), "brand_kits", str(kit_id), file_name)
        dest = _check_no_symlinks_under(storage_root, rel_parts, create_dirs=True)
        os.chmod(part, 0o644)
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)

    return BrandClipSpec(
        asset_id=f"brand_{role}_{asset_uuid.hex[:12]}",
        rel_path="/".join(rel_parts),
        canonical_ext=canonical_ext,
        container=container,
        sha256=digest.hexdigest(),
        size_bytes=size_bytes,
        duration_ms=duration_ms,
        width=width,
        height=height,
        has_audio=has_audio,
        video_codec=v_codec,
        audio_codec=a_codec,
        provenance=spec_in.provenance,
    )


@contextmanager
def _open_catalog(storage_root: Path, *, create_if_missing: bool) -> Iterator[sqlite3.Connection | None]:
    db_path = _check_no_symlinks_under(
        storage_root,
        ("catalog", "brand_kits.sqlite3"),
        create_dirs=create_if_missing,
    )
    if not create_if_missing and not db_path.is_file():
        yield None
        return
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS brand_kits (
                tenant_id TEXT NOT NULL,
                kit_id TEXT NOT NULL,
                name TEXT NOT NULL,
                slug TEXT NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 0,
                logo_json TEXT,
                watermark_json TEXT,
                lower_third_json TEXT,
                colors_json TEXT NOT NULL,
                font_json TEXT,
                intro_json TEXT,
                outro_json TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                PRIMARY KEY (tenant_id, kit_id)
            )
            """
        )

        def columns() -> set[str]:
            return {r["name"] for r in conn.execute("PRAGMA table_info(brand_kits)")}

        additions = ("watermark_json", "lower_third_json")
        if not columns().issuperset(additions):
            # Another process can finish the upgrade while this connection waits for the write lock.
            conn.execute("BEGIN IMMEDIATE")
            existing = columns()
            for column in additions:
                if column not in existing:
                    conn.execute(f"ALTER TABLE brand_kits ADD COLUMN {column} TEXT")
            conn.commit()
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_brand_kits_tenant_active "
            "ON brand_kits (tenant_id, status, is_default, updated_at)"
        )
        yield conn
    finally:
        conn.close()


def _row_to_brand_kit(row: sqlite3.Row) -> BrandKit:
    keys = set(row.keys())
    wm_raw = row["watermark_json"] if "watermark_json" in keys else None
    lt_raw = row["lower_third_json"] if "lower_third_json" in keys else None
    return BrandKit(
        kit_id=uuid.UUID(str(row["kit_id"])),
        tenant_id=uuid.UUID(str(row["tenant_id"])),
        name=str(row["name"]),
        slug=str(row["slug"]),
        is_default=bool(row["is_default"]),
        logo=LogoWatermarkSpec.from_dict(json.loads(row["logo_json"])) if row["logo_json"] else None,
        colors=BrandColorsSpec.from_dict(json.loads(row["colors_json"])),
        font=BrandFontSpec.from_dict(json.loads(row["font_json"])) if row["font_json"] else None,
        intro_clip=BrandClipSpec.from_dict(json.loads(row["intro_json"])) if row["intro_json"] else None,
        outro_clip=BrandClipSpec.from_dict(json.loads(row["outro_json"])) if row["outro_json"] else None,
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
        watermark=LogoWatermarkSpec.from_dict(json.loads(wm_raw)) if wm_raw else None,
        lower_third=LowerThirdStyleSpec.from_dict(json.loads(lt_raw)) if lt_raw else None,
    )


def upsert_brand_kit(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    name: str = "Default Brand Kit",
    slug: str | None = None,
    kit_id: uuid.UUID | str | None = None,
    is_default: bool = False,
    unset_default: bool = False,
    logo: LogoWatermarkInput | None = None,
    watermark: LogoWatermarkInput | None = None,
    lower_third: LowerThirdStyleSpec | None = None,
    colors: BrandColorsSpec | None = None,
    font: BrandFontInput | None = None,
    intro_clip: BrandClipInput | None = None,
    outro_clip: BrandClipInput | None = None,
    clear_logo: bool = False,
    clear_watermark: bool = False,
    clear_lower_third: bool = False,
    clear_font: bool = False,
    clear_intro: bool = False,
    clear_outro: bool = False,
    logo_position: WatermarkPosition | None = None,
    logo_opacity: float | None = None,
    logo_scale_width_ratio: float | None = None,
    logo_margin_px: int | None = None,
    watermark_position: WatermarkPosition | None = None,
    watermark_opacity: float | None = None,
    watermark_scale_width_ratio: float | None = None,
    watermark_margin_px: int | None = None,
    now: datetime | None = None,
) -> BrandKit:
    """Create or update a tenant-scoped brand kit after validating all media, colors, and fonts."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    k_uuid = _parse_uuid_or_404(kit_id) if kit_id is not None else uuid.uuid4()
    clean_name, clean_slug = _clean_kit_name_and_slug(name, slug)
    ts = now if now is not None else datetime.now(UTC)
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise BrandKitValidationError("now must be timezone-aware")

    # Verify cross-tenant ownership if updating a specific kit_id.
    existing: BrandKit | None = None
    with _open_catalog(storage_root, create_if_missing=True) as conn:
        assert conn is not None
        if kit_id is not None:
            any_row = conn.execute(
                "SELECT * FROM brand_kits WHERE kit_id = ?",
                (str(k_uuid),),
            ).fetchone()
            if any_row is not None:
                if str(any_row["tenant_id"]) != str(t_uuid) or str(any_row["status"]) != "active":
                    raise BrandKitNotFoundError("brand kit not found")
                existing = _row_to_brand_kit(any_row)

    checked_colors = validate_brand_colors(
        colors if colors is not None else (existing.colors if existing is not None else BrandColorsSpec())
    )

    written_paths: list[Path] = []
    obsolete_rel_paths: list[str] = []
    try:
        logo_spec: LogoWatermarkSpec | None
        if clear_logo:
            logo_spec = None
            if existing is not None and existing.logo is not None:
                obsolete_rel_paths.append(existing.logo.rel_path)
        elif logo is not None:
            logo_spec = _store_and_validate_logo(storage_root, tenant_id=t_uuid, kit_id=k_uuid, spec_in=logo)
            written_paths.append(storage_root / logo_spec.rel_path)
            if existing is not None and existing.logo is not None and existing.logo.rel_path != logo_spec.rel_path:
                obsolete_rel_paths.append(existing.logo.rel_path)
        elif existing is not None and existing.logo is not None:
            new_pos = logo_position if logo_position is not None else existing.logo.position
            new_opacity = float(logo_opacity) if logo_opacity is not None else existing.logo.opacity
            new_scale = (
                float(logo_scale_width_ratio) if logo_scale_width_ratio is not None else existing.logo.scale_width_ratio
            )
            new_margin = int(logo_margin_px) if logo_margin_px is not None else existing.logo.margin_px
            if new_pos not in WATERMARK_POSITIONS:
                raise BrandKitValidationError("unsupported logo watermark position")
            if not (0.05 <= new_opacity <= 1.0):
                raise BrandKitValidationError("logo opacity must be between 0.05 and 1.0")
            if not (0.05 <= new_scale <= 0.40):
                raise BrandKitValidationError("logo scale_width_ratio must be between 0.05 and 0.40")
            if not (0 <= new_margin <= 240):
                raise BrandKitValidationError("logo margin_px must be between 0 and 240")
            logo_spec = LogoWatermarkSpec(
                asset_id=existing.logo.asset_id,
                rel_path=existing.logo.rel_path,
                canonical_ext=existing.logo.canonical_ext,
                sha256=existing.logo.sha256,
                size_bytes=existing.logo.size_bytes,
                width=existing.logo.width,
                height=existing.logo.height,
                has_alpha=existing.logo.has_alpha,
                position=new_pos,
                opacity=new_opacity,
                scale_width_ratio=new_scale,
                margin_px=new_margin,
                provenance=existing.logo.provenance,
            )
        else:
            if any(v is not None for v in (logo_position, logo_opacity, logo_scale_width_ratio, logo_margin_px)):
                raise BrandKitValidationError("cannot update logo placement settings before uploading a logo")
            logo_spec = None

        watermark_spec: LogoWatermarkSpec | None
        if clear_watermark:
            watermark_spec = None
            if existing is not None and existing.watermark is not None:
                obsolete_rel_paths.append(existing.watermark.rel_path)
        elif watermark is not None:
            watermark_spec = _store_and_validate_logo(
                storage_root, tenant_id=t_uuid, kit_id=k_uuid, spec_in=watermark, role="watermark"
            )
            written_paths.append(storage_root / watermark_spec.rel_path)
            if (
                existing is not None
                and existing.watermark is not None
                and existing.watermark.rel_path != watermark_spec.rel_path
            ):
                obsolete_rel_paths.append(existing.watermark.rel_path)
        elif existing is not None and existing.watermark is not None:
            new_pos = watermark_position if watermark_position is not None else existing.watermark.position
            new_opacity = float(watermark_opacity) if watermark_opacity is not None else existing.watermark.opacity
            new_scale = (
                float(watermark_scale_width_ratio)
                if watermark_scale_width_ratio is not None
                else existing.watermark.scale_width_ratio
            )
            new_margin = int(watermark_margin_px) if watermark_margin_px is not None else existing.watermark.margin_px
            if new_pos not in WATERMARK_POSITIONS:
                raise BrandKitValidationError("unsupported watermark position")
            if not (0.05 <= new_opacity <= 1.0):
                raise BrandKitValidationError("watermark opacity must be between 0.05 and 1.0")
            if not (0.05 <= new_scale <= 0.40):
                raise BrandKitValidationError("watermark scale_width_ratio must be between 0.05 and 0.40")
            if not (0 <= new_margin <= 240):
                raise BrandKitValidationError("watermark margin_px must be between 0 and 240")
            watermark_spec = LogoWatermarkSpec(
                asset_id=existing.watermark.asset_id,
                rel_path=existing.watermark.rel_path,
                canonical_ext=existing.watermark.canonical_ext,
                sha256=existing.watermark.sha256,
                size_bytes=existing.watermark.size_bytes,
                width=existing.watermark.width,
                height=existing.watermark.height,
                has_alpha=existing.watermark.has_alpha,
                position=new_pos,
                opacity=new_opacity,
                scale_width_ratio=new_scale,
                margin_px=new_margin,
                provenance=existing.watermark.provenance,
            )
        else:
            if any(
                v is not None
                for v in (watermark_position, watermark_opacity, watermark_scale_width_ratio, watermark_margin_px)
            ):
                raise BrandKitValidationError("cannot update watermark placement settings before uploading a watermark")
            watermark_spec = None

        lower_third_spec: LowerThirdStyleSpec | None
        if clear_lower_third:
            lower_third_spec = None
        elif lower_third is not None:
            lower_third_spec = validate_lower_third_style(lower_third)
        else:
            lower_third_spec = existing.lower_third if existing is not None else None

        font_spec: BrandFontSpec | None
        if clear_font:
            font_spec = None
            if existing is not None and existing.font is not None:
                obsolete_rel_paths.append(existing.font.rel_path)
        elif font is not None:
            font_spec = _store_and_validate_font(storage_root, tenant_id=t_uuid, kit_id=k_uuid, spec_in=font)
            written_paths.append(storage_root / font_spec.rel_path)
            if existing is not None and existing.font is not None and existing.font.rel_path != font_spec.rel_path:
                obsolete_rel_paths.append(existing.font.rel_path)
        else:
            font_spec = existing.font if existing is not None else None

        intro_spec: BrandClipSpec | None
        if clear_intro:
            intro_spec = None
            if existing is not None and existing.intro_clip is not None:
                obsolete_rel_paths.append(existing.intro_clip.rel_path)
        elif intro_clip is not None:
            intro_spec = _store_and_validate_clip(
                storage_root, tenant_id=t_uuid, kit_id=k_uuid, role="intro", spec_in=intro_clip
            )
            written_paths.append(storage_root / intro_spec.rel_path)
            if (
                existing is not None
                and existing.intro_clip is not None
                and existing.intro_clip.rel_path != intro_spec.rel_path
            ):
                obsolete_rel_paths.append(existing.intro_clip.rel_path)
        else:
            intro_spec = existing.intro_clip if existing is not None else None

        outro_spec: BrandClipSpec | None
        if clear_outro:
            outro_spec = None
            if existing is not None and existing.outro_clip is not None:
                obsolete_rel_paths.append(existing.outro_clip.rel_path)
        elif outro_clip is not None:
            outro_spec = _store_and_validate_clip(
                storage_root, tenant_id=t_uuid, kit_id=k_uuid, role="outro", spec_in=outro_clip
            )
            written_paths.append(storage_root / outro_spec.rel_path)
            if (
                existing is not None
                and existing.outro_clip is not None
                and existing.outro_clip.rel_path != outro_spec.rel_path
            ):
                obsolete_rel_paths.append(existing.outro_clip.rel_path)
        else:
            outro_spec = existing.outro_clip if existing is not None else None

        created_at = existing.created_at if existing is not None else ts
        if unset_default:
            effective_default = False
        else:
            effective_default = bool(is_default) or (existing.is_default if existing is not None else False)

        with _open_catalog(storage_root, create_if_missing=True) as conn:
            assert conn is not None
            conn.execute("BEGIN IMMEDIATE")
            try:
                if is_default and not unset_default:
                    conn.execute(
                        "UPDATE brand_kits SET is_default = 0 WHERE tenant_id = ? AND status = 'active'",
                        (str(t_uuid),),
                    )
                conn.execute(
                    """
                    INSERT INTO brand_kits (
                        tenant_id, kit_id, name, slug, is_default,
                        logo_json, watermark_json, lower_third_json,
                        colors_json, font_json, intro_json, outro_json,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    ON CONFLICT(tenant_id, kit_id) DO UPDATE SET
                        name = excluded.name,
                        slug = excluded.slug,
                        is_default = excluded.is_default,
                        logo_json = excluded.logo_json,
                        watermark_json = excluded.watermark_json,
                        lower_third_json = excluded.lower_third_json,
                        colors_json = excluded.colors_json,
                        font_json = excluded.font_json,
                        intro_json = excluded.intro_json,
                        outro_json = excluded.outro_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(t_uuid),
                        str(k_uuid),
                        clean_name,
                        clean_slug,
                        1 if effective_default else 0,
                        json.dumps(logo_spec.to_dict()) if logo_spec is not None else None,
                        json.dumps(watermark_spec.to_dict()) if watermark_spec is not None else None,
                        json.dumps(lower_third_spec.to_dict()) if lower_third_spec is not None else None,
                        json.dumps(checked_colors.to_dict()),
                        json.dumps(font_spec.to_dict()) if font_spec is not None else None,
                        json.dumps(intro_spec.to_dict()) if intro_spec is not None else None,
                        json.dumps(outro_spec.to_dict()) if outro_spec is not None else None,
                        created_at.isoformat(),
                        ts.isoformat(),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    except Exception:
        for p in written_paths:
            if p.exists() and not p.is_symlink():
                p.unlink(missing_ok=True)
        raise

    for rel in obsolete_rel_paths:
        parts = tuple(rel.split("/"))
        target = _check_no_symlinks_under(storage_root, parts, create_dirs=False)
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)

    return BrandKit(
        kit_id=k_uuid,
        tenant_id=t_uuid,
        name=clean_name,
        slug=clean_slug,
        is_default=effective_default,
        logo=logo_spec,
        colors=checked_colors,
        font=font_spec,
        intro_clip=intro_spec,
        outro_clip=outro_spec,
        created_at=created_at,
        updated_at=ts,
        watermark=watermark_spec,
        lower_third=lower_third_spec,
    )


def get_brand_kit(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    kit_id: uuid.UUID | str,
) -> BrandKit:
    """Fetch an active brand kit owned by `tenant_id`; raises BrandKitNotFoundError (404) otherwise."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    k_uuid = _parse_uuid_or_404(kit_id)
    _check_no_symlinks_under(storage_root, ("tenants", str(t_uuid), "brand_kits", str(k_uuid)), create_dirs=False)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            raise BrandKitNotFoundError("brand kit not found")
        row = conn.execute(
            "SELECT * FROM brand_kits WHERE tenant_id = ? AND kit_id = ? AND status = 'active'",
            (str(t_uuid), str(k_uuid)),
        ).fetchone()
        if row is None:
            raise BrandKitNotFoundError("brand kit not found")
        return _row_to_brand_kit(row)


def get_default_brand_kit(storage_root: Path, tenant_id: uuid.UUID | str) -> BrandKit:
    """Fetch `tenant_id`'s default active brand kit; raises BrandKitNotFoundError (404) when unset."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            raise BrandKitNotFoundError("default brand kit not found")
        row = conn.execute(
            "SELECT * FROM brand_kits WHERE tenant_id = ? AND status = 'active' AND is_default = 1 "
            "ORDER BY updated_at DESC LIMIT 1",
            (str(t_uuid),),
        ).fetchone()
        if row is None:
            raise BrandKitNotFoundError("default brand kit not found")
        kit = _row_to_brand_kit(row)
    _check_no_symlinks_under(storage_root, ("tenants", str(t_uuid), "brand_kits", str(kit.kit_id)), create_dirs=False)
    return kit


def list_brand_kits(storage_root: Path, tenant_id: uuid.UUID | str) -> list[BrandKit]:
    """List active brand kits belonging to `tenant_id`, default kit first."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT * FROM brand_kits WHERE tenant_id = ? AND status = 'active' "
            "ORDER BY is_default DESC, updated_at DESC, kit_id ASC",
            (str(t_uuid),),
        ).fetchall()
        return [_row_to_brand_kit(r) for r in rows]


def delete_brand_kit(
    storage_root: Path,
    tenant_id: uuid.UUID | str,
    kit_id: uuid.UUID | str,
) -> None:
    """Soft-delete a tenant's brand kit and unlink its owned files; raises 404 if missing/cross-tenant."""
    kit = get_brand_kit(storage_root, tenant_id, kit_id)
    with _open_catalog(storage_root, create_if_missing=False) as conn:
        if conn is None:
            raise BrandKitNotFoundError("brand kit not found")
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE brand_kits SET status = 'deleted', is_default = 0, deleted_at = ? "
                "WHERE tenant_id = ? AND kit_id = ? AND status = 'active'",
                (datetime.now(UTC).isoformat(), str(kit.tenant_id), str(kit.kit_id)),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise BrandKitNotFoundError("brand kit not found")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    for rel in (
        kit.logo.rel_path if kit.logo else None,
        kit.watermark.rel_path if kit.watermark else None,
        kit.font.rel_path if kit.font else None,
        kit.intro_clip.rel_path if kit.intro_clip else None,
        kit.outro_clip.rel_path if kit.outro_clip else None,
    ):
        if rel is None:
            continue
        parts = tuple(rel.split("/"))
        target = _check_no_symlinks_under(storage_root, parts, create_dirs=False)
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)


def _verify_stored_kit_file(storage_root: Path, *, rel_path: str, expected_sha256: str, expected_size: int) -> Path:
    parts = tuple(rel_path.split("/"))
    if len(parts) < 5 or parts[0] != "tenants" or parts[2] != "brand_kits":
        raise BrandKitNotFoundError("brand kit file not found")
    target = _check_no_symlinks_under(storage_root, parts, create_dirs=False)
    if target.is_symlink() or not target.is_file():
        raise BrandKitNotFoundError("brand kit file not found")
    actual_sha, actual_size = _sha256_file(target)
    if actual_size != expected_size or actual_sha != expected_sha256:
        raise BrandKitTamperError("brand kit file failed SHA-256 integrity check")
    return target


def _link_or_copy_verified(src: Path, dst: Path, *, expected_sha256: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        raise BrandKitNotFoundError("staged destination cannot be a symlink")
    if dst.is_file():
        cur_sha, _ = _sha256_file(dst)
        if cur_sha == expected_sha256:
            return
        dst.unlink()
    try:
        os.link(src, dst)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP):
            raise
    tmp_dst = dst.parent / f".{uuid.uuid4().hex}.stage"
    try:
        shutil.copyfile(src, tmp_dst)
        copied_sha, _ = _sha256_file(tmp_dst)
        if copied_sha != expected_sha256:
            raise BrandKitTamperError("staged brand kit file failed SHA-256 verification")
        os.chmod(tmp_dst, 0o644)
        tmp_dst.replace(dst)
    finally:
        tmp_dst.unlink(missing_ok=True)


def _render_logo_watermark_canvas(
    logo_src: Path,
    *,
    logo_spec: LogoWatermarkSpec,
    canvas_width: int,
    canvas_height: int,
    out_png: Path,
) -> str:
    target_w = max(16, round(canvas_width * logo_spec.scale_width_ratio))
    max_h = max(16, canvas_height - 2 * logo_spec.margin_px)

    with Image.open(logo_src) as raw_img:
        rgba = raw_img.convert("RGBA")

    src_w, src_h = rgba.size
    scale = target_w / max(1, src_w)
    if round(src_h * scale) > max_h:
        scale = max_h / max(1, src_h)
    new_w = max(1, round(src_w * scale))
    new_h = max(1, round(src_h * scale))
    if (new_w, new_h) != (src_w, src_h):
        rgba = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

    safe_margin = max(
        0,
        min(logo_spec.margin_px, (canvas_width - new_w) // 2, (canvas_height - new_h) // 2),
    )
    pos = logo_spec.position
    if pos == "top-left":
        x_pos, y_pos = safe_margin, safe_margin
    elif pos == "top-right":
        x_pos, y_pos = canvas_width - new_w - safe_margin, safe_margin
    elif pos == "bottom-left":
        x_pos, y_pos = safe_margin, canvas_height - new_h - safe_margin
    elif pos == "bottom-right":
        x_pos, y_pos = canvas_width - new_w - safe_margin, canvas_height - new_h - safe_margin
    elif pos == "bottom-center":
        x_pos, y_pos = (canvas_width - new_w) // 2, canvas_height - new_h - safe_margin
    elif pos == "center":
        x_pos, y_pos = (canvas_width - new_w) // 2, (canvas_height - new_h) // 2
    else:
        x_pos, y_pos = (canvas_width - new_w) // 2, safe_margin

    canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    canvas.alpha_composite(rgba, dest=(x_pos, y_pos))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = out_png.parent / f".{uuid.uuid4().hex}.watermark.png"
    try:
        canvas.save(tmp_png, format="PNG")
        os.chmod(tmp_png, 0o644)
        canvas_sha, _ = _sha256_file(tmp_png)
        tmp_png.replace(out_png)
    finally:
        tmp_png.unlink(missing_ok=True)
    return canvas_sha


def _hex_to_rgba(value: str) -> tuple[int, int, int, int]:
    cleaned = value.lstrip("#")
    r, g, b = (int(cleaned[i : i + 2], 16) for i in (0, 2, 4))
    a = int(cleaned[6:8], 16) if len(cleaned) == 8 else 255
    return r, g, b, a


def _wrap_text_lines(draw: Any, text: str, font: Any, max_width: float) -> list[str]:
    """Word-wrap *text* (falling back to character splitting for long tokens) so every line fits *max_width*."""
    words = text.split()
    if not words:
        return [" "]
    lines: list[str] = []
    cur = ""
    for word in words:
        candidate = f"{cur} {word}".strip() if cur else word
        if draw.textlength(candidate, font=font) <= max_width:
            cur = candidate
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if draw.textlength(word, font=font) <= max_width:
            cur = word
            continue
        piece = ""
        for ch in word:
            if piece and draw.textlength(piece + ch, font=font) > max_width:
                lines.append(piece)
                piece = ch
            else:
                piece += ch
        cur = piece
    if cur:
        lines.append(cur)
    return lines or [" "]


def _lower_third_font_matches_kit_font(lt_font_name: str, kit_font: BrandFontSpec) -> bool:
    """Return True only when the requested lower-third font matches the kit's stored caption font."""
    req = re.sub(r"[^a-z0-9]+", "", lt_font_name.strip().lower())
    if not req:
        return True
    fam = re.sub(r"[^a-z0-9]+", "", kit_font.family.strip().lower())
    return req == fam


def render_lower_third_canvas(
    text: str,
    *,
    subtitle: str = "",
    style: LowerThirdStyleSpec | None = None,
    canvas_width: int,
    canvas_height: int,
    out_png: Path,
    font_path: Path | None = None,
) -> str:
    """Render a transparent RGBA lower-third overlay PNG using Pillow and return its SHA-256."""
    from PIL import ImageDraw, ImageFont

    from video_studio.caption_presets import resolve_bundled_font_path
    from video_studio.text_shaping import select_font_path

    checked = (style or LowerThirdStyleSpec()).validate()
    base_font = (
        font_path if (font_path is not None and font_path.is_file()) else resolve_bundled_font_path(checked.font_name)
    )
    resolved_font = select_font_path(f"{text} {subtitle}".strip() or " ", preferred=base_font)
    scale = min(canvas_width, canvas_height) / 1080.0
    title_px = max(16, round(checked.font_size * scale))
    pad = max(8, round(checked.padding * scale))
    margin_b = max(8, round(checked.margin_bottom * scale))
    side_margin = max(16, round((checked.padding + 20) * scale))

    canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    title_str = text.strip() or " "
    sub_str = subtitle.strip()
    max_box_w = max(80, canvas_width - 2 * side_margin)
    max_text_w = max(40, max_box_w - 2 * pad)
    max_box_h = max(60, int(canvas_height * 0.45))

    # Fit wrapped title + subtitle cleanly inside max_text_w and max_box_h (shrinking font if needed)
    while True:
        sub_px = max(10, round(title_px * 0.68))
        title_font = ImageFont.truetype(str(resolved_font), title_px)
        sub_font = ImageFont.truetype(str(resolved_font), sub_px)
        title_lines = _wrap_text_lines(draw, title_str, title_font, max_text_w)
        sub_lines = _wrap_text_lines(draw, sub_str, sub_font, max_text_w) if sub_str else []
        title_step = max(title_px + 2, round(title_px * 1.18))
        sub_step = max(sub_px + 2, round(sub_px * 1.18))
        section_gap = round(title_px * 0.25) if sub_lines else 0
        title_block_h = title_px + max(0, len(title_lines) - 1) * title_step
        sub_block_h = (sub_px + max(0, len(sub_lines) - 1) * sub_step) if sub_lines else 0
        content_h = title_block_h + (section_gap + sub_block_h if sub_lines else 0)
        box_h = round(content_h + 2 * pad)
        if box_h <= max_box_h or title_px <= 11:
            break
        title_px = max(11, title_px - 2)

    line_widths = [draw.textlength(line, font=title_font) for line in title_lines] + [
        draw.textlength(line, font=sub_font) for line in sub_lines
    ]
    content_w = max(line_widths) if line_widths else 0.0
    box_w = min(max_box_w, round(content_w + 2 * pad))

    if checked.position == "bottom-center":
        box_x = max(0, (canvas_width - box_w) // 2)
    elif checked.position == "bottom-right":
        box_x = max(0, canvas_width - box_w - side_margin)
    else:
        box_x = side_margin
    box_y = max(0, canvas_height - margin_b - box_h)

    radius = max(4, round(pad * 0.4))
    draw.rounded_rectangle(
        [box_x, box_y, box_x + box_w, box_y + box_h],
        radius=radius,
        fill=_hex_to_rgba(checked.bg_color),
    )
    text_rgba = _hex_to_rgba(checked.text_color)
    cur_y = box_y + pad
    for line in title_lines:
        draw.text((box_x + pad, cur_y), line, font=title_font, fill=text_rgba)
        cur_y += title_step
    if sub_lines:
        cur_y = box_y + pad + title_block_h + section_gap
        sub_rgba = (text_rgba[0], text_rgba[1], text_rgba[2], round(text_rgba[3] * 0.82))
        for line in sub_lines:
            draw.text((box_x + pad, cur_y), line, font=sub_font, fill=sub_rgba)
            cur_y += sub_step

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = out_png.parent / f".{uuid.uuid4().hex}.lower_third.png"
    try:
        canvas.save(tmp_png, format="PNG")
        os.chmod(tmp_png, 0o644)
        sha, _ = _sha256_file(tmp_png)
        tmp_png.replace(out_png)
    finally:
        tmp_png.unlink(missing_ok=True)
    return sha


def apply_job_brand_kit(
    timeline: Timeline,
    data_dir: Path,
    job_dir: Path,
    tenant_id: object | None,
    kit_id: object | None,
    lower_thirds: tuple[dict, ...],
) -> Timeline:
    if tenant_id is None or kit_id is None:
        if lower_thirds:
            raise RenderError("lower_thirds requires a resolved tenant brand kit")
        return timeline
    overlays = [
        LowerThirdOverlay(
            text=str(item["text"]),
            subtitle=str(item.get("subtitle") or ""),
            start_ms=int(item.get("start_ms", 0)),
            duration_ms=int(item.get("duration_ms", 3000)),
        )
        for item in lower_thirds
        if isinstance(item, dict) and item.get("text")
    ]
    try:
        return apply_brand_kit_to_timeline(
            brand_kit_root(data_dir),
            tenant_id=str(tenant_id),
            kit_id=str(kit_id),
            timeline=timeline,
            job_dir=job_dir,
            lower_third_overlays=overlays,
        )
    except BrandKitError as exc:
        raise RenderError(str(exc)) from exc


def apply_brand_kit_to_timeline(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    timeline: Timeline,
    job_dir: Path,
    kit_id: uuid.UUID | str | None = None,
    lower_third_overlays: list[LowerThirdOverlay] | tuple[LowerThirdOverlay, ...] = (),
) -> Timeline:
    """Apply a tenant's BrandKit to `timeline` without mutating the input Timeline; stages assets into `job_dir`."""
    t_uuid = _parse_uuid_or_404(tenant_id)
    kit = (
        get_brand_kit(storage_root, t_uuid, kit_id)
        if kit_id is not None
        else get_default_brand_kit(storage_root, t_uuid)
    )

    base = Timeline.model_validate(timeline.model_dump(mode="json"))
    job_dir.mkdir(parents=True, exist_ok=True)

    intro_ms = kit.intro_clip.duration_ms if kit.intro_clip is not None else 0
    outro_ms = kit.outro_clip.duration_ms if kit.outro_clip is not None else 0
    body_ms = base.duration_ms
    new_duration_ms = intro_ms + body_ms + outro_ms

    new_assets: list[Asset] = list(base.assets)
    existing_ids = {a.id for a in new_assets}
    new_items: list[Item] = []

    def unique_id(candidate: str) -> str:
        if candidate not in existing_ids:
            existing_ids.add(candidate)
            return candidate
        alt = f"{candidate}_{uuid.uuid4().hex[:6]}"
        existing_ids.add(alt)
        return alt

    # 1. Prepend intro clip (visual + optional audio).
    if kit.intro_clip is not None:
        intro_src = _verify_stored_kit_file(
            storage_root,
            rel_path=kit.intro_clip.rel_path,
            expected_sha256=kit.intro_clip.sha256,
            expected_size=kit.intro_clip.size_bytes,
        )
        intro_name = f"intro_{kit.kit_id}{kit.intro_clip.canonical_ext}"
        intro_rel = f"brand/{intro_name}"
        intro_dst = _check_no_symlinks_under(job_dir, ("brand", intro_name), create_dirs=True)
        _link_or_copy_verified(intro_src, intro_dst, expected_sha256=kit.intro_clip.sha256)

        intro_vid_id = unique_id(kit.intro_clip.asset_id)
        new_assets.append(
            Asset(
                id=intro_vid_id,
                kind="video",
                path=intro_rel,
                sha256=kit.intro_clip.sha256,
                provenance=kit.intro_clip.provenance,
            )
        )
        new_items.append(VisualClip(asset_id=intro_vid_id, start_ms=0, duration_ms=intro_ms, motion="none"))

        if kit.intro_clip.has_audio:
            intro_aud_id = unique_id(f"{kit.intro_clip.asset_id}_audio")
            new_assets.append(
                Asset(
                    id=intro_aud_id,
                    kind="audio",
                    path=intro_rel,
                    sha256=kit.intro_clip.sha256,
                    provenance=kit.intro_clip.provenance,
                )
            )
            new_items.append(AudioClip(asset_id=intro_aud_id, start_ms=0, duration_ms=intro_ms, gain_db=0.0))

    # 2. Shift all body items forward by +intro_ms.
    for item in base.items:
        if isinstance(item, VisualClip):
            new_items.append(item.model_copy(update={"start_ms": item.start_ms + intro_ms}))
        elif isinstance(item, AudioClip):
            new_items.append(item.model_copy(update={"start_ms": item.start_ms + intro_ms}))
        elif isinstance(item, Caption):
            shifted_words: list[CaptionWord] | None = None
            if item.words is not None:
                shifted_words = [
                    CaptionWord(
                        text=w.text,
                        start_ms=w.start_ms + intro_ms,
                        end_ms=w.end_ms + intro_ms,
                    )
                    for w in item.words
                ]
            new_items.append(
                item.model_copy(
                    update={
                        "start_ms": item.start_ms + intro_ms,
                        "words": shifted_words,
                    }
                )
            )
        elif isinstance(item, Card):
            new_items.append(item.model_copy(update={"start_ms": item.start_ms + intro_ms}))

    # 3. Append outro clip (visual + optional audio).
    if kit.outro_clip is not None:
        outro_src = _verify_stored_kit_file(
            storage_root,
            rel_path=kit.outro_clip.rel_path,
            expected_sha256=kit.outro_clip.sha256,
            expected_size=kit.outro_clip.size_bytes,
        )
        outro_name = f"outro_{kit.kit_id}{kit.outro_clip.canonical_ext}"
        outro_rel = f"brand/{outro_name}"
        outro_dst = _check_no_symlinks_under(job_dir, ("brand", outro_name), create_dirs=True)
        _link_or_copy_verified(outro_src, outro_dst, expected_sha256=kit.outro_clip.sha256)

        outro_start = intro_ms + body_ms
        outro_vid_id = unique_id(kit.outro_clip.asset_id)
        new_assets.append(
            Asset(
                id=outro_vid_id,
                kind="video",
                path=outro_rel,
                sha256=kit.outro_clip.sha256,
                provenance=kit.outro_clip.provenance,
            )
        )
        new_items.append(VisualClip(asset_id=outro_vid_id, start_ms=outro_start, duration_ms=outro_ms, motion="none"))

        if kit.outro_clip.has_audio:
            outro_aud_id = unique_id(f"{kit.outro_clip.asset_id}_audio")
            new_assets.append(
                Asset(
                    id=outro_aud_id,
                    kind="audio",
                    path=outro_rel,
                    sha256=kit.outro_clip.sha256,
                    provenance=kit.outro_clip.provenance,
                )
            )
            new_items.append(AudioClip(asset_id=outro_aud_id, start_ms=outro_start, duration_ms=outro_ms, gain_db=0.0))

    # 4. Shift xfade CutFx boundaries by +intro_ms.
    shifted_cuts = [c.model_copy(update={"at_ms": c.at_ms + intro_ms}) for c in base.cuts]

    # 5. Apply brand caption colors and optional custom font.
    checked_colors = kit.colors.validate()
    style_updates: dict[str, Any] = {
        "text_color": checked_colors.primary_text_color,
        "stroke_color": checked_colors.stroke_color,
        "box_color": checked_colors.box_color,
    }
    if checked_colors.font_size is not None:
        style_updates["font_size"] = checked_colors.font_size
    if checked_colors.stroke_width is not None:
        style_updates["stroke_width"] = checked_colors.stroke_width
    if checked_colors.y_ratio is not None:
        style_updates["y_ratio"] = checked_colors.y_ratio
    new_caption_style: CaptionStyle = base.caption_style.model_copy(update=style_updates)

    new_caption_font = base.caption_font
    if kit.font is not None:
        font_src = _verify_stored_kit_file(
            storage_root,
            rel_path=kit.font.rel_path,
            expected_sha256=kit.font.sha256,
            expected_size=kit.font.size_bytes,
        )
        font_name = f"font_{kit.font.font_id}.{kit.font.format}"
        font_rel = f"brand/{font_name}"
        font_dst = _check_no_symlinks_under(job_dir, ("brand", font_name), create_dirs=True)
        _link_or_copy_verified(font_src, font_dst, expected_sha256=kit.font.sha256)
        new_caption_font = CaptionFont(
            id=str(kit.font.font_id),
            name=kit.font.family,
            path=font_rel,
            sha256=kit.font.sha256,
        )

    # 6. Shift existing timed Effects and attach RGBA logo watermark OverlayFx.
    fx_assets: list[EffectAsset] = list(base.effects.assets) if base.effects else []
    fx_transitions: list[TransitionFx] = (
        [t.model_copy(update={"start_ms": t.start_ms + intro_ms}) for t in base.effects.transitions]
        if base.effects
        else []
    )
    fx_overlays: list[OverlayFx] = (
        [
            o.model_copy(update={"start_ms": o.start_ms + intro_ms}) if o.start_ms is not None else o
            for o in base.effects.overlays
        ]
        if base.effects
        else []
    )
    fx_sfx: list[SfxFx] = (
        [x.model_copy(update={"start_ms": x.start_ms + intro_ms}) for x in base.effects.sfx] if base.effects else []
    )
    fx_music = base.effects.music if base.effects else None
    fx_lut = base.effects.lut if base.effects else None
    fx_caption_font = base.effects.caption_font if base.effects else None
    fx_beat_sync = base.effects.beat_sync if base.effects else False
    fx_seed = base.effects.seed if base.effects else f"brand-kit-{kit.kit_id}"

    if kit.logo is not None:
        logo_src = _verify_stored_kit_file(
            storage_root,
            rel_path=kit.logo.rel_path,
            expected_sha256=kit.logo.sha256,
            expected_size=kit.logo.size_bytes,
        )
        ov_name = f"brand_logo_{kit.kit_id}.png"
        ov_rel = f"effects/{ov_name}"
        ov_dst = _check_no_symlinks_under(job_dir, ("effects", ov_name), create_dirs=True)
        canvas_sha = _render_logo_watermark_canvas(
            logo_src,
            logo_spec=kit.logo,
            canvas_width=base.width,
            canvas_height=base.height,
            out_png=ov_dst,
        )
        fx_ids = {a.id for a in fx_assets}
        ov_id = kit.logo.asset_id if kit.logo.asset_id not in fx_ids else f"{kit.logo.asset_id}_{uuid.uuid4().hex[:6]}"
        fx_assets.append(
            EffectAsset(
                id=ov_id,
                kind="overlay",
                path=ov_rel,
                sha256=canvas_sha,
                duration_ms=None,
                provenance=kit.logo.provenance,
            )
        )
        fx_overlays.append(
            OverlayFx(
                asset_id=ov_id,
                blend="alpha",
                opacity=kit.logo.opacity,
                still=True,
            )
        )

    if kit.watermark is not None:
        wm_src = _verify_stored_kit_file(
            storage_root,
            rel_path=kit.watermark.rel_path,
            expected_sha256=kit.watermark.sha256,
            expected_size=kit.watermark.size_bytes,
        )
        wm_name = f"brand_watermark_{kit.kit_id}.png"
        wm_rel = f"effects/{wm_name}"
        wm_dst = _check_no_symlinks_under(job_dir, ("effects", wm_name), create_dirs=True)
        wm_sha = _render_logo_watermark_canvas(
            wm_src,
            logo_spec=kit.watermark,
            canvas_width=base.width,
            canvas_height=base.height,
            out_png=wm_dst,
        )
        fx_ids = {a.id for a in fx_assets}
        wm_id = (
            kit.watermark.asset_id
            if kit.watermark.asset_id not in fx_ids
            else f"{kit.watermark.asset_id}_{uuid.uuid4().hex[:6]}"
        )
        fx_assets.append(
            EffectAsset(
                id=wm_id,
                kind="overlay",
                path=wm_rel,
                sha256=wm_sha,
                duration_ms=None,
                provenance=kit.watermark.provenance,
            )
        )
        fx_overlays.append(
            OverlayFx(
                asset_id=wm_id,
                blend="alpha",
                opacity=kit.watermark.opacity,
                still=True,
            )
        )

    if lower_third_overlays:
        lt_style = kit.lower_third or LowerThirdStyleSpec()
        kit_font_dst = (job_dir / new_caption_font.path) if new_caption_font is not None else None
        # Respect the lower third's own configured font_name; only reuse the kit's staged caption font when
        # no distinct lower-third font was configured or when the names match.
        use_kit_font = (
            kit_font_dst
            if (
                kit_font_dst is not None
                and (
                    kit.lower_third is None
                    or (kit.font is not None and _lower_third_font_matches_kit_font(lt_style.font_name, kit.font))
                )
            )
            else None
        )
        for idx, lt in enumerate(lower_third_overlays):
            lt_name = f"brand_lower_third_{kit.kit_id}_{idx:02d}.png"
            lt_rel = f"effects/{lt_name}"
            lt_dst = _check_no_symlinks_under(job_dir, ("effects", lt_name), create_dirs=True)
            lt_sha = render_lower_third_canvas(
                lt.text,
                subtitle=lt.subtitle,
                style=lt_style,
                canvas_width=base.width,
                canvas_height=base.height,
                out_png=lt_dst,
                font_path=use_kit_font,
            )
            fx_ids = {a.id for a in fx_assets}
            lt_id = f"brand_lt_{idx:02d}"
            if lt_id in fx_ids:
                lt_id = f"{lt_id}_{uuid.uuid4().hex[:6]}"
            fx_assets.append(
                EffectAsset(
                    id=lt_id,
                    kind="overlay",
                    path=lt_rel,
                    sha256=lt_sha,
                    duration_ms=lt.duration_ms,
                    provenance=Provenance(source="brand-kit", license="customer-owned"),
                )
            )
            fx_overlays.append(
                OverlayFx(
                    asset_id=lt_id,
                    blend="alpha",
                    opacity=1.0,
                    still=True,
                    start_ms=intro_ms + lt.start_ms,
                    duration_ms=lt.duration_ms,
                )
            )

    new_effects: Effects | None = None
    if fx_assets and (fx_transitions or fx_overlays or fx_sfx or fx_music or fx_lut or fx_caption_font):
        new_effects = Effects(
            seed=fx_seed,
            assets=fx_assets,
            transitions=fx_transitions,
            overlays=fx_overlays,
            sfx=fx_sfx,
            music=fx_music,
            lut=fx_lut,
            caption_font=fx_caption_font,
            beat_sync=fx_beat_sync,
        )

    updated = base.model_copy(
        update={
            "duration_ms": new_duration_ms,
            "assets": new_assets,
            "items": new_items,
            "caption_style": new_caption_style,
            "effects": new_effects,
            "cuts": shifted_cuts,
            "caption_font": new_caption_font,
        }
    )
    return Timeline.model_validate(updated.model_dump(mode="json"))


def render_branded_job(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    timeline: Timeline,
    job_dir: Path,
    kit_id: uuid.UUID | str | None = None,
    output_path: Path | None = None,
    timeout_s: int = 300,
) -> BrandedJobRenderResult:
    """Apply a tenant's BrandKit to `timeline`, render via canonical renderer, and verify MP4 output."""
    branded_tl = apply_brand_kit_to_timeline(
        storage_root,
        tenant_id=tenant_id,
        timeline=timeline,
        job_dir=job_dir,
        kit_id=kit_id,
    )

    timeline_path = job_dir / "timeline.json"
    timeline_path.write_text(json.dumps(branded_tl.model_dump(mode="json"), indent=2) + "\n")
    os.chmod(timeline_path, 0o644)

    resolved_out = output_path if output_path is not None else (job_dir / "output.mp4")
    render(
        branded_tl,
        asset_root=job_dir,
        work_dir=job_dir / "_work",
        out_path=resolved_out,
        timeout_s=timeout_s,
        effects_root=job_dir if branded_tl.effects is not None else None,
    )
    os.chmod(resolved_out, 0o644)
    summary = verify_output(resolved_out, branded_tl, tolerance_ms=150)

    verify_path = job_dir / "verify.json"
    verify_path.write_text(json.dumps(summary, indent=2) + "\n")
    os.chmod(verify_path, 0o644)

    return BrandedJobRenderResult(
        output_path=resolved_out,
        timeline_path=timeline_path,
        verify_path=verify_path,
        timeline=branded_tl,
        verify_summary=summary,
    )


class BrandKitStore:
    """Object-oriented facade for tenant-isolated BrandKit CRUD and timeline rendering."""

    def __init__(self, storage_root: Path) -> None:
        self.storage_root = Path(storage_root)

    def upsert(
        self,
        *,
        tenant_id: uuid.UUID | str,
        name: str = "Default Brand Kit",
        slug: str | None = None,
        kit_id: uuid.UUID | str | None = None,
        is_default: bool = False,
        unset_default: bool = False,
        logo: LogoWatermarkInput | None = None,
        watermark: LogoWatermarkInput | None = None,
        lower_third: LowerThirdStyleSpec | None = None,
        colors: BrandColorsSpec | None = None,
        font: BrandFontInput | None = None,
        intro_clip: BrandClipInput | None = None,
        outro_clip: BrandClipInput | None = None,
        clear_logo: bool = False,
        clear_watermark: bool = False,
        clear_lower_third: bool = False,
        clear_font: bool = False,
        clear_intro: bool = False,
        clear_outro: bool = False,
        logo_position: WatermarkPosition | None = None,
        logo_opacity: float | None = None,
        logo_scale_width_ratio: float | None = None,
        logo_margin_px: int | None = None,
        watermark_position: WatermarkPosition | None = None,
        watermark_opacity: float | None = None,
        watermark_scale_width_ratio: float | None = None,
        watermark_margin_px: int | None = None,
        now: datetime | None = None,
    ) -> BrandKit:
        return upsert_brand_kit(
            self.storage_root,
            tenant_id=tenant_id,
            name=name,
            slug=slug,
            kit_id=kit_id,
            is_default=is_default,
            unset_default=unset_default,
            logo=logo,
            watermark=watermark,
            lower_third=lower_third,
            colors=colors,
            font=font,
            intro_clip=intro_clip,
            outro_clip=outro_clip,
            clear_logo=clear_logo,
            clear_watermark=clear_watermark,
            clear_lower_third=clear_lower_third,
            clear_font=clear_font,
            clear_intro=clear_intro,
            clear_outro=clear_outro,
            logo_position=logo_position,
            logo_opacity=logo_opacity,
            logo_scale_width_ratio=logo_scale_width_ratio,
            logo_margin_px=logo_margin_px,
            watermark_position=watermark_position,
            watermark_opacity=watermark_opacity,
            watermark_scale_width_ratio=watermark_scale_width_ratio,
            watermark_margin_px=watermark_margin_px,
            now=now,
        )

    def get(self, tenant_id: uuid.UUID | str, kit_id: uuid.UUID | str) -> BrandKit:
        return get_brand_kit(self.storage_root, tenant_id, kit_id)

    def get_default(self, tenant_id: uuid.UUID | str) -> BrandKit:
        return get_default_brand_kit(self.storage_root, tenant_id)

    def list(self, tenant_id: uuid.UUID | str) -> list[BrandKit]:
        return list_brand_kits(self.storage_root, tenant_id)

    def delete(self, tenant_id: uuid.UUID | str, kit_id: uuid.UUID | str) -> None:
        delete_brand_kit(self.storage_root, tenant_id, kit_id)

    def apply_to_timeline(
        self,
        *,
        tenant_id: uuid.UUID | str,
        timeline: Timeline,
        job_dir: Path,
        kit_id: uuid.UUID | str | None = None,
    ) -> Timeline:
        return apply_brand_kit_to_timeline(
            self.storage_root,
            tenant_id=tenant_id,
            timeline=timeline,
            job_dir=job_dir,
            kit_id=kit_id,
        )

    def render_job(
        self,
        *,
        tenant_id: uuid.UUID | str,
        timeline: Timeline,
        job_dir: Path,
        kit_id: uuid.UUID | str | None = None,
        output_path: Path | None = None,
        timeout_s: int = 300,
    ) -> BrandedJobRenderResult:
        return render_branded_job(
            self.storage_root,
            tenant_id=tenant_id,
            timeline=timeline,
            job_dir=job_dir,
            kit_id=kit_id,
            output_path=output_path,
            timeout_s=timeout_s,
        )
