"""YouTube Shorts & Longform upload packager, cover composer, and Pacific quota scheduler.

Provides:
1. YouTube Data API v3 metadata validation & sanitization (``validate_youtube_metadata``)
   with Shorts (``9:16``, ``#Shorts``, ``<= 60s`` default) and Longform chapter rules.
2. Pure-``PIL`` keyframe sharpness/contrast/exposure picker (``select_best_cover_frame``)
   and WCAG-checked ``<= 2 MiB`` JPEG cover composer (``compose_youtube_thumbnail``).
3. Daily ``10,000``-unit YouTube Data API v3 quota ledger & ``America/Los_Angeles``
   midnight scheduler (``YouTubeQuotaScheduler``, ``plan_upload_schedule``).
4. Deterministic idempotency keys, HMAC-SHA256 signed ``UploadPackManifest``, and
   tenant-isolated SQLite WAL persistence (``YouTubeUploadPackStore``).
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat
from pydantic import BaseModel, ConfigDict, Field, ValidationError

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

YOUTUBE_MAX_TITLE_CHARS = 100
YOUTUBE_MAX_DESCRIPTION_BYTES = 5000
YOUTUBE_MAX_TAGS_CHARS = 500
YOUTUBE_MAX_THUMBNAIL_BYTES = 2_097_152
DEFAULT_DAILY_QUOTA_UNITS = 10_000
DEFAULT_QUOTA_RESERVE_UNITS = 400

YOUTUBE_API_COSTS: dict[str, int] = {
    "videos.insert": 1600,
    "thumbnails.set": 50,
    "captions.insert": 400,
    "playlistItems.insert": 50,
    "channels.list": 1,
}

_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_CHANNEL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,128}$")
_PACK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CATEGORY_ID_RE = re.compile(r"^\d{1,3}$")
_PACIFIC_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHORTS_HASHTAG_RE = re.compile(r"(?<!\w)#shorts\b", re.IGNORECASE)
_CHAPTER_TS_RE = re.compile(r"^(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)$")


class YouTubeUploadPackError(Exception):
    """Base error for YouTube upload packager failures."""

    status_code: int = 500

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class YouTubeUploadPackValidationError(YouTubeUploadPackError, ValueError):
    """Raised when metadata, image/path safety, quota, or HMAC checks fail (HTTP 422)."""

    status_code: int = 422


class YouTubeUploadPackNotFoundError(YouTubeUploadPackError, LookupError):
    """Raised when a pack is missing or outside caller tenant scope (HTTP 404)."""

    status_code: int = 404


YouTubeFormatKind = Literal["short", "longform"]
YouTubePrivacyStatus = Literal["private", "unlisted", "public"]


class YouTubeChapter(BaseModel):
    """Input chapter timestamp (``MM:SS``, ``HH:MM:SS``, or seconds) and label."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_s: float | int | str
    title: str


class YouTubeChapterSpec(BaseModel):
    """Normalized validated chapter timestamp and title."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start_s: int = Field(ge=0)
    formatted_timestamp: str
    title: str


class YouTubeMetadataInput(BaseModel):
    """Raw candidate metadata for a YouTube Short or Longform upload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format_kind: YouTubeFormatKind
    title: str
    description: str = ""
    tags: tuple[str, ...] = ()
    category_id: str = "27"
    privacy_status: YouTubePrivacyStatus = "private"
    self_declared_made_for_kids: bool = False
    contains_synthetic_media: bool = True
    duration_s: float
    width: int
    height: int
    chapters: tuple[YouTubeChapter, ...] = ()
    max_short_duration_s: float = 60.0


class ValidatedYouTubeMetadata(BaseModel):
    """Sanitized YouTube Data API v3 compliant metadata payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format_kind: YouTubeFormatKind
    title: str
    description: str
    tags: tuple[str, ...]
    serialized_tags_len: int = Field(ge=0, le=YOUTUBE_MAX_TAGS_CHARS)
    category_id: str
    privacy_status: YouTubePrivacyStatus
    self_declared_made_for_kids: bool
    contains_synthetic_media: bool
    duration_s: float = Field(gt=0.0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    chapters: tuple[YouTubeChapterSpec, ...] = ()


class CoverFrameSelection(BaseModel):
    """Deterministic pure-``PIL`` sharpness/contrast/exposure frame selection result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selected_index: int = Field(ge=0)
    best_score: float = Field(ge=0.0)
    mean_luminance: float = Field(ge=0.0, le=255.0)
    contrast_std: float = Field(ge=0.0)
    gradient_energy: float = Field(ge=0.0)
    frame_scores: tuple[float, ...]


class ComposedThumbnailResult(BaseModel):
    """Metadata and verification metrics for a composed YouTube JPEG thumbnail."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_path: str
    width: int
    height: int
    byte_size: int = Field(gt=0, le=YOUTUBE_MAX_THUMBNAIL_BYTES)
    jpeg_quality: int = Field(ge=1, le=100)
    wcag_contrast_ratio: float = Field(ge=4.5)
    sha256: str
    safe_zone_box: tuple[int, int, int, int]


class QueuedUploadJob(BaseModel):
    """Queued YouTube upload item awaiting daily API quota scheduling."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    format_kind: YouTubeFormatKind = "short"
    include_thumbnail: bool = True
    caption_tracks: int = Field(default=0, ge=0, le=10)
    playlist_count: int = Field(default=0, ge=0, le=20)
    verify_channel: bool = False
    desired_publish_at: datetime | None = None


class ScheduledUploadSlot(BaseModel):
    """Assigned Pacific-day execution slot and API unit cost for one upload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    quota_units: int = Field(gt=0)
    pacific_day: str
    scheduled_at_utc: datetime
    deferred: bool
    day_cumulative_units: int = Field(gt=0)


class UploadSchedulePlan(BaseModel):
    """Multi-upload schedule respecting daily YouTube Data API v3 unit budgets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    daily_quota_units: int = Field(gt=0)
    safety_reserve_units: int = Field(ge=0)
    usable_daily_units: int = Field(gt=0)
    scheduled_today_count: int = Field(ge=0)
    deferred_count: int = Field(ge=0)
    next_pacific_reset_utc: datetime
    slots: tuple[ScheduledUploadSlot, ...]


class UploadPackManifest(BaseModel):
    """HMAC-SHA256 signed idempotent YouTube upload pack manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pack_id: str
    tenant_id: str
    channel_id: str
    idempotency_key: str
    video_sha256: str
    thumbnail_sha256: str
    format_kind: YouTubeFormatKind
    metadata: ValidatedYouTubeMetadata
    quota_units: int = Field(gt=0)
    pacific_day: str
    scheduled_at_utc: str
    created_at: str
    manifest_hmac: str


def _has_forbidden_control_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        code = ord(ch)
        if code == 127:
            return True
        if code < 32:
            if allow_newlines and ch in {"\n", "\r", "\t"}:
                continue
            return True
    return False


def _parse_chapter_seconds(raw_ts: float | int | str) -> int:
    if isinstance(raw_ts, bool):
        raise YouTubeUploadPackValidationError("Chapter timestamp cannot be boolean")
    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(float(raw_ts)) or float(raw_ts) < 0.0:
            raise YouTubeUploadPackValidationError("Chapter timestamp must be non-negative")
        return int(round(float(raw_ts)))
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        match = _CHAPTER_TS_RE.fullmatch(cleaned)
        if match is None:
            raise YouTubeUploadPackValidationError(f"Invalid chapter timestamp '{raw_ts}'; expected MM:SS or HH:MM:SS")
        hours = int(match.group(1) or "0")
        minutes = int(match.group(2))
        seconds = int(match.group(3))
        return hours * 3600 + minutes * 60 + seconds
    raise YouTubeUploadPackValidationError("Unsupported chapter timestamp type")


def _format_chapter_timestamp(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def validate_youtube_metadata(meta: YouTubeMetadataInput) -> ValidatedYouTubeMetadata:
    """Validate and sanitize YouTube Data API v3 Shorts & Longform metadata."""
    if not isinstance(meta, YouTubeMetadataInput):
        raise YouTubeUploadPackValidationError("meta must be a YouTubeMetadataInput")

    title = meta.title.strip()
    if not title:
        raise YouTubeUploadPackValidationError("YouTube title must not be empty")
    if len(title) > YOUTUBE_MAX_TITLE_CHARS:
        raise YouTubeUploadPackValidationError(
            f"YouTube title exceeds {YOUTUBE_MAX_TITLE_CHARS} characters ({len(title)})"
        )
    if "<" in title or ">" in title:
        raise YouTubeUploadPackValidationError("YouTube title cannot contain '<' or '>' characters (invalidTitle)")
    if _has_forbidden_control_chars(title, allow_newlines=False):
        raise YouTubeUploadPackValidationError("YouTube title contains control characters")

    description = meta.description.replace("\r\n", "\n").strip()
    if "<" in description or ">" in description:
        raise YouTubeUploadPackValidationError("YouTube description cannot contain '<' or '>' characters")
    if _has_forbidden_control_chars(description, allow_newlines=True):
        raise YouTubeUploadPackValidationError("YouTube description contains control characters")
    desc_bytes = len(description.encode("utf-8"))
    if desc_bytes > YOUTUBE_MAX_DESCRIPTION_BYTES:
        raise YouTubeUploadPackValidationError(
            f"YouTube description exceeds {YOUTUBE_MAX_DESCRIPTION_BYTES} UTF-8 bytes ({desc_bytes})"
        )

    cleaned_tags: list[str] = []
    seen_lower: set[str] = set()
    for raw_tag in meta.tags:
        tag = raw_tag.strip()
        if not tag:
            raise YouTubeUploadPackValidationError("YouTube tags cannot contain empty strings")
        if "<" in tag or ">" in tag or _has_forbidden_control_chars(tag, allow_newlines=False):
            raise YouTubeUploadPackValidationError(f"Invalid characters in YouTube tag '{tag}'")
        low = tag.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            cleaned_tags.append(tag)

    serialized_tags_len = len(",".join(cleaned_tags))
    if serialized_tags_len > YOUTUBE_MAX_TAGS_CHARS:
        raise YouTubeUploadPackValidationError(
            f"Serialized YouTube tags exceed {YOUTUBE_MAX_TAGS_CHARS} chars ({serialized_tags_len})"
        )

    cat_id = meta.category_id.strip()
    if not _CATEGORY_ID_RE.fullmatch(cat_id) or int(cat_id) == 0:
        raise YouTubeUploadPackValidationError(f"Invalid YouTube category_id '{meta.category_id}'")

    if not math.isfinite(meta.duration_s) or meta.duration_s <= 0.0:
        raise YouTubeUploadPackValidationError("duration_s must be positive")
    if meta.width <= 0 or meta.height <= 0:
        raise YouTubeUploadPackValidationError("width and height must be positive integers")

    normalized_chapters: list[YouTubeChapterSpec] = []

    if meta.format_kind == "short":
        if not math.isfinite(meta.max_short_duration_s) or not (0.0 < meta.max_short_duration_s <= 180.0):
            raise YouTubeUploadPackValidationError("max_short_duration_s must be in (0.0, 180.0]")
        if meta.duration_s > meta.max_short_duration_s:
            raise YouTubeUploadPackValidationError(
                f"Short duration {meta.duration_s:.2f}s exceeds limit {meta.max_short_duration_s:.2f}s"
            )
        aspect = meta.width / meta.height
        if meta.width >= meta.height or abs(aspect - (9.0 / 16.0)) > 0.05:
            raise YouTubeUploadPackValidationError(
                f"Short requires 9:16 vertical aspect ratio; got {meta.width}x{meta.height}"
            )
        combined_text = f"{title}\n{description}"
        if _SHORTS_HASHTAG_RE.search(combined_text) is None:
            raise YouTubeUploadPackValidationError("YouTube Short requires #Shorts hashtag in title or description")
    else:
        if meta.chapters:
            if len(meta.chapters) < 3:
                raise YouTubeUploadPackValidationError("YouTube Longform chapters require at least 3 entries")
            prev_s: int | None = None
            for idx, ch in enumerate(meta.chapters):
                start_s = _parse_chapter_seconds(ch.timestamp_s)
                ch_title = ch.title.strip()
                if (
                    not ch_title
                    or "<" in ch_title
                    or ">" in ch_title
                    or _has_forbidden_control_chars(ch_title, allow_newlines=False)
                ):
                    raise YouTubeUploadPackValidationError(f"Invalid chapter title at index {idx}")
                if idx == 0 and start_s != 0:
                    raise YouTubeUploadPackValidationError("First chapter must start at 00:00")
                if start_s >= meta.duration_s:
                    raise YouTubeUploadPackValidationError(
                        f"Chapter '{ch_title}' at {start_s}s exceeds video duration {meta.duration_s}s"
                    )
                if prev_s is not None and (start_s - prev_s) < 10:
                    raise YouTubeUploadPackValidationError(
                        "YouTube chapters must be strictly ascending and at least 10s apart"
                    )
                prev_s = start_s
                normalized_chapters.append(
                    YouTubeChapterSpec(
                        start_s=start_s,
                        formatted_timestamp=_format_chapter_timestamp(start_s),
                        title=ch_title,
                    )
                )

    return ValidatedYouTubeMetadata(
        format_kind=meta.format_kind,
        title=title,
        description=description,
        tags=tuple(cleaned_tags),
        serialized_tags_len=serialized_tags_len,
        category_id=cat_id,
        privacy_status=meta.privacy_status,
        self_declared_made_for_kids=meta.self_declared_made_for_kids,
        contains_synthetic_media=meta.contains_synthetic_media,
        duration_s=round(meta.duration_s, 3),
        width=meta.width,
        height=meta.height,
        chapters=tuple(normalized_chapters),
    )


def _read_bytes_nofollow(path: Path) -> bytes:
    if path.is_symlink() or path.parent.is_symlink():
        raise YouTubeUploadPackValidationError(f"Symlink path rejected: {path}")
    if not path.exists() or not path.is_file():
        raise YouTubeUploadPackValidationError(f"File path does not exist: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise YouTubeUploadPackValidationError(f"O_NOFOLLOW open failed for '{path}'") from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _write_bytes_nofollow(path: Path, data: bytes) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise YouTubeUploadPackValidationError(f"Symlink output path rejected: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise YouTubeUploadPackValidationError(f"Symlink output path rejected: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except OSError as exc:
        raise YouTubeUploadPackValidationError(f"O_NOFOLLOW write failed for '{path}': {exc}") from exc
    try:
        view = memoryview(data)
        written = 0
        while written < len(data):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def _coerce_pil_image(source: Image.Image | Path | str) -> Image.Image:
    if isinstance(source, Image.Image):
        return source.convert("RGB")
    if isinstance(source, (Path, str)):
        raw_bytes = _read_bytes_nofollow(Path(source))
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                return img.convert("RGB")
        except Exception as exc:
            raise YouTubeUploadPackValidationError(f"Invalid image file '{source}': {exc}") from exc
    raise YouTubeUploadPackValidationError("Unsupported frame source type")


def _score_single_frame(img: Image.Image) -> tuple[float, float, float, float]:
    """Return ``(score, mean_luma, std_luma, gradient_energy)`` using pure ``PIL``."""
    gray = img.convert("L").resize((320, 180), Image.Resampling.BILINEAR)
    w, h = gray.size
    stat = ImageStat.Stat(gray)
    mean_luma = float(stat.mean[0])
    std_luma = float(stat.stddev[0])

    dx = ImageChops.difference(gray.crop((1, 0, w, h)), gray.crop((0, 0, w - 1, h)))
    dy = ImageChops.difference(gray.crop((0, 1, w, h)), gray.crop((0, 0, w, h - 1)))
    grad_energy = (float(ImageStat.Stat(dx).mean[0]) + float(ImageStat.Stat(dy).mean[0])) / 2.0

    hist = gray.histogram()
    total_px = float(w * h)
    dark_ratio = sum(hist[:16]) / total_px
    clipped_ratio = sum(hist[245:]) / total_px

    if mean_luma < 16.0 or dark_ratio > 0.85 or mean_luma > 244.0 or clipped_ratio > 0.85:
        exposure_weight = 0.04
    else:
        extreme_penalty = 0.80 * max(dark_ratio, clipped_ratio)
        midtone_penalty = (abs(mean_luma - 124.0) / 255.0) * 0.30
        exposure_weight = max(0.08, 1.0 - extreme_penalty - midtone_penalty)

    composite = round((grad_energy * 2.2 + std_luma * 1.15) * exposure_weight, 4)
    return composite, round(mean_luma, 3), round(std_luma, 3), round(grad_energy, 3)


def select_best_cover_frame(
    candidates: Sequence[Image.Image | Path | str],
) -> CoverFrameSelection:
    """Select the sharpest, best-exposed cover frame using pure ``PIL`` metrics."""
    if isinstance(candidates, (str, bytes)) or not candidates:
        raise YouTubeUploadPackValidationError("candidates must be a non-empty sequence of frames")

    scores: list[float] = []
    metrics: list[tuple[float, float, float]] = []
    for item in candidates:
        pil_img = _coerce_pil_image(item)
        sc, mean_l, std_l, grad_e = _score_single_frame(pil_img)
        scores.append(sc)
        metrics.append((mean_l, std_l, grad_e))

    best_idx = max(range(len(scores)), key=lambda i: scores[i])
    best_mean, best_std, best_grad = metrics[best_idx]

    return CoverFrameSelection(
        selected_index=best_idx,
        best_score=scores[best_idx],
        mean_luminance=best_mean,
        contrast_std=best_std,
        gradient_energy=best_grad,
        frame_scores=tuple(scores),
    )


def _srgb_channel_luminance(channel_8bit: int) -> float:
    if not (0 <= channel_8bit <= 255):
        raise YouTubeUploadPackValidationError("RGB channel must be in 0..255")
    norm = channel_8bit / 255.0
    return norm / 12.92 if norm <= 0.04045 else ((norm + 0.055) / 1.055) ** 2.4


def compute_wcag_contrast_ratio(
    fg_rgb: tuple[int, int, int],
    bg_rgb: tuple[int, int, int],
) -> float:
    """Compute WCAG 2.1 contrast ratio between two sRGB triples."""
    l_fg = (
        0.2126 * _srgb_channel_luminance(fg_rgb[0])
        + 0.7152 * _srgb_channel_luminance(fg_rgb[1])
        + 0.0722 * _srgb_channel_luminance(fg_rgb[2])
    )
    l_bg = (
        0.2126 * _srgb_channel_luminance(bg_rgb[0])
        + 0.7152 * _srgb_channel_luminance(bg_rgb[1])
        + 0.0722 * _srgb_channel_luminance(bg_rgb[2])
    )
    lighter, darker = (l_fg, l_bg) if l_fg >= l_bg else (l_bg, l_fg)
    return round((lighter + 0.05) / (darker + 0.05), 3)


def _cover_crop_resize(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        raise YouTubeUploadPackValidationError("Invalid source image dimensions")
    scale = max(target_w / src_w, target_h / src_h)
    scaled_w = max(target_w, int(round(src_w * scale)))
    scaled_h = max(target_h, int(round(src_h * scale)))
    resized = img.resize((scaled_w, scaled_h), Image.Resampling.LANCZOS)
    left = (scaled_w - target_w) // 2
    top = (scaled_h - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def _load_font(px_size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=px_size)
    except TypeError:
        return ImageFont.load_default()


def compose_youtube_thumbnail(
    source_frame: Image.Image | Path | str,
    headline: str,
    output_path: Path | str,
    *,
    format_kind: YouTubeFormatKind = "longform",
    hook_badge: str = "",
    text_rgb: tuple[int, int, int] = (255, 255, 255),
    scrim_rgb: tuple[int, int, int] = (10, 14, 24),
    badge_bg_rgb: tuple[int, int, int] = (176, 18, 34),
    max_bytes: int = YOUTUBE_MAX_THUMBNAIL_BYTES,
) -> ComposedThumbnailResult:
    """Compose a high-contrast ``1280x720`` or ``1080x1920`` JPEG thumbnail ``<= 2 MiB``."""
    clean_headline = headline.strip()
    if not clean_headline or len(clean_headline) > 80:
        raise YouTubeUploadPackValidationError("Thumbnail headline must be 1..80 non-empty chars")
    if _has_forbidden_control_chars(clean_headline, allow_newlines=False):
        raise YouTubeUploadPackValidationError("Thumbnail headline contains control characters")

    clean_badge = hook_badge.strip()
    if len(clean_badge) > 32 or _has_forbidden_control_chars(clean_badge, allow_newlines=False):
        raise YouTubeUploadPackValidationError("Invalid hook_badge text")

    if max_bytes <= 0 or max_bytes > YOUTUBE_MAX_THUMBNAIL_BYTES:
        raise YouTubeUploadPackValidationError(f"max_bytes must be between 1 and {YOUTUBE_MAX_THUMBNAIL_BYTES}")

    contrast_ratio = compute_wcag_contrast_ratio(text_rgb, scrim_rgb)
    if contrast_ratio < 4.5:
        raise YouTubeUploadPackValidationError(f"WCAG contrast ratio {contrast_ratio:.2f}:1 is below 4.5:1 minimum")
    if clean_badge and compute_wcag_contrast_ratio((255, 255, 255), badge_bg_rgb) < 4.5:
        raise YouTubeUploadPackValidationError("Badge contrast ratio is below 4.5:1 minimum")

    target_w, target_h = (1280, 720) if format_kind == "longform" else (1080, 1920)
    base_rgb = _cover_crop_resize(_coerce_pil_image(source_frame), target_w, target_h)
    canvas = base_rgb.convert("RGBA")

    # Apply smooth bottom gradient scrim + safe-zone backing card:
    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)
    grad_start_y = int(target_h * 0.42)
    for y in range(grad_start_y, target_h):
        frac = (y - grad_start_y) / max(1, target_h - 1 - grad_start_y)
        alpha = int(round(225 * (frac**1.3)))
        ov_draw.line([(0, y), (target_w, y)], fill=(scrim_rgb[0], scrim_rgb[1], scrim_rgb[2], alpha))

    if format_kind == "longform":
        # Avoid bottom-right YouTube duration badge (1060..1260, 620..700)
        safe_box = (80, 430, 1040, 650)
        headline_font = _load_font(56)
        badge_font = _load_font(28)
    else:
        # Avoid Shorts top bar, right rail buttons, and bottom caption overlay
        safe_box = (84, 1080, 940, 1420)
        headline_font = _load_font(60)
        badge_font = _load_font(32)

    ov_draw.rounded_rectangle(
        safe_box,
        radius=20,
        fill=(scrim_rgb[0], scrim_rgb[1], scrim_rgb[2], 232),
    )

    text_x = safe_box[0] + 28
    cursor_y = safe_box[1] + 24
    if clean_badge:
        badge_bbox = ov_draw.textbbox((0, 0), clean_badge, font=badge_font)
        bw = (badge_bbox[2] - badge_bbox[0]) + 32
        bh = (badge_bbox[3] - badge_bbox[1]) + 18
        ov_draw.rounded_rectangle(
            (text_x, cursor_y, text_x + bw, cursor_y + bh),
            radius=10,
            fill=(badge_bg_rgb[0], badge_bg_rgb[1], badge_bg_rgb[2], 255),
        )
        ov_draw.text(
            (text_x + 16, cursor_y + 7),
            clean_badge,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )
        cursor_y += bh + 18

    # Word-wrap headline cleanly inside safe_box width:
    max_text_w = (safe_box[2] - safe_box[0]) - 56
    words = clean_headline.split()
    lines: list[str] = []
    current_line = ""
    for word in words:
        candidate = f"{current_line} {word}".strip()
        bbox = ov_draw.textbbox((0, 0), candidate, font=headline_font)
        if (bbox[2] - bbox[0]) <= max_text_w or not current_line:
            current_line = candidate
        else:
            lines.append(current_line)
            current_line = word
    if current_line:
        lines.append(current_line)

    for line in lines[:3]:
        ov_draw.text(
            (text_x, cursor_y),
            line,
            font=headline_font,
            fill=(text_rgb[0], text_rgb[1], text_rgb[2], 255),
        )
        lb = ov_draw.textbbox((0, 0), line, font=headline_font)
        cursor_y += (lb[3] - lb[1]) + 12

    composited_rgb = Image.alpha_composite(canvas, overlay).convert("RGB")

    chosen_bytes: bytes | None = None
    chosen_quality = 92
    for quality in (92, 86, 80, 74, 68, 60, 52, 44, 36, 28, 20):
        buf = io.BytesIO()
        subsampling = 0 if quality >= 80 else 2
        composited_rgb.save(
            buf,
            format="JPEG",
            quality=quality,
            optimize=True,
            progressive=True,
            subsampling=subsampling,
        )
        candidate_bytes = buf.getvalue()
        if len(candidate_bytes) <= max_bytes:
            chosen_bytes = candidate_bytes
            chosen_quality = quality
            break

    if chosen_bytes is None:
        raise YouTubeUploadPackValidationError(f"Unable to compress thumbnail within {max_bytes} bytes")

    out_path = Path(output_path)
    _write_bytes_nofollow(out_path, chosen_bytes)
    digest = hashlib.sha256(chosen_bytes).hexdigest()

    return ComposedThumbnailResult(
        output_path=str(out_path),
        width=target_w,
        height=target_h,
        byte_size=len(chosen_bytes),
        jpeg_quality=chosen_quality,
        wcag_contrast_ratio=contrast_ratio,
        sha256=digest,
        safe_zone_box=safe_box,
    )


def estimate_upload_quota_units(
    *,
    include_thumbnail: bool = True,
    caption_tracks: int = 0,
    playlist_count: int = 0,
    verify_channel: bool = False,
) -> int:
    """Compute exact YouTube Data API v3 unit cost for one upload workflow."""
    if caption_tracks < 0 or playlist_count < 0:
        raise YouTubeUploadPackValidationError("caption_tracks and playlist_count must be >= 0")
    units = YOUTUBE_API_COSTS["videos.insert"]
    if include_thumbnail:
        units += YOUTUBE_API_COSTS["thumbnails.set"]
    units += caption_tracks * YOUTUBE_API_COSTS["captions.insert"]
    units += playlist_count * YOUTUBE_API_COSTS["playlistItems.insert"]
    if verify_channel:
        units += YOUTUBE_API_COSTS["channels.list"]
    return units


def pacific_quota_day(dt_utc: datetime) -> str:
    """Return ``YYYY-MM-DD`` calendar date in ``America/Los_Angeles``."""
    if dt_utc.tzinfo is None:
        raise YouTubeUploadPackValidationError("Datetime must be timezone-aware")
    return dt_utc.astimezone(PACIFIC_TZ).strftime("%Y-%m-%d")


def _pacific_midnight_utc_for_date(target_date: date) -> datetime:
    local_midnight = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        0,
        0,
        0,
        tzinfo=PACIFIC_TZ,
    )
    return local_midnight.astimezone(UTC)


def next_pacific_midnight_utc(now_utc: datetime) -> datetime:
    """Compute the next ``00:00:00 America/Los_Angeles`` quota reset instant in UTC."""
    if now_utc.tzinfo is None:
        raise YouTubeUploadPackValidationError("now_utc must be timezone-aware")
    local_now = now_utc.astimezone(PACIFIC_TZ)
    tomorrow = local_now.date() + timedelta(days=1)
    return _pacific_midnight_utc_for_date(tomorrow)


def plan_upload_schedule(
    jobs: Sequence[QueuedUploadJob],
    *,
    now_utc: datetime,
    consumed_units_today: int = 0,
    daily_quota_units: int = DEFAULT_DAILY_QUOTA_UNITS,
    safety_reserve_units: int = DEFAULT_QUOTA_RESERVE_UNITS,
) -> UploadSchedulePlan:
    """Schedule queued uploads within daily ``America/Los_Angeles`` API unit budgets."""
    if now_utc.tzinfo is None:
        raise YouTubeUploadPackValidationError("now_utc must be timezone-aware")
    if daily_quota_units <= 0 or safety_reserve_units < 0:
        raise YouTubeUploadPackValidationError("Invalid daily quota or safety reserve")
    usable_daily = daily_quota_units - safety_reserve_units
    if usable_daily <= 0:
        raise YouTubeUploadPackValidationError("safety_reserve_units must be strictly less than daily_quota_units")
    if consumed_units_today < 0:
        raise YouTubeUploadPackValidationError("consumed_units_today must be >= 0")

    norm_now = now_utc.astimezone(UTC)
    today_pac_date = norm_now.astimezone(PACIFIC_TZ).date()
    today_pac_str = today_pac_date.isoformat()
    next_reset = _pacific_midnight_utc_for_date(today_pac_date + timedelta(days=1))

    day_usage: dict[date, int] = {today_pac_date: consumed_units_today}
    slots: list[ScheduledUploadSlot] = []
    scheduled_today_count = 0
    deferred_count = 0

    for job in jobs:
        if not isinstance(job, QueuedUploadJob) or not job.job_id.strip():
            raise YouTubeUploadPackValidationError("Invalid QueuedUploadJob entry")
        req_units = estimate_upload_quota_units(
            include_thumbnail=job.include_thumbnail,
            caption_tracks=job.caption_tracks,
            playlist_count=job.playlist_count,
            verify_channel=job.verify_channel,
        )
        if req_units > usable_daily:
            raise YouTubeUploadPackValidationError(
                f"Job '{job.job_id}' requires {req_units} units, exceeding usable daily budget {usable_daily}"
            )

        candidate_time = norm_now
        if job.desired_publish_at is not None:
            if job.desired_publish_at.tzinfo is None:
                raise YouTubeUploadPackValidationError("desired_publish_at must be timezone-aware")
            desired_utc = job.desired_publish_at.astimezone(UTC)
            if desired_utc > candidate_time:
                candidate_time = desired_utc

        cand_date = candidate_time.astimezone(PACIFIC_TZ).date()
        day_offset = 0
        while True:
            target_date = cand_date + timedelta(days=day_offset)
            used = day_usage.get(target_date, 0)
            if used + req_units <= usable_daily:
                new_used = used + req_units
                day_usage[target_date] = new_used
                if day_offset == 0:
                    sched_utc = candidate_time
                else:
                    sched_utc = _pacific_midnight_utc_for_date(target_date)
                pac_str = target_date.isoformat()
                is_deferred = pac_str != today_pac_str
                if is_deferred:
                    deferred_count += 1
                else:
                    scheduled_today_count += 1
                slots.append(
                    ScheduledUploadSlot(
                        job_id=job.job_id.strip(),
                        quota_units=req_units,
                        pacific_day=pac_str,
                        scheduled_at_utc=sched_utc,
                        deferred=is_deferred,
                        day_cumulative_units=new_used,
                    )
                )
                break
            day_offset += 1

    return UploadSchedulePlan(
        daily_quota_units=daily_quota_units,
        safety_reserve_units=safety_reserve_units,
        usable_daily_units=usable_daily,
        scheduled_today_count=scheduled_today_count,
        deferred_count=deferred_count,
        next_pacific_reset_utc=next_reset,
        slots=tuple(slots),
    )


class YouTubeQuotaScheduler:
    """Stateful-config wrapper for YouTube Data API v3 Pacific-midnight scheduling."""

    def __init__(
        self,
        *,
        daily_quota_units: int = DEFAULT_DAILY_QUOTA_UNITS,
        safety_reserve_units: int = DEFAULT_QUOTA_RESERVE_UNITS,
    ) -> None:
        if daily_quota_units <= 0 or safety_reserve_units < 0:
            raise YouTubeUploadPackValidationError("Invalid quota configuration")
        if safety_reserve_units >= daily_quota_units:
            raise YouTubeUploadPackValidationError("safety_reserve_units must be less than daily_quota_units")
        self.daily_quota_units = daily_quota_units
        self.safety_reserve_units = safety_reserve_units

    def plan_schedule(
        self,
        jobs: Sequence[QueuedUploadJob],
        *,
        now_utc: datetime,
        consumed_units_today: int = 0,
    ) -> UploadSchedulePlan:
        """Plan execution timestamps and Pacific-midnight deferrals for ``jobs``."""
        return plan_upload_schedule(
            jobs,
            now_utc=now_utc,
            consumed_units_today=consumed_units_today,
            daily_quota_units=self.daily_quota_units,
            safety_reserve_units=self.safety_reserve_units,
        )


def _validate_tenant_id(tenant_id: str) -> str:
    cleaned = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not _TENANT_ID_RE.fullmatch(cleaned):
        raise YouTubeUploadPackValidationError("Invalid tenant_id format")
    return cleaned


def _validate_channel_id(channel_id: str) -> str:
    cleaned = channel_id.strip() if isinstance(channel_id, str) else ""
    if not _CHANNEL_ID_RE.fullmatch(cleaned):
        raise YouTubeUploadPackValidationError("Invalid channel_id format")
    return cleaned


def _validate_sha256(digest: str, field_name: str) -> str:
    cleaned = digest.strip().lower() if isinstance(digest, str) else ""
    if not _SHA256_RE.fullmatch(cleaned):
        raise YouTubeUploadPackValidationError(f"{field_name} must be 64 hexadecimal chars")
    return cleaned


def _validate_signing_secret_bytes(signing_secret: str) -> bytes:
    if not isinstance(signing_secret, str) or len(signing_secret.strip()) < 16:
        raise YouTubeUploadPackValidationError("signing_secret must be at least 16 non-whitespace characters")
    return signing_secret.encode("utf-8")


def compute_upload_idempotency_key(
    *,
    tenant_id: str,
    channel_id: str,
    video_sha256: str,
    format_kind: YouTubeFormatKind,
) -> str:
    """Compute deterministic SHA-256 idempotency key for a rendered video upload."""
    norm_tenant = _validate_tenant_id(tenant_id)
    norm_channel = _validate_channel_id(channel_id)
    norm_vsha = _validate_sha256(video_sha256, "video_sha256")
    if format_kind not in {"short", "longform"}:
        raise YouTubeUploadPackValidationError(f"Unsupported format_kind '{format_kind}'")
    material = f"{norm_tenant}|{norm_channel}|{norm_vsha}|{format_kind}".encode()
    return hashlib.sha256(material).hexdigest()


def _compute_manifest_hmac(manifest_dict: dict[str, Any], secret_bytes: bytes) -> str:
    unsigned = {k: v for k, v in manifest_dict.items() if k != "manifest_hmac"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()


def build_signed_upload_pack_manifest(
    *,
    tenant_id: str,
    channel_id: str,
    video_sha256: str,
    thumbnail_sha256: str,
    metadata: ValidatedYouTubeMetadata,
    quota_units: int,
    pacific_day: str,
    scheduled_at_utc: datetime,
    signing_secret: str,
    pack_id: str | None = None,
) -> UploadPackManifest:
    """Construct and HMAC-SHA256 sign an idempotent ``UploadPackManifest``."""
    norm_tenant = _validate_tenant_id(tenant_id)
    norm_channel = _validate_channel_id(channel_id)
    norm_vsha = _validate_sha256(video_sha256, "video_sha256")
    norm_tsha = _validate_sha256(thumbnail_sha256, "thumbnail_sha256")
    secret_bytes = _validate_signing_secret_bytes(signing_secret)

    if not isinstance(metadata, ValidatedYouTubeMetadata):
        raise YouTubeUploadPackValidationError("metadata must be ValidatedYouTubeMetadata")
    if quota_units <= 0:
        raise YouTubeUploadPackValidationError("quota_units must be positive")
    if not _PACIFIC_DAY_RE.fullmatch(pacific_day.strip()):
        raise YouTubeUploadPackValidationError("pacific_day must match YYYY-MM-DD")
    if scheduled_at_utc.tzinfo is None:
        raise YouTubeUploadPackValidationError("scheduled_at_utc must be timezone-aware")

    resolved_pack_id = pack_id.strip() if pack_id else f"ytp-{uuid.uuid4().hex}"
    if not _PACK_ID_RE.fullmatch(resolved_pack_id):
        raise YouTubeUploadPackValidationError("Invalid pack_id format")

    idem_key = compute_upload_idempotency_key(
        tenant_id=norm_tenant,
        channel_id=norm_channel,
        video_sha256=norm_vsha,
        format_kind=metadata.format_kind,
    )

    provisional = UploadPackManifest(
        pack_id=resolved_pack_id,
        tenant_id=norm_tenant,
        channel_id=norm_channel,
        idempotency_key=idem_key,
        video_sha256=norm_vsha,
        thumbnail_sha256=norm_tsha,
        format_kind=metadata.format_kind,
        metadata=metadata,
        quota_units=quota_units,
        pacific_day=pacific_day.strip(),
        scheduled_at_utc=scheduled_at_utc.astimezone(UTC).isoformat(),
        created_at=datetime.now(UTC).isoformat(),
        manifest_hmac="0" * 64,
    )
    digest = _compute_manifest_hmac(provisional.model_dump(mode="json"), secret_bytes)
    return provisional.model_copy(update={"manifest_hmac": digest})


def verify_upload_pack_manifest(
    manifest: UploadPackManifest,
    *,
    signing_secret: str,
) -> bool:
    """Verify ``manifest`` HMAC-SHA256 & idempotency key; raise ``422`` on tamper."""
    if not isinstance(manifest, UploadPackManifest):
        raise YouTubeUploadPackValidationError("manifest must be an UploadPackManifest")
    secret_bytes = _validate_signing_secret_bytes(signing_secret)
    expected_idem = compute_upload_idempotency_key(
        tenant_id=manifest.tenant_id,
        channel_id=manifest.channel_id,
        video_sha256=manifest.video_sha256,
        format_kind=manifest.format_kind,
    )
    if not hmac.compare_digest(manifest.idempotency_key, expected_idem):
        raise YouTubeUploadPackValidationError("Manifest idempotency_key mismatch")
    expected_hmac = _compute_manifest_hmac(manifest.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(manifest.manifest_hmac, expected_hmac):
        raise YouTubeUploadPackValidationError(
            f"UploadPackManifest '{manifest.pack_id}' failed HMAC-SHA256 verification"
        )
    return True


class YouTubeUploadPackStore:
    """SQLite WAL store for idempotent upload packs and per-Pacific-day quota ledger."""

    def __init__(self, db_path: Path | str, *, signing_secret: str) -> None:
        self._signing_secret = signing_secret
        _validate_signing_secret_bytes(signing_secret)
        raw_path = Path(db_path)
        self._validate_db_path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        self._validate_db_path(raw_path)
        self._db_path = raw_path
        self._init_schema()

    @staticmethod
    def _validate_db_path(path: Path) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise YouTubeUploadPackValidationError(f"Symlink SQLite path rejected: {path}")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_symlink():
                raise YouTubeUploadPackValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")
        if path.exists():
            if not path.is_file():
                raise YouTubeUploadPackValidationError(f"SQLite path is not a regular file: {path}")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                raise YouTubeUploadPackValidationError(f"SQLite path failed O_NOFOLLOW check: {path}") from exc
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._validate_db_path(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS youtube_upload_packs (
                        pack_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        channel_id TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        format_kind TEXT NOT NULL,
                        pacific_day TEXT NOT NULL,
                        quota_units INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        manifest_hmac TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        UNIQUE(tenant_id, idempotency_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_yt_packs_tenant_created
                        ON youtube_upload_packs (tenant_id, created_at DESC)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS youtube_quota_ledger (
                        tenant_id TEXT NOT NULL,
                        pacific_day TEXT NOT NULL,
                        consumed_units INTEGER NOT NULL,
                        PRIMARY KEY (tenant_id, pacific_day)
                    )
                    """
                )
        finally:
            conn.close()

    def wal_mode(self) -> str:
        """Return active SQLite ``journal_mode`` (expected ``'wal'``)."""
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    def _deserialize_and_verify(
        self,
        *,
        payload_json: str,
        row_hmac: str,
        expected_tenant_id: str,
    ) -> UploadPackManifest:
        try:
            raw_obj = json.loads(payload_json)
            manifest = UploadPackManifest.model_validate(raw_obj)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise YouTubeUploadPackValidationError(f"Corrupted persisted UploadPackManifest JSON: {exc}") from exc

        if manifest.tenant_id != expected_tenant_id:
            raise YouTubeUploadPackValidationError("Persisted manifest tenant_id mismatch")
        if not hmac.compare_digest(manifest.manifest_hmac, row_hmac):
            raise YouTubeUploadPackValidationError("Persisted manifest HMAC column mismatch")
        verify_upload_pack_manifest(manifest, signing_secret=self._signing_secret)
        return manifest

    def save_pack(self, manifest: UploadPackManifest) -> UploadPackManifest:
        """Idempotently persist ``manifest`` and charge daily quota once per idempotency key."""
        verify_upload_pack_manifest(manifest, signing_secret=self._signing_secret)
        norm_tenant = _validate_tenant_id(manifest.tenant_id)

        payload_json = json.dumps(
            manifest.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        conn = self._connect()
        try:
            with conn:
                existing_idem = conn.execute(
                    """
                    SELECT payload_json, manifest_hmac
                    FROM youtube_upload_packs
                    WHERE tenant_id = ? AND idempotency_key = ?
                    """,
                    (norm_tenant, manifest.idempotency_key),
                ).fetchone()
                if existing_idem is not None:
                    return self._deserialize_and_verify(
                        payload_json=str(existing_idem[0]),
                        row_hmac=str(existing_idem[1]),
                        expected_tenant_id=norm_tenant,
                    )

                existing_id = conn.execute(
                    "SELECT tenant_id FROM youtube_upload_packs WHERE pack_id = ?",
                    (manifest.pack_id,),
                ).fetchone()
                if existing_id is not None:
                    raise YouTubeUploadPackValidationError(f"Pack ID '{manifest.pack_id}' already exists")

                conn.execute(
                    """
                    INSERT INTO youtube_upload_packs (
                        pack_id,
                        tenant_id,
                        channel_id,
                        idempotency_key,
                        format_kind,
                        pacific_day,
                        quota_units,
                        created_at,
                        manifest_hmac,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        manifest.pack_id,
                        norm_tenant,
                        manifest.channel_id,
                        manifest.idempotency_key,
                        manifest.format_kind,
                        manifest.pacific_day,
                        manifest.quota_units,
                        manifest.created_at,
                        manifest.manifest_hmac,
                        payload_json,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO youtube_quota_ledger (tenant_id, pacific_day, consumed_units)
                    VALUES (?, ?, ?)
                    ON CONFLICT(tenant_id, pacific_day) DO UPDATE SET
                        consumed_units = youtube_quota_ledger.consumed_units + excluded.consumed_units
                    """,
                    (norm_tenant, manifest.pacific_day, manifest.quota_units),
                )
        finally:
            conn.close()
        return manifest

    def get_consumed_units(self, *, tenant_id: str, pacific_day: str) -> int:
        """Return accumulated YouTube Data API v3 units for ``tenant_id`` on ``pacific_day``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        if not _PACIFIC_DAY_RE.fullmatch(pacific_day.strip()):
            raise YouTubeUploadPackValidationError("pacific_day must match YYYY-MM-DD")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT consumed_units
                FROM youtube_quota_ledger
                WHERE tenant_id = ? AND pacific_day = ?
                """,
                (norm_tenant, pacific_day.strip()),
            ).fetchone()
            return int(row[0]) if row is not None else 0
        finally:
            conn.close()

    def get_pack(self, pack_id: str, *, tenant_id: str) -> UploadPackManifest:
        """Load and HMAC-verify ``pack_id`` scoped to ``tenant_id`` (404 on unknown/cross-tenant)."""
        norm_tenant = _validate_tenant_id(tenant_id)
        clean_id = pack_id.strip() if isinstance(pack_id, str) else ""
        if not _PACK_ID_RE.fullmatch(clean_id):
            raise YouTubeUploadPackValidationError("Invalid pack_id format")

        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT payload_json, manifest_hmac
                FROM youtube_upload_packs
                WHERE pack_id = ? AND tenant_id = ?
                """,
                (clean_id, norm_tenant),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise YouTubeUploadPackNotFoundError(f"YouTube upload pack '{clean_id}' not found")
        return self._deserialize_and_verify(
            payload_json=str(row[0]),
            row_hmac=str(row[1]),
            expected_tenant_id=norm_tenant,
        )

    def list_packs(self, *, tenant_id: str, limit: int = 50) -> list[UploadPackManifest]:
        """List and HMAC-verify upload packs belonging strictly to ``tenant_id``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
            raise YouTubeUploadPackValidationError("limit must be an integer between 1 and 500")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT payload_json, manifest_hmac
                FROM youtube_upload_packs
                WHERE tenant_id = ?
                ORDER BY created_at DESC, pack_id DESC
                LIMIT ?
                """,
                (norm_tenant, limit),
            ).fetchall()
        finally:
            conn.close()

        return [
            self._deserialize_and_verify(
                payload_json=str(r[0]),
                row_hmac=str(r[1]),
                expected_tenant_id=norm_tenant,
            )
            for r in rows
        ]

    def delete_pack(self, pack_id: str, *, tenant_id: str) -> None:
        """Delete an upload pack scoped to ``tenant_id`` (404 on unknown or cross-tenant ID)."""
        norm_tenant = _validate_tenant_id(tenant_id)
        clean_id = pack_id.strip() if isinstance(pack_id, str) else ""
        if not _PACK_ID_RE.fullmatch(clean_id):
            raise YouTubeUploadPackValidationError("Invalid pack_id format")
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "DELETE FROM youtube_upload_packs WHERE pack_id = ? AND tenant_id = ?",
                    (clean_id, norm_tenant),
                )
        finally:
            conn.close()

        if cur.rowcount == 0:
            raise YouTubeUploadPackNotFoundError(f"YouTube upload pack '{clean_id}' not found")


__all__ = [
    "ComposedThumbnailResult",
    "CoverFrameSelection",
    "DEFAULT_DAILY_QUOTA_UNITS",
    "DEFAULT_QUOTA_RESERVE_UNITS",
    "PACIFIC_TZ",
    "QueuedUploadJob",
    "ScheduledUploadSlot",
    "UploadPackManifest",
    "UploadSchedulePlan",
    "ValidatedYouTubeMetadata",
    "YOUTUBE_API_COSTS",
    "YOUTUBE_MAX_DESCRIPTION_BYTES",
    "YOUTUBE_MAX_TAGS_CHARS",
    "YOUTUBE_MAX_THUMBNAIL_BYTES",
    "YOUTUBE_MAX_TITLE_CHARS",
    "YouTubeChapter",
    "YouTubeChapterSpec",
    "YouTubeMetadataInput",
    "YouTubeQuotaScheduler",
    "YouTubeUploadPackError",
    "YouTubeUploadPackNotFoundError",
    "YouTubeUploadPackStore",
    "YouTubeUploadPackValidationError",
    "build_signed_upload_pack_manifest",
    "compose_youtube_thumbnail",
    "compute_upload_idempotency_key",
    "compute_wcag_contrast_ratio",
    "estimate_upload_quota_units",
    "next_pacific_midnight_utc",
    "pacific_quota_day",
    "plan_upload_schedule",
    "select_best_cover_frame",
    "validate_youtube_metadata",
    "verify_upload_pack_manifest",
]
