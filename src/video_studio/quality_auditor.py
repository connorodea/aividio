"""Rendered video quality gate, mobile phone viewport HUD/WCAG auditor, and audit store.

Addresses `prod-readiness-2026-11-11.json` Customer Path & Output Quality gap line 166
(*"real phone rendering; video quality"*) using ONLY Python 3.13 stdlib + `pydantic` + `PIL`:

1. `ffprobe` + single-pass `ffmpeg` stream, visual-defect, A/V sync, and EBU R128 loudness
   auditor (`audit_rendered_video`) catching black frames, stuck/frozen frames, silent/muted or
   clipped narration, incompatible mobile pixel formats (`yuv444p`), and A/V duration drift.
2. Real mobile viewport (`iphone_15` `390x844` and `android_compact` `360x800`) safe-zone HUD
   occlusion (`youtube_shorts`, `tiktok`, `instagram_reels`), mobile CSS font-size, and WCAG 2.1
   relative-luminance contrast auditor (`audit_mobile_viewport_readability`) plus Lanczos PNG
   preview generator (`render_mobile_viewport_preview`).
3. SQLite WAL `VideoQualityAuditStore` with strict `404` `QualityAuditNotFoundError` scope
   isolation.
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import threading
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field

DeviceName = Literal["iphone_15", "android_compact"]
SocialPlatform = Literal["youtube_shorts", "tiktok", "instagram_reels"]

_BLACK_START_RE = re.compile(r"black_start:\s*([0-9.]+)")
_BLACK_DUR_RE = re.compile(r"black_duration:\s*([0-9.]+)")
_FREEZE_START_RE = re.compile(r"freeze_start:\s*([0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9.]+)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9.]+)")
_SILENCE_DUR_RE = re.compile(r"silence_duration:\s*([0-9.]+)")
_SUMMARY_INTEGRATED_RE = re.compile(r"Integrated loudness:\s+I:\s*([-0-9.]+|-inf)\s*LUFS", re.MULTILINE)
_SUMMARY_PEAK_RE = re.compile(r"True peak:\s+Peak:\s*([-0-9.]+|-inf)\s*dBFS", re.MULTILINE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS video_quality_audits (
    audit_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    passed INTEGER NOT NULL,
    quality_score REAL NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quality_audits_scope_created
    ON video_quality_audits (scope_id, created_at);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_identifier(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or len(cleaned) > 128 or "\x00" in cleaned:
        raise VideoQualityAuditError(
            f"Invalid {field_name}: must be 1..128 printable chars",
            status_code=422,
        )
    return cleaned


class VideoQualityAuditError(RuntimeError):
    """Raised when input media paths, symlinks, or parameters violate validation (`422`)."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class QualityAuditNotFoundError(VideoQualityAuditError):
    """Raised when a quality audit report does not exist in the caller's scope (`404`)."""

    def __init__(self, audit_id: str) -> None:
        super().__init__(f"Quality audit '{audit_id}' not found", status_code=404)
        self.audit_id = audit_id


class MobileDeviceProfile(BaseModel):
    """CSS pixel viewport geometry for a physical mobile phone profile."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: DeviceName
    viewport_width: int = Field(ge=240)
    viewport_height: int = Field(ge=400)


class NormalizedRect(BaseModel):
    """Fractional `[0.0, 1.0]` rectangle `(x0, y0, x1, y1)` inside a mobile viewport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    x0: float = Field(ge=0.0, le=1.0)
    y0: float = Field(ge=0.0, le=1.0)
    x1: float = Field(ge=0.0, le=1.0)
    y1: float = Field(ge=0.0, le=1.0)


class PlatformHudSpec(BaseModel):
    """HUD occlusion zones overlaid by short-form mobile players."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform: SocialPlatform
    occlusion_zones: list[NormalizedRect]


MOBILE_DEVICES: dict[DeviceName, MobileDeviceProfile] = {
    "iphone_15": MobileDeviceProfile(name="iphone_15", viewport_width=390, viewport_height=844),
    "android_compact": MobileDeviceProfile(name="android_compact", viewport_width=360, viewport_height=800),
}

PLATFORM_HUD_SPECS: dict[SocialPlatform, PlatformHudSpec] = {
    "tiktok": PlatformHudSpec(
        platform="tiktok",
        occlusion_zones=[
            NormalizedRect(label="top_status_tabs", x0=0.0, y0=0.0, x1=1.0, y1=0.12),
            NormalizedRect(label="right_action_rail", x0=0.895, y0=0.42, x1=1.0, y1=0.88),
            NormalizedRect(label="bottom_caption_drawer", x0=0.0, y0=0.78, x1=1.0, y1=1.0),
        ],
    ),
    "youtube_shorts": PlatformHudSpec(
        platform="youtube_shorts",
        occlusion_zones=[
            NormalizedRect(label="top_header_bar", x0=0.0, y0=0.0, x1=1.0, y1=0.11),
            NormalizedRect(label="right_engagement_rail", x0=0.895, y0=0.44, x1=1.0, y1=0.88),
            NormalizedRect(label="bottom_channel_drawer", x0=0.0, y0=0.79, x1=1.0, y1=1.0),
        ],
    ),
    "instagram_reels": PlatformHudSpec(
        platform="instagram_reels",
        occlusion_zones=[
            NormalizedRect(label="top_reels_header", x0=0.0, y0=0.0, x1=1.0, y1=0.11),
            NormalizedRect(label="right_Action_column", x0=0.895, y0=0.44, x1=1.0, y1=0.89),
            NormalizedRect(label="bottom_audio_drawer", x0=0.0, y0=0.80, x1=1.0, y1=1.0),
        ],
    ),
}


class CaptionPlacement(BaseModel):
    """Source-frame caption bounding box and styling evaluated for mobile readability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    font_px: float = Field(gt=0.0)
    text_rgb: tuple[int, int, int] = (255, 255, 255)
    stroke_or_bg_rgb: tuple[int, int, int] | None = (16, 18, 24)


class QualityAuditPolicy(BaseModel):
    """Thresholds for rendered MP4 stream, visual/audio defect, and mobile readability checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_video_codecs: tuple[str, ...] = ("h264",)
    required_pixel_format: str = "yuv420p"
    allowed_resolutions: tuple[tuple[int, int], ...] = ((1080, 1920), (1920, 1080))
    min_fps: float = Field(default=23.5, gt=0.0)
    require_audio_stream: bool = True
    allowed_audio_codecs: tuple[str, ...] = ("aac",)
    max_av_drift_seconds: float = Field(default=0.15, ge=0.0)
    max_black_frame_ratio: float = Field(default=0.10, ge=0.0, le=1.0)
    max_black_span_seconds: float = Field(default=0.35, ge=0.0)
    max_freeze_frame_ratio: float = Field(default=0.25, ge=0.0, le=1.0)
    max_audio_silence_ratio: float = Field(default=0.60, ge=0.0, le=1.0)
    min_integrated_lufs: float = -30.0
    max_integrated_lufs: float = -8.0
    max_true_peak_dbtp: float = -0.5
    max_hud_occlusion_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    min_wcag_contrast_ratio: float = Field(default=4.5, gt=1.0)
    min_mobile_font_px: float = Field(default=14.0, gt=0.0)


class CaptionReadabilityFinding(BaseModel):
    """Per-caption evaluation on a specific `(device, platform)` mobile viewport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    occlusion_ratio: float = Field(ge=0.0, le=1.0)
    contrast_ratio: float = Field(ge=1.0)
    mobile_font_px: float = Field(gt=0.0)
    passed: bool
    issues: list[str]


class MobileViewportAuditResult(BaseModel):
    """Readability result for a rendered video on one mobile `(device, platform)` pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    device: DeviceName
    platform: SocialPlatform
    viewport_width: int
    viewport_height: int
    max_occlusion_ratio: float = Field(ge=0.0, le=1.0)
    min_contrast_ratio: float = Field(ge=1.0)
    min_mobile_font_px: float = Field(gt=0.0)
    caption_findings: list[CaptionReadabilityFinding]
    passed: bool
    issues: list[str]


class VideoQualityReport(BaseModel):
    """Comprehensive technical, visual, audio, and mobile viewport quality report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    audit_id: str
    video_path: str
    video_codec: str
    pixel_format: str
    width: int
    height: int
    fps: float
    video_duration_s: float
    audio_codec: str | None
    audio_duration_s: float | None
    av_drift_seconds: float
    bitrate_bps: int
    black_frame_ratio: float
    max_black_span_seconds: float
    freeze_frame_ratio: float
    audio_silence_ratio: float
    integrated_lufs: float
    true_peak_dbtp: float
    mobile_viewport_results: list[MobileViewportAuditResult]
    quality_score: float = Field(ge=0.0, le=100.0)
    passed: bool
    blocking_reasons: list[str]
    created_at: str = Field(default_factory=_utc_now_iso)


def _ensure_regular_input_file(path: Path, label: str) -> Path:
    target = Path(path)
    if target.is_symlink() or target.parent.is_symlink():
        raise VideoQualityAuditError(f"Refusing symlinked {label} path: {target}", status_code=422)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise VideoQualityAuditError(f"Cannot open {label} {target}: {exc}", status_code=422) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise VideoQualityAuditError(f"{label} must be a non-empty regular file: {target}", status_code=422)
    finally:
        os.close(fd)
    return target


def _parse_frame_rate(raw_rate: str) -> float:
    if "/" in raw_rate:
        num_str, den_str = raw_rate.split("/", 1)
        num, den = float(num_str), float(den_str)
        return (num / den) if den != 0.0 else 0.0
    try:
        return float(raw_rate)
    except ValueError:
        return 0.0


def _srgb_relative_luminance(rgb: tuple[int, int, int]) -> float:
    channels: list[float] = []
    for channel in rgb:
        clamped = max(0, min(255, int(channel))) / 255.0
        if clamped <= 0.04045:
            channels.append(clamped / 12.92)
        else:
            channels.append(((clamped + 0.055) / 1.055) ** 2.4)
    return (0.2126 * channels[0]) + (0.7152 * channels[1]) + (0.0722 * channels[2])


def _wcag_contrast_ratio(rgb_a: tuple[int, int, int], rgb_b: tuple[int, int, int]) -> float:
    lum_a = _srgb_relative_luminance(rgb_a)
    lum_b = _srgb_relative_luminance(rgb_b)
    bright, dark = (lum_a, lum_b) if lum_a >= lum_b else (lum_b, lum_a)
    return (bright + 0.05) / (dark + 0.05)


def _rect_union_intersection_ratio(
    box: tuple[float, float, float, float],
    hud_rects: Sequence[tuple[float, float, float, float]],
) -> float:
    bx0, by0, bx1, by1 = box
    box_area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    if box_area <= 0.0:
        return 0.0

    clipped: list[tuple[float, float, float, float]] = []
    xs: set[float] = {bx0, bx1}
    ys: set[float] = {by0, by1}
    for hx0, hy0, hx1, hy1 in hud_rects:
        ix0, iy0 = max(bx0, hx0), max(by0, hy0)
        ix1, iy1 = min(bx1, hx1), min(by1, hy1)
        if ix1 > ix0 and iy1 > iy0:
            clipped.append((ix0, iy0, ix1, iy1))
            xs.update((ix0, ix1))
            ys.update((iy0, iy1))

    if not clipped:
        return 0.0

    sorted_x = sorted(xs)
    sorted_y = sorted(ys)
    covered_area = 0.0
    for xi in range(len(sorted_x) - 1):
        cx0, cx1 = sorted_x[xi], sorted_x[xi + 1]
        mid_x = 0.5 * (cx0 + cx1)
        for yi in range(len(sorted_y) - 1):
            cy0, cy1 = sorted_y[yi], sorted_y[yi + 1]
            mid_y = 0.5 * (cy0 + cy1)
            if any(rx0 <= mid_x <= rx1 and ry0 <= mid_y <= ry1 for rx0, ry0, rx1, ry1 in clipped):
                covered_area += (cx1 - cx0) * (cy1 - cy0)

    return min(1.0, max(0.0, covered_area / box_area))


def _extract_frame_image(video_path: Path, *, timestamp_s: float) -> Image.Image:
    safe_ts = max(0.0, float(timestamp_s))
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{safe_ts:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-",
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        # Fallback to frame 0 if timestamp was slightly past stream end
        cmd_zero = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ]
        proc = subprocess.run(cmd_zero, check=False, capture_output=True)
        if proc.returncode != 0 or not proc.stdout:
            raise VideoQualityAuditError(
                f"Failed extracting video frame from {video_path}: {proc.stderr.decode('utf-8', 'replace')[:200]}",
                status_code=422,
            )
    with Image.open(io.BytesIO(proc.stdout)) as img:
        return img.convert("RGB")


def _sample_region_mean_rgb(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int]:
    x0 = max(0, min(img.width - 1, box[0]))
    y0 = max(0, min(img.height - 1, box[1]))
    x1 = max(x0 + 1, min(img.width, box[2]))
    y1 = max(y0 + 1, min(img.height, box[3]))
    cropped = img.crop((x0, y0, x1, y1)).resize((16, 16), Image.Resampling.BILINEAR)
    raw = cropped.tobytes()
    pixel_count = len(raw) // 3
    if pixel_count <= 0:
        return (128, 128, 128)
    r_sum = sum(raw[0::3])
    g_sum = sum(raw[1::3])
    b_sum = sum(raw[2::3])
    return (r_sum // pixel_count, g_sum // pixel_count, b_sum // pixel_count)


def _evaluate_mobile_viewport_on_frame(
    source_frame: Image.Image,
    *,
    captions: Sequence[CaptionPlacement],
    device_profile: DeviceName,
    platform: SocialPlatform,
    policy: QualityAuditPolicy,
) -> MobileViewportAuditResult:
    if device_profile not in MOBILE_DEVICES:
        raise VideoQualityAuditError(f"Unsupported device_profile: {device_profile}", status_code=422)
    if platform not in PLATFORM_HUD_SPECS:
        raise VideoQualityAuditError(f"Unsupported platform: {platform}", status_code=422)

    dev = MOBILE_DEVICES[device_profile]
    hud_spec = PLATFORM_HUD_SPECS[platform]
    vw, vh = dev.viewport_width, dev.viewport_height
    fw, fh = max(1, source_frame.width), max(1, source_frame.height)
    mobile_img = source_frame.resize((vw, vh), Image.Resampling.LANCZOS)

    hud_pixels: list[tuple[float, float, float, float]] = [
        (z.x0 * vw, z.y0 * vh, z.x1 * vw, z.y1 * vh) for z in hud_spec.occlusion_zones
    ]

    scale_x = vw / fw
    scale_y = vh / fh

    if not captions:
        return MobileViewportAuditResult(
            device=device_profile,
            platform=platform,
            viewport_width=vw,
            viewport_height=vh,
            max_occlusion_ratio=0.0,
            min_contrast_ratio=21.0,
            min_mobile_font_px=policy.min_mobile_font_px,
            caption_findings=[],
            passed=True,
            issues=[],
        )

    findings: list[CaptionReadabilityFinding] = []
    all_issues: list[str] = []

    for cap in captions:
        mx0 = cap.x * scale_x
        my0 = cap.y * scale_y
        mx1 = (cap.x + cap.width) * scale_x
        my1 = (cap.y + cap.height) * scale_y

        occlusion = round(_rect_union_intersection_ratio((mx0, my0, mx1, my1), hud_pixels), 4)
        mobile_font = round(cap.font_px * scale_x, 2)

        if cap.stroke_or_bg_rgb is not None:
            contrast = round(_wcag_contrast_ratio(cap.text_rgb, cap.stroke_or_bg_rgb), 3)
        else:
            bg_rgb = _sample_region_mean_rgb(
                mobile_img,
                (int(mx0), int(my0), max(int(mx0) + 1, int(math.ceil(mx1))), max(int(my0) + 1, int(math.ceil(my1)))),
            )
            contrast = round(_wcag_contrast_ratio(cap.text_rgb, bg_rgb), 3)

        cap_issues: list[str] = []
        if occlusion > policy.max_hud_occlusion_ratio:
            cap_issues.append(
                f"{device_profile}/{platform}: caption HUD occlusion "
                f"{occlusion:.2f} > {policy.max_hud_occlusion_ratio:.2f}"
            )
        if contrast < policy.min_wcag_contrast_ratio:
            cap_issues.append(
                f"{device_profile}/{platform}: WCAG contrast {contrast:.2f} < {policy.min_wcag_contrast_ratio:.2f}"
            )
        if mobile_font < policy.min_mobile_font_px:
            cap_issues.append(
                f"{device_profile}/{platform}: mobile font {mobile_font:.1f}px < {policy.min_mobile_font_px:.1f}px"
            )

        all_issues.extend(cap_issues)
        findings.append(
            CaptionReadabilityFinding(
                text=cap.text,
                occlusion_ratio=occlusion,
                contrast_ratio=contrast,
                mobile_font_px=mobile_font,
                passed=len(cap_issues) == 0,
                issues=cap_issues,
            )
        )

    return MobileViewportAuditResult(
        device=device_profile,
        platform=platform,
        viewport_width=vw,
        viewport_height=vh,
        max_occlusion_ratio=max(f.occlusion_ratio for f in findings),
        min_contrast_ratio=min(f.contrast_ratio for f in findings),
        min_mobile_font_px=min(f.mobile_font_px for f in findings),
        caption_findings=findings,
        passed=len(all_issues) == 0,
        issues=all_issues,
    )


def audit_mobile_viewport_readability(
    video_path: Path,
    *,
    captions: Sequence[CaptionPlacement],
    device_profile: DeviceName = "iphone_15",
    platform: SocialPlatform = "tiktok",
    timestamp_s: float = 0.25,
    policy: QualityAuditPolicy | None = None,
) -> MobileViewportAuditResult:
    """Audit caption HUD occlusion, WCAG 2.1 contrast, and mobile font scaling on a phone viewport."""
    target = _ensure_regular_input_file(video_path, "video_path")
    active_policy = policy or QualityAuditPolicy()
    frame = _extract_frame_image(target, timestamp_s=timestamp_s)
    return _evaluate_mobile_viewport_on_frame(
        frame,
        captions=captions,
        device_profile=device_profile,
        platform=platform,
        policy=active_policy,
    )


def render_mobile_viewport_preview(
    video_path: Path,
    output_png: Path,
    *,
    timestamp_s: float = 0.25,
    device_profile: DeviceName = "iphone_15",
    platform: SocialPlatform = "tiktok",
    captions: Sequence[CaptionPlacement] = (),
) -> Path:
    """Render a real mobile-resolution PNG preview showing HUD occlusion zones and captions."""
    target = _ensure_regular_input_file(video_path, "video_path")
    out = Path(output_png)
    if out.is_symlink():
        raise VideoQualityAuditError(f"Refusing symlinked output PNG path: {out}", status_code=422)
    if out.parent.exists() and out.parent.is_symlink():
        raise VideoQualityAuditError(f"Refusing symlinked output PNG parent dir: {out.parent}", status_code=422)
    if device_profile not in MOBILE_DEVICES:
        raise VideoQualityAuditError(f"Unsupported device_profile: {device_profile}", status_code=422)
    if platform not in PLATFORM_HUD_SPECS:
        raise VideoQualityAuditError(f"Unsupported platform: {platform}", status_code=422)

    out.parent.mkdir(parents=True, exist_ok=True)
    dev = MOBILE_DEVICES[device_profile]
    hud_spec = PLATFORM_HUD_SPECS[platform]
    vw, vh = dev.viewport_width, dev.viewport_height

    src_frame = _extract_frame_image(target, timestamp_s=timestamp_s)
    fw, fh = max(1, src_frame.width), max(1, src_frame.height)
    base_rgba = src_frame.resize((vw, vh), Image.Resampling.LANCZOS).convert("RGBA")
    overlay = Image.new("RGBA", (vw, vh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    for zone in hud_spec.occlusion_zones:
        zx0, zy0 = int(zone.x0 * vw), int(zone.y0 * vh)
        zx1, zy1 = int(zone.x1 * vw), int(zone.y1 * vh)
        draw.rectangle([zx0, zy0, zx1, zy1], fill=(220, 38, 38, 84), outline=(248, 113, 113, 190), width=1)

    scale_x = vw / fw
    scale_y = vh / fh
    for cap in captions:
        cx0, cy0 = int(cap.x * scale_x), int(cap.y * scale_y)
        cx1, cy1 = int((cap.x + cap.width) * scale_x), int((cap.y + cap.height) * scale_y)
        fill_rgba = (*cap.stroke_or_bg_rgb, 210) if cap.stroke_or_bg_rgb is not None else (0, 0, 0, 0)
        draw.rectangle([cx0, cy0, cx1, cy1], fill=fill_rgba, outline=(34, 197, 94, 230), width=2)
        draw.text((cx0 + 6, cy0 + 6), cap.text[:42], fill=(*cap.text_rgb, 255))

    composited = Image.alpha_composite(base_rgba, overlay).convert("RGB")
    tmp_out = out.with_suffix(out.suffix + ".tmp")
    if tmp_out.is_symlink():
        raise VideoQualityAuditError(f"Refusing symlinked temporary PNG path: {tmp_out}", status_code=422)
    composited.save(tmp_out, format="PNG")
    os.replace(tmp_out, out)
    return out


def _probe_media_streams(video_path: Path) -> dict[str, object]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        raise VideoQualityAuditError(
            f"ffprobe failed on {video_path}: {proc.stderr.strip()[:200]}",
            status_code=422,
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise VideoQualityAuditError(f"Malformed ffprobe JSON output: {exc}", status_code=422) from exc
    if not isinstance(data, dict):
        raise VideoQualityAuditError("Unexpected ffprobe payload root", status_code=422)
    return data


def _analyze_signal_defects(
    video_path: Path,
    *,
    video_duration_s: float,
    has_audio: bool,
) -> tuple[float, float, float, float, float, float]:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(video_path),
        "-vf",
        "scale=270:-2,blackdetect=d=0.1:pix_th=0.10,freezedetect=n=0.003:d=0.3",
    ]
    if has_audio:
        cmd.extend(["-af", "silencedetect=n=-50dB:d=0.2,ebur128=peak=true"])
    else:
        cmd.append("-an")
    cmd.extend(["-f", "null", "-"])

    proc = subprocess.run(cmd, check=False, capture_output=True, text=True, errors="replace")
    stderr = proc.stderr
    denom = max(0.001, video_duration_s)

    black_spans: list[float] = []
    open_black: float | None = None
    freeze_spans: list[float] = []
    open_freeze: float | None = None
    silence_spans: list[float] = []
    open_silence: float | None = None

    for line in stderr.splitlines():
        b_dur = _BLACK_DUR_RE.search(line)
        if b_dur is not None:
            black_spans.append(float(b_dur.group(1)))
            open_black = None
        else:
            b_start = _BLACK_START_RE.search(line)
            if b_start is not None:
                open_black = float(b_start.group(1))

        f_dur = _FREEZE_DUR_RE.search(line)
        if f_dur is not None:
            freeze_spans.append(float(f_dur.group(1)))
            open_freeze = None
        else:
            f_start = _FREEZE_START_RE.search(line)
            if f_start is not None:
                open_freeze = float(f_start.group(1))

        s_dur = _SILENCE_DUR_RE.search(line)
        if s_dur is not None:
            silence_spans.append(float(s_dur.group(1)))
            open_silence = None
        else:
            s_start = _SILENCE_START_RE.search(line)
            if s_start is not None:
                open_silence = float(s_start.group(1))

    if open_black is not None and video_duration_s > open_black:
        black_spans.append(video_duration_s - open_black)
    if open_freeze is not None and video_duration_s > open_freeze:
        freeze_spans.append(video_duration_s - open_freeze)
    if open_silence is not None and video_duration_s > open_silence:
        silence_spans.append(video_duration_s - open_silence)

    black_ratio = min(1.0, sum(black_spans) / denom)
    max_black_span = max(black_spans, default=0.0)
    freeze_ratio = min(1.0, sum(freeze_spans) / denom)
    silence_ratio = min(1.0, sum(silence_spans) / denom) if has_audio else 1.0

    integrated_lufs = -70.0
    true_peak_dbtp = -70.0
    if has_audio:
        lufs_matches = _SUMMARY_INTEGRATED_RE.findall(stderr)
        if lufs_matches:
            raw_lufs = lufs_matches[-1]
            integrated_lufs = -70.0 if raw_lufs == "-inf" else float(raw_lufs)
        peak_matches = _SUMMARY_PEAK_RE.findall(stderr)
        if peak_matches:
            raw_peak = peak_matches[-1]
            true_peak_dbtp = -70.0 if raw_peak == "-inf" else float(raw_peak)

    return (
        round(black_ratio, 4),
        round(max_black_span, 4),
        round(freeze_ratio, 4),
        round(silence_ratio, 4),
        round(integrated_lufs, 2),
        round(true_peak_dbtp, 2),
    )


def audit_rendered_video(
    video_path: Path,
    *,
    policy: QualityAuditPolicy | None = None,
    captions: Sequence[CaptionPlacement] = (),
    platforms: Sequence[SocialPlatform] = ("youtube_shorts", "tiktok", "instagram_reels"),
    devices: Sequence[DeviceName] = ("iphone_15", "android_compact"),
    sample_timestamp_s: float = 0.25,
) -> VideoQualityReport:
    """Run technical stream, visual/audio defect, loudness, and mobile viewport quality gates."""
    target = _ensure_regular_input_file(video_path, "video_path")
    active_policy = policy or QualityAuditPolicy()
    probe = _probe_media_streams(target)

    streams_obj = probe.get("streams")
    streams = streams_obj if isinstance(streams_obj, list) else []
    fmt_obj = probe.get("format")
    fmt = fmt_obj if isinstance(fmt_obj, dict) else {}

    v_stream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise VideoQualityAuditError(f"No video stream found in {target}", status_code=422)
    a_stream = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)

    v_codec = str(v_stream.get("codec_name", "unknown")).lower()
    pix_fmt = str(v_stream.get("pix_fmt", "unknown")).lower()
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    fps = round(
        _parse_frame_rate(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "0/1")),
        3,
    )
    fmt_dur = float(fmt.get("duration") or 0.0)
    v_dur = float(v_stream.get("duration") or fmt_dur or 0.0)
    bitrate_bps = int(fmt.get("bit_rate") or v_stream.get("bit_rate") or 0)

    a_codec: str | None = None
    a_dur: float | None = None
    av_drift = 0.0
    if a_stream is not None:
        a_codec = str(a_stream.get("codec_name", "unknown")).lower()
        a_dur = float(a_stream.get("duration") or fmt_dur or 0.0)
        av_drift = round(abs(v_dur - a_dur), 4)

    (
        black_ratio,
        max_black_span,
        freeze_ratio,
        silence_ratio,
        integrated_lufs,
        true_peak_dbtp,
    ) = _analyze_signal_defects(target, video_duration_s=v_dur, has_audio=a_stream is not None)

    reasons: list[str] = []
    penalties = 0.0

    if v_codec not in active_policy.allowed_video_codecs:
        reasons.append(f"video_codec '{v_codec}' not in {active_policy.allowed_video_codecs}")
        penalties += 25.0
    if pix_fmt != active_policy.required_pixel_format:
        reasons.append(
            f"pixel_format '{pix_fmt}' incompatible with universal mobile decode "
            f"(expected '{active_policy.required_pixel_format}')"
        )
        penalties += 30.0
    if (width, height) not in active_policy.allowed_resolutions:
        reasons.append(f"resolution {width}x{height} not in {active_policy.allowed_resolutions}")
        penalties += 20.0
    if fps < active_policy.min_fps:
        reasons.append(f"fps {fps:.2f} below minimum {active_policy.min_fps:.2f}")
        penalties += 15.0
    if bitrate_bps <= 0:
        reasons.append("bitrate_bps is zero")
        penalties += 20.0

    if active_policy.require_audio_stream and a_stream is None:
        reasons.append("missing required audio stream")
        penalties += 35.0
    elif a_stream is not None:
        if a_codec not in active_policy.allowed_audio_codecs:
            reasons.append(f"audio_codec '{a_codec}' not in {active_policy.allowed_audio_codecs}")
            penalties += 20.0
        if av_drift > active_policy.max_av_drift_seconds:
            reasons.append(f"av_drift {av_drift:.3f}s exceeds max {active_policy.max_av_drift_seconds:.3f}s")
            penalties += 25.0
        if silence_ratio > active_policy.max_audio_silence_ratio:
            reasons.append(
                f"audio silence ratio {silence_ratio:.2f} exceeds {active_policy.max_audio_silence_ratio:.2f}"
            )
            penalties += 30.0
        if integrated_lufs < active_policy.min_integrated_lufs or integrated_lufs > active_policy.max_integrated_lufs:
            reasons.append(
                f"integrated loudness {integrated_lufs:.1f} LUFS outside "
                f"[{active_policy.min_integrated_lufs:.1f}, {active_policy.max_integrated_lufs:.1f}]"
            )
            penalties += 20.0
        if true_peak_dbtp > active_policy.max_true_peak_dbtp:
            reasons.append(
                f"audio true peak {true_peak_dbtp:.2f} dBTP exceeds {active_policy.max_true_peak_dbtp:.2f} dBTP"
            )
            penalties += 15.0

    if black_ratio > active_policy.max_black_frame_ratio or max_black_span > active_policy.max_black_span_seconds:
        reasons.append(f"black frame defect: ratio={black_ratio:.2f}, max_span={max_black_span:.2f}s")
        penalties += 35.0
    if freeze_ratio > active_policy.max_freeze_frame_ratio:
        reasons.append(
            f"freeze frame defect: ratio={freeze_ratio:.2f} exceeds {active_policy.max_freeze_frame_ratio:.2f}"
        )
        penalties += 30.0

    mobile_results: list[MobileViewportAuditResult] = []
    if captions:
        sampled_frame = _extract_frame_image(target, timestamp_s=min(sample_timestamp_s, max(0.0, v_dur * 0.5)))
        for dev_name in devices:
            for plat_name in platforms:
                mv_res = _evaluate_mobile_viewport_on_frame(
                    sampled_frame,
                    captions=captions,
                    device_profile=dev_name,
                    platform=plat_name,
                    policy=active_policy,
                )
                mobile_results.append(mv_res)
                if not mv_res.passed:
                    reasons.extend(mv_res.issues)
                    penalties += 15.0

    score = round(max(0.0, 100.0 - penalties), 2)
    return VideoQualityReport(
        audit_id=f"vqa_{uuid.uuid4().hex}",
        video_path=str(target),
        video_codec=v_codec,
        pixel_format=pix_fmt,
        width=width,
        height=height,
        fps=fps,
        video_duration_s=round(v_dur, 4),
        audio_codec=a_codec,
        audio_duration_s=round(a_dur, 4) if a_dur is not None else None,
        av_drift_seconds=av_drift,
        bitrate_bps=bitrate_bps,
        black_frame_ratio=black_ratio,
        max_black_span_seconds=max_black_span,
        freeze_frame_ratio=freeze_ratio,
        audio_silence_ratio=silence_ratio,
        integrated_lufs=integrated_lufs,
        true_peak_dbtp=true_peak_dbtp,
        mobile_viewport_results=mobile_results,
        quality_score=score,
        passed=len(reasons) == 0,
        blocking_reasons=reasons,
    )


class VideoQualityAuditStore:
    """SQLite WAL persistence store for `VideoQualityReport` records with `404` scope isolation."""

    def __init__(self, db_path: Path | str) -> None:
        resolved = Path(db_path)
        if resolved.is_symlink() or resolved.parent.is_symlink():
            raise VideoQualityAuditError(
                "Refusing symlinked VideoQualityAuditStore database path",
                status_code=422,
            )
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def save_report(self, report: VideoQualityReport, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO video_quality_audits (
                    audit_id, scope_id, passed, quality_score, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(audit_id) DO UPDATE SET
                    passed = excluded.passed,
                    quality_score = excluded.quality_score,
                    report_json = excluded.report_json
                """,
                (
                    report.audit_id,
                    scope,
                    1 if report.passed else 0,
                    report.quality_score,
                    report.model_dump_json(),
                    report.created_at,
                ),
            )

    def get_report(self, audit_id: str, *, scope_id: str = "default") -> VideoQualityReport:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(audit_id, "audit_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT report_json
                FROM video_quality_audits
                WHERE audit_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise QualityAuditNotFoundError(ident)
        return VideoQualityReport.model_validate_json(str(row["report_json"]))

    def delete_report(self, audit_id: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(audit_id, "audit_id")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM video_quality_audits WHERE audit_id = ? AND scope_id = ?",
                (ident, scope),
            )
            if cur.rowcount == 0:
                raise QualityAuditNotFoundError(ident)


__all__ = [
    "MOBILE_DEVICES",
    "PLATFORM_HUD_SPECS",
    "CaptionPlacement",
    "CaptionReadabilityFinding",
    "DeviceName",
    "MobileDeviceProfile",
    "MobileViewportAuditResult",
    "NormalizedRect",
    "PlatformHudSpec",
    "QualityAuditNotFoundError",
    "QualityAuditPolicy",
    "SocialPlatform",
    "VideoQualityAuditError",
    "VideoQualityAuditStore",
    "VideoQualityReport",
    "audit_mobile_viewport_readability",
    "audit_rendered_video",
    "render_mobile_viewport_preview",
]
