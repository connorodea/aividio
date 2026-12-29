"""Pure-math subpixel Ken Burns camera trajectory, 2.5D PIL parallax, and ffmpeg zoompan planner.

Provides deterministic subpixel keyframe solving, safe-rectangle crop clamping with zero
out-of-bounds border bleed, subpixel bicubic PIL EXTENT rendering, multi-plane RGBA 2.5D
parallax compositing, injection-safe oversampled ffmpeg zoompan filtergraph generation, and
SQLite WAL persistence with HMAC-SHA256 tamper-evident receipts.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TargetAspect = Literal["9:16", "16:9"]
CameraPreset = Literal[
    "slow_push_in",
    "slow_pull_out",
    "pan_left_to_right",
    "pan_right_to_left",
    "diagonal_reveal",
    "focal_point_lock",
]
EasingKind = Literal["ease_in_out_cubic", "ease_out_quint", "cubic_bezier"]

MIN_SOURCE_DIMENSION: int = 64
MAX_SOURCE_PIXELS: int = 36_000_000
MIN_FPS: int = 24
MAX_FPS: int = 60
MIN_TOTAL_FRAMES: int = 2
MAX_TOTAL_FRAMES: int = 18_000
MIN_ZOOM: float = 1.0
MAX_ZOOM: float = 4.0
MIN_SIGNING_KEY_BYTES: int = 16

_ASPECT_SPECS: dict[TargetAspect, tuple[float, tuple[int, int]]] = {
    "9:16": (9.0 / 16.0, (1080, 1920)),
    "16:9": (16.0 / 9.0, (1920, 1080)),
}
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ALLOWED_PIXEL_FORMATS: frozenset[str] = frozenset({"yuv420p", "yuv444p", "rgb24", "rgba"})
_ALLOWED_EXTRA_VF_LABELS: frozenset[str] = frozenset({"setsar=1"})
_BANNED_SHELL_CHARS: frozenset[str] = frozenset({";", "\n", "\r", "\x00", "`", "$", "|", "&", "<", ">", "\\", '"'})


class CameraMotionError(Exception):
    """Base error for camera motion planning, rendering, and persistence."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class CameraMotionValidationError(CameraMotionError):
    """Raised when camera geometry, velocity, path safety, or receipt integrity fails (422)."""

    status_code: int = 422


class CameraMotionNotFoundError(CameraMotionError):
    """Raised when a tenant-scoped camera plan does not exist (404)."""

    status_code: int = 404


class CameraMotionConflictError(CameraMotionError):
    """Raised on conflicting scene or idempotency replay writes (409)."""

    status_code: int = 409


def _require_strict_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CameraMotionValidationError(f"{field_name} must be an integer")
    return value


def _require_finite_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CameraMotionValidationError(f"{field_name} must be numeric")
    as_float = float(value)
    if not math.isfinite(as_float):
        raise CameraMotionValidationError(f"{field_name} must be finite")
    return as_float


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.match(value):
        raise CameraMotionValidationError(f"Invalid {field_name}: must match safe identifier syntax")
    return value


def _normalize_signing_key(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
    elif isinstance(signing_key, (bytes, bytearray, memoryview)):
        raw = bytes(signing_key)
    else:
        raise CameraMotionValidationError("signing_key must be bytes or str")
    if len(raw) < MIN_SIGNING_KEY_BYTES:
        raise CameraMotionValidationError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")
    return raw


def _assert_no_symlink_chain(path: Path, *, check_sqlite_sidecars: bool = False) -> Path:
    expanded = Path(os.path.abspath(os.fspath(path)))
    cursor = expanded
    visited: list[Path] = []
    while True:
        visited.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    for candidate in reversed(visited):
        if candidate.is_symlink():
            raise CameraMotionValidationError(f"Symlink component rejected in path: {candidate}")

    if expanded.exists():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(os.fspath(expanded), flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EPERM, errno.EACCES):
                raise CameraMotionValidationError(f"Refusing unsafe or symlink target: {expanded}") from exc
            raise CameraMotionValidationError(f"Unable to open path safely: {expanded}") from exc
        else:
            os.close(fd)

    if check_sqlite_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{expanded}{suffix}")
            if sidecar.is_symlink():
                raise CameraMotionValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")

    return expanded


class CubicBezierControlPoints(BaseModel):
    """Monotonic CSS-compatible cubic-bezier(x1, y1, x2, y2) control polygon on [0, 1]^2."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    x1: float
    y1: float
    x2: float
    y2: float

    @model_validator(mode="after")
    def _validate_unit_square(self) -> CubicBezierControlPoints:
        for field_name, val in (("x1", self.x1), ("y1", self.y1), ("x2", self.x2), ("y2", self.y2)):
            if not math.isfinite(val) or val < 0.0 or val > 1.0:
                raise CameraMotionValidationError(
                    f"cubic_bezier {field_name}={val} must be finite and within [0.0, 1.0] for monotonicity"
                )
        return self

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x1, self.y1, self.x2, self.y2)


class CameraKeyframe(BaseModel):
    """Exact per-frame subpixel camera state and aspect-locked crop box."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    frame_index: int
    progress_t: float
    eased_u: float
    center_x: float
    center_y: float
    zoom: float
    crop_x0: float
    crop_y0: float
    crop_w: float
    crop_h: float
    velocity_px_per_sec: float


class CameraTrajectoryPlan(BaseModel):
    """Complete verified subpixel camera motion trajectory across frame_index 0..total_frames-1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preset: CameraPreset
    easing: EasingKind
    bezier_points: tuple[float, float, float, float] | None = None
    source_width: int
    source_height: int
    target_aspect: TargetAspect
    target_aspect_ratio: float
    output_width: int
    output_height: int
    fps: int
    total_frames: int
    start_zoom: float
    end_zoom: float
    focal_point: tuple[float, float]
    max_px_per_sec: float
    peak_px_per_sec: float
    frames: tuple[CameraKeyframe, ...]
    plan_sha256: str


class ParallaxLayer(BaseModel):
    """Single RGBA plane for 2.5D depth-weighted parallax compositing."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True, extra="forbid")

    layer_id: str
    image: Image.Image
    depth_z: float = Field(ge=0.0, le=1.0)
    opacity: float = Field(default=1.0, gt=0.0, le=1.0)

    @field_validator("layer_id")
    @classmethod
    def _check_layer_id(cls, value: str) -> str:
        return _validate_identifier(value, "layer_id")

    @field_validator("image")
    @classmethod
    def _check_image(cls, value: Image.Image) -> Image.Image:
        if not isinstance(value, Image.Image):
            raise CameraMotionValidationError("ParallaxLayer.image must be a PIL.Image.Image")
        w, h = value.size
        if w < MIN_SOURCE_DIMENSION or h < MIN_SOURCE_DIMENSION or (w * h) > MAX_SOURCE_PIXELS:
            raise CameraMotionValidationError(f"Invalid layer dimensions {w}x{h}")
        return value


class CameraMotionReceipt(BaseModel):
    """HMAC-SHA256 tamper-evident receipt binding a tenant scene to its deterministic camera plan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    tenant_id: str
    scene_id: str
    plan_sha256: str
    preset: CameraPreset
    easing: EasingKind
    target_aspect: TargetAspect
    fps: int
    total_frames: int
    output_width: int
    output_height: int
    peak_px_per_sec: float
    zoompan_vf: str
    key_id: str
    created_at_unix: int
    signature_hex: str


def _bezier_coord(s: float, p1: float, p2: float) -> float:
    inv = 1.0 - s
    return 3.0 * inv * inv * s * p1 + 3.0 * inv * s * s * p2 + s * s * s


def _bezier_slope(s: float, p1: float, p2: float) -> float:
    inv = 1.0 - s
    return 3.0 * inv * inv * p1 + 6.0 * inv * s * (p2 - p1) + 3.0 * s * s * (1.0 - p2)


def solve_cubic_bezier(t: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """Evaluate monotonic cubic-bezier(x1, y1, x2, y2) at progress t in [0, 1] via Newton + bisection."""
    t_val = _require_finite_float(t, "t")
    if t_val < 0.0 or t_val > 1.0:
        raise CameraMotionValidationError(f"Progress t={t_val} must lie in [0.0, 1.0]")
    ctrl = CubicBezierControlPoints(x1=x1, y1=y1, x2=x2, y2=y2)
    if t_val <= 0.0:
        return 0.0
    if t_val >= 1.0:
        return 1.0

    lo = 0.0
    hi = 1.0
    s = t_val
    for _ in range(10):
        x_est = _bezier_coord(s, ctrl.x1, ctrl.x2)
        err = x_est - t_val
        if abs(err) <= 1e-13:
            return min(1.0, max(0.0, _bezier_coord(s, ctrl.y1, ctrl.y2)))
        if err < 0.0:
            lo = max(lo, s)
        else:
            hi = min(hi, s)
        slope = _bezier_slope(s, ctrl.x1, ctrl.x2)
        if slope > 1e-6:
            candidate = s - err / slope
            s = candidate if lo < candidate < hi else 0.5 * (lo + hi)
        else:
            s = 0.5 * (lo + hi)

    for _ in range(44):
        mid = 0.5 * (lo + hi)
        x_mid = _bezier_coord(mid, ctrl.x1, ctrl.x2)
        if abs(x_mid - t_val) <= 1e-13:
            s = mid
            break
        if x_mid < t_val:
            lo = mid
        else:
            hi = mid
        s = 0.5 * (lo + hi)

    return min(1.0, max(0.0, _bezier_coord(s, ctrl.y1, ctrl.y2)))


def evaluate_easing(
    t: float,
    easing: EasingKind = "ease_in_out_cubic",
    bezier: CubicBezierControlPoints | tuple[float, float, float, float] | None = None,
) -> float:
    """Evaluate a strictly monotonic normalized easing function at t in [0.0, 1.0]."""
    t_val = _require_finite_float(t, "t")
    if t_val < 0.0 or t_val > 1.0:
        raise CameraMotionValidationError(f"Easing input t={t_val} must be in [0.0, 1.0]")
    if t_val <= 0.0:
        return 0.0
    if t_val >= 1.0:
        return 1.0

    if easing == "ease_in_out_cubic":
        if t_val < 0.5:
            return 4.0 * t_val * t_val * t_val
        tail = -2.0 * t_val + 2.0
        return 1.0 - (tail * tail * tail) / 2.0
    if easing == "ease_out_quint":
        inv = 1.0 - t_val
        return 1.0 - (inv * inv * inv * inv * inv)
    if easing == "cubic_bezier":
        if bezier is None:
            pts = (0.42, 0.0, 0.58, 1.0)
        elif isinstance(bezier, CubicBezierControlPoints):
            pts = bezier.as_tuple()
        elif isinstance(bezier, tuple) and len(bezier) == 4:
            pts = (
                _require_finite_float(bezier[0], "x1"),
                _require_finite_float(bezier[1], "y1"),
                _require_finite_float(bezier[2], "x2"),
                _require_finite_float(bezier[3], "y2"),
            )
        else:
            raise CameraMotionValidationError("bezier must be CubicBezierControlPoints or 4-tuple")
        return solve_cubic_bezier(t_val, pts[0], pts[1], pts[2], pts[3])

    raise CameraMotionValidationError(f"Unsupported easing curve: {easing}")


def _inscribed_max_crop(source_w: int, source_h: int, aspect_ratio: float) -> tuple[float, float]:
    src_w_f = float(source_w)
    src_h_f = float(source_h)
    max_w = min(src_w_f, src_h_f * aspect_ratio)
    max_h = max_w / aspect_ratio
    if max_h > src_h_f:
        max_h = src_h_f
        max_w = max_h * aspect_ratio
    while max_w > src_w_f:
        max_w = math.nextafter(max_w, 0.0)
        max_h = max_w / aspect_ratio
    while max_h > src_h_f:
        max_h = math.nextafter(max_h, 0.0)
        max_w = max_h * aspect_ratio
    return (max_w, max_h)


def _crop_dims_at_zoom(source_w: int, source_h: int, aspect_ratio: float, zoom: float) -> tuple[float, float]:
    max_w, _ = _inscribed_max_crop(source_w, source_h, aspect_ratio)
    src_w_f = float(source_w)
    src_h_f = float(source_h)
    crop_w = max_w / zoom
    crop_h = crop_w / aspect_ratio
    while crop_w > src_w_f:
        crop_w = math.nextafter(crop_w, 0.0)
        crop_h = crop_w / aspect_ratio
    while crop_h > src_h_f:
        crop_h = math.nextafter(crop_h, 0.0)
        crop_w = crop_h * aspect_ratio
    return (crop_w, crop_h)


def _clamp_box_in_source(
    desired_cx: float,
    desired_cy: float,
    crop_w: float,
    crop_h: float,
    source_w: int,
    source_h: int,
) -> tuple[float, float, float, float]:
    src_w_f = float(source_w)
    src_h_f = float(source_h)
    max_x0 = max(0.0, src_w_f - crop_w)
    while max_x0 > 0.0 and (max_x0 + crop_w) > src_w_f:
        max_x0 = math.nextafter(max_x0, 0.0)
    max_y0 = max(0.0, src_h_f - crop_h)
    while max_y0 > 0.0 and (max_y0 + crop_h) > src_h_f:
        max_y0 = math.nextafter(max_y0, 0.0)

    x0 = min(max(0.0, desired_cx - 0.5 * crop_w), max_x0)
    y0 = min(max(0.0, desired_cy - 0.5 * crop_h), max_y0)
    cx = x0 + 0.5 * crop_w
    cy = y0 + 0.5 * crop_h
    return (cx, cy, x0, y0)


def _preset_defaults(
    preset: CameraPreset,
    focal_point: tuple[float, float],
) -> tuple[float, float, tuple[float, float], tuple[float, float]]:
    fx, fy = focal_point
    if preset == "slow_push_in":
        return (1.00, 1.12, (0.5, 0.5), (fx, fy))
    if preset == "slow_pull_out":
        return (1.15, 1.00, (fx, fy), (0.5, 0.5))
    if preset == "pan_left_to_right":
        return (1.14, 1.14, (0.30, fy), (0.70, fy))
    if preset == "pan_right_to_left":
        return (1.14, 1.14, (0.70, fy), (0.30, fy))
    if preset == "diagonal_reveal":
        return (1.16, 1.04, (0.36, 0.36), (0.64, 0.64))
    if preset == "focal_point_lock":
        return (1.04, 1.16, (fx, fy), (fx, fy))
    raise CameraMotionValidationError(f"Unsupported camera preset: {preset}")


def _compute_plan_sha256(
    *,
    preset: CameraPreset,
    easing: EasingKind,
    bezier_points: tuple[float, float, float, float] | None,
    source_width: int,
    source_height: int,
    target_aspect: TargetAspect,
    output_width: int,
    output_height: int,
    fps: int,
    total_frames: int,
    start_zoom: float,
    end_zoom: float,
    focal_point: tuple[float, float],
    frames: Sequence[CameraKeyframe],
) -> str:
    canonical = {
        "preset": preset,
        "easing": easing,
        "bezier_points": [round(v, 8) for v in bezier_points] if bezier_points is not None else None,
        "source_width": source_width,
        "source_height": source_height,
        "target_aspect": target_aspect,
        "output_width": output_width,
        "output_height": output_height,
        "fps": fps,
        "total_frames": total_frames,
        "start_zoom": round(start_zoom, 8),
        "end_zoom": round(end_zoom, 8),
        "focal_point": [round(focal_point[0], 8), round(focal_point[1], 8)],
        "frames": [
            [
                kf.frame_index,
                round(kf.center_x, 6),
                round(kf.center_y, 6),
                round(kf.zoom, 6),
                round(kf.crop_x0, 6),
                round(kf.crop_y0, 6),
                round(kf.crop_w, 6),
                round(kf.crop_h, 6),
            ]
            for kf in frames
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def plan_camera_trajectory(
    *,
    source_width: int,
    source_height: int,
    target_aspect: TargetAspect = "9:16",
    fps: int = 30,
    total_frames: int = 90,
    preset: CameraPreset = "slow_push_in",
    easing: EasingKind = "ease_in_out_cubic",
    bezier_points: CubicBezierControlPoints | tuple[float, float, float, float] | None = None,
    start_zoom: float | None = None,
    end_zoom: float | None = None,
    focal_point: tuple[float, float] | None = None,
    max_px_per_sec: float = 1800.0,
) -> CameraTrajectoryPlan:
    """Solve a smooth, aspect-locked, bounds-clamped subpixel Ken Burns camera trajectory."""
    src_w = _require_strict_int(source_width, "source_width")
    src_h = _require_strict_int(source_height, "source_height")
    if src_w < MIN_SOURCE_DIMENSION or src_h < MIN_SOURCE_DIMENSION:
        raise CameraMotionValidationError(
            f"Source dimensions {src_w}x{src_h} must be at least {MIN_SOURCE_DIMENSION}x{MIN_SOURCE_DIMENSION}"
        )
    if (src_w * src_h) > MAX_SOURCE_PIXELS:
        raise CameraMotionValidationError(
            f"Source pixel count {src_w * src_h} exceeds decompression limit {MAX_SOURCE_PIXELS}"
        )

    if target_aspect not in _ASPECT_SPECS:
        raise CameraMotionValidationError(f"Unsupported target_aspect: {target_aspect}")
    aspect_ratio, (out_w, out_h) = _ASPECT_SPECS[target_aspect]

    fps_val = _require_strict_int(fps, "fps")
    if fps_val < MIN_FPS or fps_val > MAX_FPS:
        raise CameraMotionValidationError(f"fps={fps_val} must be between {MIN_FPS} and {MAX_FPS}")

    n_frames = _require_strict_int(total_frames, "total_frames")
    if n_frames < MIN_TOTAL_FRAMES or n_frames > MAX_TOTAL_FRAMES:
        raise CameraMotionValidationError(
            f"total_frames={n_frames} must be between {MIN_TOTAL_FRAMES} and {MAX_TOTAL_FRAMES}"
        )

    vel_cap = _require_finite_float(max_px_per_sec, "max_px_per_sec")
    if vel_cap <= 0.0:
        raise CameraMotionValidationError("max_px_per_sec must be strictly positive")

    if focal_point is None:
        norm_focal = (0.5, 0.38) if preset == "focal_point_lock" else (0.5, 0.5)
    else:
        if not isinstance(focal_point, tuple) or len(focal_point) != 2:
            raise CameraMotionValidationError("focal_point must be a (fx, fy) 2-tuple")
        fx = _require_finite_float(focal_point[0], "focal_point[0]")
        fy = _require_finite_float(focal_point[1], "focal_point[1]")
        if fx < 0.0 or fx > 1.0 or fy < 0.0 or fy > 1.0:
            raise CameraMotionValidationError("focal_point coordinates must be normalized in [0.0, 1.0]")
        norm_focal = (fx, fy)

    def_z0, def_z1, norm_start_c, norm_end_c = _preset_defaults(preset, norm_focal)
    z0 = def_z0 if start_zoom is None else _require_finite_float(start_zoom, "start_zoom")
    z1 = def_z1 if end_zoom is None else _require_finite_float(end_zoom, "end_zoom")
    if z0 < MIN_ZOOM or z0 > MAX_ZOOM or z1 < MIN_ZOOM or z1 > MAX_ZOOM:
        raise CameraMotionValidationError(f"Zoom bounds ({z0}, {z1}) must stay within [{MIN_ZOOM}, {MAX_ZOOM}]")

    resolved_bezier: tuple[float, float, float, float] | None = None
    if easing == "cubic_bezier":
        if bezier_points is None:
            resolved_bezier = (0.42, 0.0, 0.58, 1.0)
        elif isinstance(bezier_points, CubicBezierControlPoints):
            resolved_bezier = bezier_points.as_tuple()
        elif isinstance(bezier_points, tuple) and len(bezier_points) == 4:
            resolved_bezier = CubicBezierControlPoints(
                x1=bezier_points[0],
                y1=bezier_points[1],
                x2=bezier_points[2],
                y2=bezier_points[3],
            ).as_tuple()
        else:
            raise CameraMotionValidationError("bezier_points must be CubicBezierControlPoints or 4-tuple")
    elif bezier_points is not None:
        raise CameraMotionValidationError("bezier_points is only valid when easing='cubic_bezier'")

    # Smooth endpoint projection: project start and end focal centers into their respective
    # safe rectangles. Because crop_w(u) = max_crop_w / zoom(u) is convex on zoom >= 1,
    # interpolating between projected safe endpoints stays smoothly inside the safe box at
    # every intermediate frame without mid-move wall-collision kinks.
    w_start, h_start = _crop_dims_at_zoom(src_w, src_h, aspect_ratio, z0)
    w_end, h_end = _crop_dims_at_zoom(src_w, src_h, aspect_ratio, z1)
    cx_start, cy_start, _, _ = _clamp_box_in_source(
        norm_start_c[0] * src_w,
        norm_start_c[1] * src_h,
        w_start,
        h_start,
        src_w,
        src_h,
    )
    cx_end, cy_end, _, _ = _clamp_box_in_source(
        norm_end_c[0] * src_w,
        norm_end_c[1] * src_h,
        w_end,
        h_end,
        src_w,
        src_h,
    )

    keyframes: list[CameraKeyframe] = []
    peak_vel = 0.0
    denom = float(n_frames - 1)

    for idx in range(n_frames):
        prog_t = float(idx) / denom
        eased_u = evaluate_easing(prog_t, easing, bezier=resolved_bezier)
        zoom_i = z0 + eased_u * (z1 - z0)
        crop_w_i, crop_h_i = _crop_dims_at_zoom(src_w, src_h, aspect_ratio, zoom_i)
        raw_cx = cx_start + eased_u * (cx_end - cx_start)
        raw_cy = cy_start + eased_u * (cy_end - cy_start)
        clamped_cx, clamped_cy, x0_i, y0_i = _clamp_box_in_source(
            raw_cx,
            raw_cy,
            crop_w_i,
            crop_h_i,
            src_w,
            src_h,
        )

        if idx == 0:
            inst_vel = 0.0
        else:
            prev = keyframes[-1]
            step_px = math.hypot(clamped_cx - prev.center_x, clamped_cy - prev.center_y)
            inst_vel = step_px * float(fps_val)
            if inst_vel > vel_cap + 1e-9:
                raise CameraMotionValidationError(
                    f"Camera pan velocity {inst_vel:.2f} px/s at frame {idx} exceeds max_px_per_sec={vel_cap:.2f}"
                )
            if inst_vel > peak_vel:
                peak_vel = inst_vel

        keyframes.append(
            CameraKeyframe(
                frame_index=idx,
                progress_t=prog_t,
                eased_u=eased_u,
                center_x=clamped_cx,
                center_y=clamped_cy,
                zoom=zoom_i,
                crop_x0=x0_i,
                crop_y0=y0_i,
                crop_w=crop_w_i,
                crop_h=crop_h_i,
                velocity_px_per_sec=inst_vel,
            )
        )

    plan_digest = _compute_plan_sha256(
        preset=preset,
        easing=easing,
        bezier_points=resolved_bezier,
        source_width=src_w,
        source_height=src_h,
        target_aspect=target_aspect,
        output_width=out_w,
        output_height=out_h,
        fps=fps_val,
        total_frames=n_frames,
        start_zoom=z0,
        end_zoom=z1,
        focal_point=norm_focal,
        frames=keyframes,
    )

    return CameraTrajectoryPlan(
        preset=preset,
        easing=easing,
        bezier_points=resolved_bezier,
        source_width=src_w,
        source_height=src_h,
        target_aspect=target_aspect,
        target_aspect_ratio=aspect_ratio,
        output_width=out_w,
        output_height=out_h,
        fps=fps_val,
        total_frames=n_frames,
        start_zoom=z0,
        end_zoom=z1,
        focal_point=norm_focal,
        max_px_per_sec=vel_cap,
        peak_px_per_sec=peak_vel,
        frames=tuple(keyframes),
        plan_sha256=plan_digest,
    )


def load_source_image_safe(image_path: Path | str) -> Image.Image:
    """Open an image file with O_NOFOLLOW symlink rejection and decompression-bomb pixel validation."""
    resolved = _assert_no_symlink_chain(Path(image_path))
    if not resolved.is_file():
        raise CameraMotionValidationError(f"Image file does not exist: {resolved}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(resolved), flags)
    except OSError as exc:
        raise CameraMotionValidationError(f"Unable to open image safely: {resolved}") from exc

    try:
        with os.fdopen(fd, "rb") as handle, Image.open(handle) as opened:
            w, h = opened.size
            if w < MIN_SOURCE_DIMENSION or h < MIN_SOURCE_DIMENSION or (w * h) > MAX_SOURCE_PIXELS:
                raise CameraMotionValidationError(f"Unsafe image dimensions {w}x{h}")
            return opened.copy()
    except CameraMotionValidationError:
        raise
    except Exception as exc:
        raise CameraMotionValidationError(f"Invalid image file: {resolved.name}") from exc


def _validate_output_size(output_size: tuple[int, int], expected_aspect: float) -> tuple[int, int]:
    if not isinstance(output_size, tuple) or len(output_size) != 2:
        raise CameraMotionValidationError("output_size must be an (output_width, output_height) tuple")
    out_w = _require_strict_int(output_size[0], "output_size[0]")
    out_h = _require_strict_int(output_size[1], "output_size[1]")
    if out_w < 32 or out_h < 32 or (out_w * out_h) > MAX_SOURCE_PIXELS:
        raise CameraMotionValidationError(f"Invalid output_size {out_w}x{out_h}")
    if abs((float(out_w) / float(out_h)) - expected_aspect) > 2e-3:
        raise CameraMotionValidationError(
            f"output_size {out_w}x{out_h} aspect does not match keyframe crop aspect {expected_aspect:.6f}"
        )
    return (out_w, out_h)


def render_ken_burns_frame(
    source_image: Image.Image,
    keyframe: CameraKeyframe,
    *,
    output_size: tuple[int, int] = (1080, 1920),
) -> Image.Image:
    """Render a jitter-free frame using floating-point subpixel PIL EXTENT bicubic resampling."""
    if not isinstance(source_image, Image.Image):
        raise CameraMotionValidationError("source_image must be a PIL.Image.Image")
    src_w, src_h = source_image.size
    if src_w < MIN_SOURCE_DIMENSION or src_h < MIN_SOURCE_DIMENSION or (src_w * src_h) > MAX_SOURCE_PIXELS:
        raise CameraMotionValidationError(f"Invalid source_image dimensions {src_w}x{src_h}")

    if keyframe.crop_w <= 0.0 or keyframe.crop_h <= 0.0:
        raise CameraMotionValidationError("Keyframe crop dimensions must be positive")
    x0 = keyframe.crop_x0
    y0 = keyframe.crop_y0
    x1 = x0 + keyframe.crop_w
    y1 = y0 + keyframe.crop_h
    if x0 < -1e-9 or y0 < -1e-9 or x1 > float(src_w) + 1e-9 or y1 > float(src_h) + 1e-9:
        raise CameraMotionValidationError("Keyframe crop box exceeds source_image bounds")

    out_w, out_h = _validate_output_size(output_size, keyframe.crop_w / keyframe.crop_h)
    work_img = source_image if source_image.mode in ("RGB", "RGBA") else source_image.convert("RGB")
    extent = (
        min(float(src_w), max(0.0, x0)),
        min(float(src_h), max(0.0, y0)),
        min(float(src_w), max(0.0, x1)),
        min(float(src_h), max(0.0, y1)),
    )
    return work_img.transform(
        (out_w, out_h),
        Image.Transform.EXTENT,
        extent,
        resample=Image.Resampling.BICUBIC,
    )


def render_parallax_layers_frame(
    layers: Sequence[ParallaxLayer],
    keyframe: CameraKeyframe,
    *,
    output_size: tuple[int, int] = (1080, 1920),
    base_background_motion: float = 0.20,
) -> Image.Image:
    """Composite 2..4 depth-ordered RGBA planes with depth-scaled subpixel parallax and clamped background."""
    if len(layers) < 2 or len(layers) > 4:
        raise CameraMotionValidationError(f"Parallax compositor requires 2 to 4 layers, got {len(layers)}")

    bg_scale = _require_finite_float(base_background_motion, "base_background_motion")
    if bg_scale < 0.0 or bg_scale > 0.6:
        raise CameraMotionValidationError("base_background_motion must be within [0.0, 0.6]")

    if keyframe.crop_w <= 0.0 or keyframe.crop_h <= 0.0:
        raise CameraMotionValidationError("Keyframe crop dimensions must be positive")
    target_aspect = keyframe.crop_w / keyframe.crop_h
    out_w, out_h = _validate_output_size(output_size, target_aspect)

    ordered = [layer for _, layer in sorted(enumerate(layers), key=lambda pair: (pair[1].depth_z, pair[0]))]
    base_w, base_h = ordered[0].image.size
    for plane in ordered[1:]:
        if plane.image.size != (base_w, base_h):
            raise CameraMotionValidationError(
                f"Layer {plane.layer_id} size {plane.image.size} does not match background {(base_w, base_h)}"
            )

    bg_rgba = ordered[0].image.convert("RGBA")
    if bg_rgba.getchannel("A").getextrema()[0] < 255 or ordered[0].opacity < 1.0:
        raise CameraMotionValidationError("Background parallax layer must be fully opaque to prevent seam gaps")

    ref_cx = 0.5 * float(base_w)
    ref_cy = 0.5 * float(base_h)
    delta_cx = keyframe.center_x - ref_cx
    delta_cy = keyframe.center_y - ref_cy
    delta_zoom = max(0.0, keyframe.zoom - 1.0)

    canvas: Image.Image | None = None
    for idx, plane in enumerate(ordered):
        rgba_plane = bg_rgba if idx == 0 else plane.image.convert("RGBA")
        motion_weight = bg_scale + (1.0 - bg_scale) * plane.depth_z
        plane_zoom = max(1.0, 1.0 + motion_weight * delta_zoom)
        crop_w_p, crop_h_p = _crop_dims_at_zoom(base_w, base_h, target_aspect, plane_zoom)
        desired_cx = ref_cx + motion_weight * delta_cx
        desired_cy = ref_cy + motion_weight * delta_cy
        _, _, x0_p, y0_p = _clamp_box_in_source(
            desired_cx,
            desired_cy,
            crop_w_p,
            crop_h_p,
            base_w,
            base_h,
        )
        extent = (x0_p, y0_p, x0_p + crop_w_p, y0_p + crop_h_p)
        warped = rgba_plane.transform(
            (out_w, out_h),
            Image.Transform.EXTENT,
            extent,
            resample=Image.Resampling.BICUBIC,
        )
        if plane.opacity < 1.0:
            r_ch, g_ch, b_ch, a_ch = warped.split()
            scaled_a = a_ch.point(lambda px, alpha=plane.opacity: int(round(px * alpha)))
            warped = Image.merge("RGBA", (r_ch, g_ch, b_ch, scaled_a))

        if canvas is None:
            canvas = warped
        else:
            canvas = Image.alpha_composite(canvas, warped)

    assert canvas is not None
    return canvas


def _ffmpeg_u_expression(plan: CameraTrajectoryPlan) -> str:
    p_expr = f"(on/{plan.total_frames}.0)"
    if plan.easing == "ease_out_quint":
        inv = f"(1.0-{p_expr})"
        return f"(1.0-{inv}*{inv}*{inv}*{inv}*{inv})"
    # Smooth C1 cubic Hermite progression with zero commas for cross-version libavfilter safety
    return f"(3.0*{p_expr}*{p_expr}-2.0*{p_expr}*{p_expr}*{p_expr})"


def build_jitter_free_zoompan_args(
    plan: CameraTrajectoryPlan,
    *,
    oversample_factor: int = 2,
    pixel_format: str = "yuv420p",
    extra_vf_label: str | None = None,
    verify_with_ffmpeg: bool = True,
) -> list[str]:
    """Build injection-safe list-argv ffmpeg -vf args with scale=trunc(iw*2):-2 oversampling."""
    factor = _require_strict_int(oversample_factor, "oversample_factor")
    if factor not in (2, 3, 4):
        raise CameraMotionValidationError("oversample_factor must be 2, 3, or 4")

    if not isinstance(pixel_format, str) or any(ch in _BANNED_SHELL_CHARS for ch in pixel_format):
        raise CameraMotionValidationError("Unsafe characters in pixel_format")
    if pixel_format not in _ALLOWED_PIXEL_FORMATS:
        raise CameraMotionValidationError(f"Unsupported pixel_format: {pixel_format}")

    if extra_vf_label is not None:
        if not isinstance(extra_vf_label, str) or any(ch in _BANNED_SHELL_CHARS for ch in extra_vf_label):
            raise CameraMotionValidationError("Unsafe characters in extra_vf_label")
        if extra_vf_label not in _ALLOWED_EXTRA_VF_LABELS:
            raise CameraMotionValidationError(f"Disallowed extra_vf_label: {extra_vf_label}")

    if len(plan.frames) < 2:
        raise CameraMotionValidationError("CameraTrajectoryPlan must contain at least 2 frames")

    first = plan.frames[0]
    last = plan.frames[-1]
    u_expr = _ffmpeg_u_expression(plan)

    dz = last.zoom - first.zoom
    cx0_norm = first.center_x / float(plan.source_width)
    dcx_norm = (last.center_x - first.center_x) / float(plan.source_width)
    cy0_norm = first.center_y / float(plan.source_height)
    dcy_norm = (last.center_y - first.center_y) / float(plan.source_height)

    z_expr = f"{first.zoom:.6f}+({dz:.6f})*{u_expr}"
    x_expr = f"({cx0_norm:.6f}+({dcx_norm:.6f})*{u_expr})*iw-(iw/zoom/2.0)"
    y_expr = f"({cy0_norm:.6f}+({dcy_norm:.6f})*{u_expr})*ih-(ih/zoom/2.0)"

    stages = [
        f"scale=trunc(iw*{factor}):-2",
        (
            f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
            f":d={plan.total_frames}:s={plan.output_width}x{plan.output_height}:fps={plan.fps}"
        ),
        f"format={pixel_format}",
    ]
    if extra_vf_label is not None:
        stages.append(extra_vf_label)

    vf_chain = ",".join(stages)
    if any(ch in _BANNED_SHELL_CHARS for ch in vf_chain):
        raise CameraMotionValidationError("Generated filtergraph failed metacharacter check")

    if verify_with_ffmpeg:
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin is not None and os.path.isabs(ffmpeg_bin):
            probe_stages = [
                f"scale=trunc(iw*{factor}):-2",
                f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={plan.total_frames}:s=160x90:fps={plan.fps}",
                f"format={pixel_format}",
            ]
            if extra_vf_label is not None:
                probe_stages.append(extra_vf_label)
            probe_cmd = [
                ffmpeg_bin,
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=80x80:d=0.05:r={plan.fps}",
                "-vf",
                ",".join(probe_stages),
                "-frames:v",
                "1",
                "-f",
                "null",
                "-",
            ]
            proc = subprocess.run(  # noqa: S603
                probe_cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=8.0,
            )
            if proc.returncode != 0:
                raise CameraMotionValidationError(f"ffmpeg filtergraph verification failed: {proc.stderr.strip()}")

    return ["-vf", vf_chain]


def _receipt_canonical_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    scene_id: str,
    plan_sha256: str,
    preset: CameraPreset,
    easing: EasingKind,
    target_aspect: TargetAspect,
    fps: int,
    total_frames: int,
    output_width: int,
    output_height: int,
    peak_px_per_sec: float,
    zoompan_vf: str,
    key_id: str,
    created_at_unix: int,
) -> bytes:
    payload = {
        "created_at_unix": created_at_unix,
        "easing": easing,
        "fps": fps,
        "key_id": key_id,
        "output_height": output_height,
        "output_width": output_width,
        "peak_px_per_sec": round(peak_px_per_sec, 6),
        "plan_sha256": plan_sha256,
        "preset": preset,
        "receipt_id": receipt_id,
        "scene_id": scene_id,
        "target_aspect": target_aspect,
        "tenant_id": tenant_id,
        "total_frames": total_frames,
        "zoompan_vf": zoompan_vf,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_camera_motion_receipt(
    *,
    receipt_id: str,
    tenant_id: str,
    scene_id: str,
    plan: CameraTrajectoryPlan,
    zoompan_vf: str,
    signing_key: bytes | str,
    key_id: str = "cam-key-v1",
    created_at_unix: int | None = None,
) -> CameraMotionReceipt:
    """Create an HMAC-SHA256 signed receipt over a verified CameraTrajectoryPlan."""
    key_bytes = _normalize_signing_key(signing_key)
    clean_tenant = _validate_identifier(tenant_id, "tenant_id")
    clean_scene = _validate_identifier(scene_id, "scene_id")
    clean_receipt = _validate_identifier(receipt_id, "receipt_id")
    clean_key_id = _validate_identifier(key_id, "key_id")
    ts = int(time.time()) if created_at_unix is None else _require_strict_int(created_at_unix, "created_at_unix")

    msg = _receipt_canonical_bytes(
        receipt_id=clean_receipt,
        tenant_id=clean_tenant,
        scene_id=clean_scene,
        plan_sha256=plan.plan_sha256,
        preset=plan.preset,
        easing=plan.easing,
        target_aspect=plan.target_aspect,
        fps=plan.fps,
        total_frames=plan.total_frames,
        output_width=plan.output_width,
        output_height=plan.output_height,
        peak_px_per_sec=plan.peak_px_per_sec,
        zoompan_vf=zoompan_vf,
        key_id=clean_key_id,
        created_at_unix=ts,
    )
    digest = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return CameraMotionReceipt(
        receipt_id=clean_receipt,
        tenant_id=clean_tenant,
        scene_id=clean_scene,
        plan_sha256=plan.plan_sha256,
        preset=plan.preset,
        easing=plan.easing,
        target_aspect=plan.target_aspect,
        fps=plan.fps,
        total_frames=plan.total_frames,
        output_width=plan.output_width,
        output_height=plan.output_height,
        peak_px_per_sec=round(plan.peak_px_per_sec, 6),
        zoompan_vf=zoompan_vf,
        key_id=clean_key_id,
        created_at_unix=ts,
        signature_hex=digest,
    )


def verify_camera_motion_receipt(receipt: CameraMotionReceipt, *, signing_key: bytes | str) -> bool:
    """Verify an HMAC-SHA256 CameraMotionReceipt in constant time; raise 422 on tamper."""
    key_bytes = _normalize_signing_key(signing_key)
    msg = _receipt_canonical_bytes(
        receipt_id=receipt.receipt_id,
        tenant_id=receipt.tenant_id,
        scene_id=receipt.scene_id,
        plan_sha256=receipt.plan_sha256,
        preset=receipt.preset,
        easing=receipt.easing,
        target_aspect=receipt.target_aspect,
        fps=receipt.fps,
        total_frames=receipt.total_frames,
        output_width=receipt.output_width,
        output_height=receipt.output_height,
        peak_px_per_sec=receipt.peak_px_per_sec,
        zoompan_vf=receipt.zoompan_vf,
        key_id=receipt.key_id,
        created_at_unix=receipt.created_at_unix,
    )
    expected = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise CameraMotionValidationError("CameraMotionReceipt HMAC signature verification failed")
    return True


class CameraMotionStore:
    """SQLite WAL store for deterministic tenant scene camera plans and HMAC-SHA256 receipts."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        signing_key: bytes | str,
        key_id: str = "cam-key-v1",
    ) -> None:
        self._db_path = _assert_no_symlink_chain(Path(db_path), check_sqlite_sidecars=True)
        self._signing_key = _normalize_signing_key(signing_key)
        self._key_id = _validate_identifier(key_id, "key_id")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def __repr__(self) -> str:
        return f"CameraMotionStore(db_path={str(self._db_path)!r}, key_id={self._key_id!r}, signing_key='[REDACTED]')"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_no_symlink_chain(self._db_path, check_sqlite_sidecars=True)
        conn = sqlite3.connect(os.fspath(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS camera_motion_plans (
                    tenant_id TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    receipt_id TEXT NOT NULL,
                    plan_sha256 TEXT NOT NULL,
                    preset TEXT NOT NULL,
                    easing TEXT NOT NULL,
                    target_aspect TEXT NOT NULL,
                    fps INTEGER NOT NULL,
                    total_frames INTEGER NOT NULL,
                    output_width INTEGER NOT NULL,
                    output_height INTEGER NOT NULL,
                    peak_px_per_sec REAL NOT NULL,
                    zoompan_vf TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    created_at_unix INTEGER NOT NULL,
                    signature_hex TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, scene_id),
                    UNIQUE (tenant_id, idempotency_key)
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def pragmas_snapshot(self) -> dict[str, int | str]:
        conn = self._connect()
        try:
            journal = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            busy = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            return {"journal_mode": journal, "busy_timeout": busy, "foreign_keys": fk}
        finally:
            conn.close()

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> CameraMotionReceipt:
        return CameraMotionReceipt(
            receipt_id=str(row["receipt_id"]),
            tenant_id=str(row["tenant_id"]),
            scene_id=str(row["scene_id"]),
            plan_sha256=str(row["plan_sha256"]),
            preset=row["preset"],
            easing=row["easing"],
            target_aspect=row["target_aspect"],
            fps=int(row["fps"]),
            total_frames=int(row["total_frames"]),
            output_width=int(row["output_width"]),
            output_height=int(row["output_height"]),
            peak_px_per_sec=float(row["peak_px_per_sec"]),
            zoompan_vf=str(row["zoompan_vf"]),
            key_id=str(row["key_id"]),
            created_at_unix=int(row["created_at_unix"]),
            signature_hex=str(row["signature_hex"]),
        )

    def save_scene_plan(
        self,
        *,
        tenant_id: str,
        scene_id: str,
        plan: CameraTrajectoryPlan,
        idempotency_key: str,
        created_at_unix: int | None = None,
    ) -> tuple[CameraMotionReceipt, bool]:
        """Persist a tenant scene camera plan idempotently; return (receipt, replayed)."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_scene = _validate_identifier(scene_id, "scene_id")
        clean_idem = _validate_identifier(idempotency_key, "idempotency_key")

        vf_args = build_jitter_free_zoompan_args(plan, verify_with_ffmpeg=False)
        zoompan_vf = vf_args[1]
        receipt_id = f"camrcpt_{uuid.uuid4().hex[:20]}"
        receipt = sign_camera_motion_receipt(
            receipt_id=receipt_id,
            tenant_id=clean_tenant,
            scene_id=clean_scene,
            plan=plan,
            zoompan_vf=zoompan_vf,
            signing_key=self._signing_key,
            key_id=self._key_id,
            created_at_unix=created_at_unix,
        )
        plan_json = plan.model_dump_json()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing_scene = conn.execute(
                "SELECT * FROM camera_motion_plans WHERE tenant_id = ? AND scene_id = ?;",
                (clean_tenant, clean_scene),
            ).fetchone()
            if existing_scene is not None:
                if (
                    str(existing_scene["idempotency_key"]) == clean_idem
                    and str(existing_scene["plan_sha256"]) == plan.plan_sha256
                ):
                    stored_receipt = self._row_to_receipt(existing_scene)
                    verify_camera_motion_receipt(stored_receipt, signing_key=self._signing_key)
                    conn.execute("COMMIT;")
                    return (stored_receipt, True)
                conn.execute("ROLLBACK;")
                raise CameraMotionConflictError(
                    f"Conflicting camera motion plan already exists for scene {clean_scene}"
                )

            existing_idem = conn.execute(
                "SELECT * FROM camera_motion_plans WHERE tenant_id = ? AND idempotency_key = ?;",
                (clean_tenant, clean_idem),
            ).fetchone()
            if existing_idem is not None:
                conn.execute("ROLLBACK;")
                raise CameraMotionConflictError(f"idempotency_key {clean_idem} already bound to another scene")

            conn.execute(
                """
                INSERT INTO camera_motion_plans (
                    tenant_id, scene_id, idempotency_key, receipt_id, plan_sha256,
                    preset, easing, target_aspect, fps, total_frames,
                    output_width, output_height, peak_px_per_sec, zoompan_vf,
                    plan_json, key_id, created_at_unix, signature_hex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    clean_tenant,
                    clean_scene,
                    clean_idem,
                    receipt.receipt_id,
                    receipt.plan_sha256,
                    receipt.preset,
                    receipt.easing,
                    receipt.target_aspect,
                    receipt.fps,
                    receipt.total_frames,
                    receipt.output_width,
                    receipt.output_height,
                    receipt.peak_px_per_sec,
                    receipt.zoompan_vf,
                    plan_json,
                    receipt.key_id,
                    receipt.created_at_unix,
                    receipt.signature_hex,
                ),
            )
            conn.execute("COMMIT;")
            return (receipt, False)
        except CameraMotionError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise CameraMotionError(f"Database failure saving camera plan: {exc}") from exc
        finally:
            conn.close()

    def get_scene_plan(
        self,
        *,
        tenant_id: str,
        scene_id: str,
    ) -> tuple[CameraTrajectoryPlan, CameraMotionReceipt]:
        """Load and verify a tenant-isolated camera plan and its HMAC receipt."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_scene = _validate_identifier(scene_id, "scene_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM camera_motion_plans WHERE tenant_id = ? AND scene_id = ?;",
                (clean_tenant, clean_scene),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise CameraMotionNotFoundError(f"No camera plan found for scene {clean_scene}")

        receipt = self._row_to_receipt(row)
        verify_camera_motion_receipt(receipt, signing_key=self._signing_key)

        try:
            loaded_plan = CameraTrajectoryPlan.model_validate_json(str(row["plan_json"]))
        except Exception as exc:
            raise CameraMotionValidationError("Stored camera plan JSON failed schema validation") from exc

        recomputed_sha = _compute_plan_sha256(
            preset=loaded_plan.preset,
            easing=loaded_plan.easing,
            bezier_points=loaded_plan.bezier_points,
            source_width=loaded_plan.source_width,
            source_height=loaded_plan.source_height,
            target_aspect=loaded_plan.target_aspect,
            output_width=loaded_plan.output_width,
            output_height=loaded_plan.output_height,
            fps=loaded_plan.fps,
            total_frames=loaded_plan.total_frames,
            start_zoom=loaded_plan.start_zoom,
            end_zoom=loaded_plan.end_zoom,
            focal_point=loaded_plan.focal_point,
            frames=loaded_plan.frames,
        )
        if recomputed_sha != receipt.plan_sha256 or loaded_plan.plan_sha256 != receipt.plan_sha256:
            raise CameraMotionValidationError("Stored camera plan hash mismatch detected")
        if abs(round(loaded_plan.peak_px_per_sec, 6) - receipt.peak_px_per_sec) > 1e-6:
            raise CameraMotionValidationError("Stored camera plan peak velocity mismatch detected")

        return (loaded_plan, receipt)

    def list_tenant_receipts(self, *, tenant_id: str) -> list[CameraMotionReceipt]:
        """Return verified receipts strictly scoped to tenant_id."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM camera_motion_plans WHERE tenant_id = ? ORDER BY created_at_unix ASC, scene_id ASC;",
                (clean_tenant,),
            ).fetchall()
        finally:
            conn.close()

        receipts: list[CameraMotionReceipt] = []
        for row in rows:
            rcpt = self._row_to_receipt(row)
            verify_camera_motion_receipt(rcpt, signing_key=self._signing_key)
            receipts.append(rcpt)
        return receipts
