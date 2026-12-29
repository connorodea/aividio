"""Pure-PIL storyboard visual continuity auditor, CIE L*a*b* style drift guard, and prompt verifier.

Pure Python 3.13 standard library (`hashlib`, `hmac`, `io`, `json`, `math`, `os`, `re`,
`sqlite3`, `stat`, `sys`, `uuid`) + Pydantic v2 + Pillow (`PIL.Image`) ONLY:

1. ``compute_frame_dhash64``, ``hamming_distance64``, ``detect_duplicate_scene_frames``:
   opens scene keyframes safely (``O_NOFOLLOW`` symlink rejection + bounded pixel ceiling
   decompression-bomb guard), resizes ``9x8`` grayscale via ``PIL.Image.Resampling.BILINEAR``,
   computes a horizontal-gradient ``64``-bit perceptual ``dHash``, and flags accidentally
   recycled scene renders while honoring ``intentional_callback`` and ``loop_seam_pair``.
2. ``audit_visual_style_continuity``: converts downsampled ``PIL`` RGB pixels through
   exact sRGB companding -> CIE D65 XYZ -> CIE ``L*a*b*`` (``DeltaE_76``), measures
   adherence to a ``ChannelStylePalette``, verifies uniform aspect ratios across scenes,
   and flags jarring adjacent ``hard_cut`` luminance jumps (``delta_l_star > 55.0``).
3. ``verify_entity_prompt_continuity`` & ``derive_entity_seed``: checks recurring
   character/prop ``EntityRegistry`` anchor tokens, global style prefix, negative-prompt
   hygiene, and deterministic positive ``31``-bit provider seeds.
4. ``evaluate_storyboard_continuity``, ``verify_continuity_receipt``, and
   ``StoryboardContinuityStore``: composite scoring + HMAC-SHA256 signed receipts stored
   in SQLite WAL with ``404`` tenant isolation and ``422`` tamper rejection.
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
import stat
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

__all__ = [
    "ChannelStylePalette",
    "DuplicateSceneFinding",
    "EntityAnchorSpec",
    "EntityRegistry",
    "FlashJumpFinding",
    "PromptAnchorViolation",
    "PromptContinuityResult",
    "SceneFrameInput",
    "ScenePromptSpec",
    "SceneStyleMetrics",
    "StoryboardContinuityError",
    "StoryboardContinuityNotFoundError",
    "StoryboardContinuityReceipt",
    "StoryboardContinuityStore",
    "StoryboardContinuityValidationError",
    "TransitionKind",
    "VisualStyleAuditResult",
    "audit_visual_style_continuity",
    "compute_frame_dhash64",
    "delta_e_76",
    "derive_entity_seed",
    "detect_duplicate_scene_frames",
    "evaluate_storyboard_continuity",
    "hamming_distance64",
    "srgb_to_cie_lab",
    "verify_continuity_receipt",
    "verify_entity_prompt_continuity",
]

TransitionKind = Literal["hard_cut", "crossfade", "dip_to_black", "whip_pan"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_MAX_UINT64 = (1 << 64) - 1
_DEFAULT_MAX_PIXELS = 36_000_000
_MIN_SIGNING_SECRET_BYTES = 16

# CIE D65 2-degree standard observer white point
_D65_XN = 0.95047
_D65_YN = 1.00000
_D65_ZN = 1.08883
_LAB_EPSILON = (6.0 / 29.0) ** 3
_LAB_KAPPA = 1.0 / (3.0 * ((6.0 / 29.0) ** 2))


class StoryboardContinuityError(Exception):
    """Base error for storyboard visual continuity auditing."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class StoryboardContinuityValidationError(StoryboardContinuityError, ValueError):
    """Raised with HTTP 422 semantics on invalid images, palettes, prompts, or tampered receipts."""

    status_code: int = 422


class StoryboardContinuityNotFoundError(StoryboardContinuityError, LookupError):
    """Raised with HTTP 404 semantics on missing or cross-tenant continuity receipts."""

    status_code: int = 404


def _validate_safe_id(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise StoryboardContinuityValidationError(f"Invalid {field_name}: {value!r}")
    return cleaned


def _validate_signing_secret(secret: str | bytes) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if len(raw) < _MIN_SIGNING_SECRET_BYTES:
        raise StoryboardContinuityValidationError(f"signing_secret must be at least {_MIN_SIGNING_SECRET_BYTES} bytes.")
    return raw


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    """Allow standard Darwin root symlinks (/var -> private/var) for OS temp dirs."""
    if sys.platform != "darwin" or candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path, *, label: str) -> Path:
    raw_path = Path(path)
    if not str(raw_path).strip():
        raise StoryboardContinuityValidationError(f"{label} must not be empty.")
    expanded = raw_path.expanduser()
    probe = expanded if expanded.is_absolute() else Path.cwd() / expanded
    parts = probe.parts
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink() and not _is_macos_private_root_symlink(cur):
            raise StoryboardContinuityValidationError(f"Symlink path rejected for {label}: {cur}")
    return probe


def _open_regular_file_bytes(
    path: Path | str,
    *,
    label: str,
    max_bytes: int = 64 * 1024 * 1024,
) -> bytes:
    checked = _reject_symlink_chain(Path(path), label=label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(checked), flags)
    except OSError as exc:
        raise StoryboardContinuityValidationError(f"Cannot safely open {label} at {checked}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoryboardContinuityValidationError(f"{label} must be a regular file: {checked}")
        if st.st_size <= 0:
            raise StoryboardContinuityValidationError(f"{label} is empty: {checked}")
        if st.st_size > max_bytes:
            raise StoryboardContinuityValidationError(f"{label} exceeds {max_bytes} byte limit: {checked}")
        chunks: list[bytes] = []
        remaining = st.st_size
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _load_pil_image(
    path: Path | str,
    *,
    label: str = "image_path",
    max_pixels: int = _DEFAULT_MAX_PIXELS,
) -> Image.Image:
    if isinstance(max_pixels, bool) or max_pixels < 64 or max_pixels > 100_000_000:
        raise StoryboardContinuityValidationError("max_pixels must be within [64, 100000000].")
    raw = _open_regular_file_bytes(path, label=label)
    try:
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                raise StoryboardContinuityValidationError(f"Invalid image dimensions {w}x{h}.")
            if w * h > max_pixels:
                raise StoryboardContinuityValidationError(f"Image pixel count {w * h} exceeds max_pixels={max_pixels}.")
            return img.convert("RGB")
    except StoryboardContinuityValidationError:
        raise
    except (
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise StoryboardContinuityValidationError(f"Invalid image for {label}: {exc}") from exc


def _parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip()
    if not _HEX_COLOR_RE.match(cleaned):
        raise ValueError(f"Invalid #RRGGBB hex color: {hex_color!r}")
    return int(cleaned[1:3], 16), int(cleaned[3:5], 16), int(cleaned[5:7], 16)


def srgb_to_cie_lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Convert 8-bit sRGB (0..255) to CIE 1976 L*a*b* (D65 2-degree observer)."""
    for ch in (r, g, b):
        if isinstance(ch, bool) or not (0 <= ch <= 255):
            raise StoryboardContinuityValidationError("sRGB channels must be integers in 0..255.")

    def _lin(val: int) -> float:
        c = val / 255.0
        return c / 12.92 if c <= 0.04045 else math.pow((c + 0.055) / 1.055, 2.4)

    rl = _lin(r)
    gl = _lin(g)
    bl = _lin(b)

    x = (0.4124564 * rl + 0.3575761 * gl + 0.1804375 * bl) / _D65_XN
    y = (0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl) / _D65_YN
    z = (0.0193339 * rl + 0.1191920 * gl + 0.9503041 * bl) / _D65_ZN

    def _f(t: float) -> float:
        return math.pow(t, 1.0 / 3.0) if t > _LAB_EPSILON else (_LAB_KAPPA * t + 4.0 / 29.0)

    fx = _f(x)
    fy = _f(y)
    fz = _f(z)

    l_star = 116.0 * fy - 16.0
    a_star = 500.0 * (fx - fy)
    b_star = 200.0 * (fy - fz)
    return l_star, a_star, b_star


def delta_e_76(lab_a: tuple[float, float, float], lab_b: tuple[float, float, float]) -> float:
    """Compute CIE76 perceptual color distance DeltaE*ab."""
    dl = lab_a[0] - lab_b[0]
    da = lab_a[1] - lab_b[1]
    db = lab_a[2] - lab_b[2]
    return math.sqrt(dl * dl + da * da + db * db)


class SceneFrameInput(BaseModel):
    """Keyframe image and editorial transition metadata for one storyboard scene."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str
    image_path: Path
    transition_kind: TransitionKind = "hard_cut"
    intentional_callback: bool = False

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise StoryboardContinuityValidationError(str(exc)) from exc

    @field_validator("scene_id")
    @classmethod
    def _check_scene_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid scene_id: {value!r}")
        return value.strip()


class DuplicateSceneFinding(BaseModel):
    """Pair of storyboard scenes flagged as near-identical / accidentally recycled."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_a_id: str
    scene_b_id: str
    hamming_distance: int
    dhash_a_hex: str
    dhash_b_hex: str


class ChannelStylePalette(BaseModel):
    """Target brand color palette in #RRGGBB hex notation with CIE L*a*b* tolerance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    palette_id: str
    hex_colors: tuple[str, ...]
    max_palette_delta_e: float = Field(default=28.0)
    min_scene_adherence_pct: float = Field(default=50.0)

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise StoryboardContinuityValidationError(str(exc)) from exc

    @field_validator("palette_id")
    @classmethod
    def _check_palette_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid palette_id: {value!r}")
        return value.strip()

    @model_validator(mode="after")
    def _validate_palette(self) -> ChannelStylePalette:
        if not (1 <= len(self.hex_colors) <= 16):
            raise ValueError("hex_colors must contain 1..16 #RRGGBB entries.")
        for hc in self.hex_colors:
            _parse_hex_rgb(hc)
        if not math.isfinite(self.max_palette_delta_e) or not (1.0 <= self.max_palette_delta_e <= 120.0):
            raise ValueError("max_palette_delta_e must be within [1.0, 120.0].")
        if not math.isfinite(self.min_scene_adherence_pct) or not (0.0 <= self.min_scene_adherence_pct <= 100.0):
            raise ValueError("min_scene_adherence_pct must be within [0.0, 100.0].")
        return self


class SceneStyleMetrics(BaseModel):
    """Per-scene CIE L*a*b* luminance, palette adherence, and aspect-ratio telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str
    width: int
    height: int
    aspect_ratio: float
    mean_l_star: float
    mean_min_delta_e: float
    palette_adherence_pct: float


class FlashJumpFinding(BaseModel):
    """Adjacent hard-cut transition exceeding maximum comfortable CIE L* luminance jump."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    from_scene_id: str
    to_scene_id: str
    delta_l_star: float
    transition_kind: TransitionKind


class VisualStyleAuditResult(BaseModel):
    """Result of CIE L*a*b* brand-palette coherence, aspect-ratio, and flash-jump audit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    palette_id: str
    overall_palette_adherence_pct: float
    style_drift_scenes: list[str]
    aspect_ratio_mismatch_scenes: list[str]
    flash_jumps: list[FlashJumpFinding]
    scene_metrics: list[SceneStyleMetrics]


class EntityAnchorSpec(BaseModel):
    """Canonical visual anchor specification for a recurring character, host, or prop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: str
    canonical_anchor_tokens: tuple[str, ...]
    required_style_tokens: tuple[str, ...] = ()
    banned_artifact_tokens: tuple[str, ...] = ("watermark", "text overlay", "extra limbs")

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise StoryboardContinuityValidationError(str(exc)) from exc

    @field_validator("entity_id")
    @classmethod
    def _check_entity_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid entity_id: {value!r}")
        return value.strip()

    @model_validator(mode="after")
    def _check_tokens(self) -> EntityAnchorSpec:
        if not self.canonical_anchor_tokens or any(not t.strip() for t in self.canonical_anchor_tokens):
            raise ValueError("canonical_anchor_tokens must contain non-empty strings.")
        return self


class EntityRegistry(BaseModel):
    """Project-level registry of recurring visual entities and global prompt rules."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    global_style_prefix: str
    required_negative_tokens: tuple[str, ...] = ("watermark", "text overlay", "extra limbs")
    entities: tuple[EntityAnchorSpec, ...] = ()

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise StoryboardContinuityValidationError(str(exc)) from exc

    @field_validator("project_id")
    @classmethod
    def _check_project_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid project_id: {value!r}")
        return value.strip()

    @model_validator(mode="after")
    def _check_registry(self) -> EntityRegistry:
        if not self.global_style_prefix.strip():
            raise ValueError("global_style_prefix must not be empty.")
        seen: set[str] = set()
        for ent in self.entities:
            if ent.entity_id in seen:
                raise ValueError(f"Duplicate entity_id in registry: {ent.entity_id!r}")
            seen.add(ent.entity_id)
        return self


class ScenePromptSpec(BaseModel):
    """Positive/negative generation prompt and seed metadata for one storyboard scene."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str
    positive_prompt: str
    negative_prompt: str = ""
    referenced_entity_ids: tuple[str, ...] = ()
    assigned_seed: int | None = None

    def __init__(self, **data: Any) -> None:
        if "assigned_seed" in data and isinstance(data["assigned_seed"], bool):
            raise StoryboardContinuityValidationError("assigned_seed must be an int, not bool.")
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise StoryboardContinuityValidationError(str(exc)) from exc

    @field_validator("scene_id")
    @classmethod
    def _check_scene_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.match(value.strip()):
            raise ValueError(f"Invalid scene_id: {value!r}")
        return value.strip()

    @field_validator("positive_prompt")
    @classmethod
    def _check_positive_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("positive_prompt must not be empty.")
        return value


class PromptAnchorViolation(BaseModel):
    """Detected prompt-anchor, negative-hygiene, or entity-seed drift finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scene_id: str
    entity_id: str | None
    violation_kind: Literal[
        "missing_global_style_prefix",
        "missing_entity_anchor_token",
        "missing_entity_style_token",
        "banned_artifact_in_positive_prompt",
        "missing_negative_hygiene_token",
        "entity_seed_mismatch",
    ]
    detail: str


class PromptContinuityResult(BaseModel):
    """Prompt-anchor continuity verification summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    expected_entity_seeds: dict[str, int]
    violations: list[PromptAnchorViolation]


class StoryboardContinuityReceipt(BaseModel):
    """HMAC-SHA256 signed composite storyboard visual continuity receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    project_id: str
    storyboard_id: str
    overall_passed: bool
    continuity_score: float
    duplicate_findings: list[DuplicateSceneFinding]
    style_audit: VisualStyleAuditResult
    prompt_continuity: PromptContinuityResult
    created_at: str
    signature_hmac_sha256: str


def compute_frame_dhash64(
    image_path: Path | str,
    *,
    max_pixels: int = _DEFAULT_MAX_PIXELS,
) -> int:
    """Compute a 64-bit horizontal-gradient perceptual difference hash (dHash) using PIL."""
    rgb = _load_pil_image(image_path, label="image_path", max_pixels=max_pixels)
    gray_9x8 = rgb.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = gray_9x8.tobytes()
    digest_int = 0
    for row in range(8):
        row_off = row * 9
        for col in range(8):
            digest_int = (digest_int << 1) | (1 if px[row_off + col] > px[row_off + col + 1] else 0)
    return digest_int


def hamming_distance64(hash_a: int, hash_b: int) -> int:
    """Compute bit-level Hamming distance between two unsigned 64-bit perceptual hashes."""
    for name, val in (("hash_a", hash_a), ("hash_b", hash_b)):
        if isinstance(val, bool) or not (0 <= val <= _MAX_UINT64):
            raise StoryboardContinuityValidationError(f"{name} must be an unsigned 64-bit integer.")
    return (hash_a ^ hash_b).bit_count()


def detect_duplicate_scene_frames(
    scenes: Sequence[SceneFrameInput],
    *,
    max_duplicate_hamming: int = 6,
    loop_seam_pair: tuple[str, str] | None = None,
    max_pixels: int = _DEFAULT_MAX_PIXELS,
) -> list[DuplicateSceneFinding]:
    """Flag near-duplicate or accidentally recycled scene frames across a storyboard."""
    if isinstance(max_duplicate_hamming, bool) or not (0 <= max_duplicate_hamming <= 64):
        raise StoryboardContinuityValidationError("max_duplicate_hamming must be within [0, 64].")
    seen_ids: set[str] = set()
    hashes: list[int] = []
    for sc in scenes:
        if sc.scene_id in seen_ids:
            raise StoryboardContinuityValidationError(f"Duplicate scene_id: {sc.scene_id!r}")
        seen_ids.add(sc.scene_id)
        hashes.append(compute_frame_dhash64(sc.image_path, max_pixels=max_pixels))

    exempt_pairs: set[tuple[str, str]] = set()
    if loop_seam_pair is not None:
        a_id, b_id = loop_seam_pair
        exempt_pairs.add((a_id, b_id))
        exempt_pairs.add((b_id, a_id))

    findings: list[DuplicateSceneFinding] = []
    n = len(scenes)
    for i in range(n):
        for j in range(i + 1, n):
            if scenes[i].intentional_callback or scenes[j].intentional_callback:
                continue
            if (scenes[i].scene_id, scenes[j].scene_id) in exempt_pairs:
                continue
            dist = hamming_distance64(hashes[i], hashes[j])
            if dist <= max_duplicate_hamming:
                findings.append(
                    DuplicateSceneFinding(
                        scene_a_id=scenes[i].scene_id,
                        scene_b_id=scenes[j].scene_id,
                        hamming_distance=dist,
                        dhash_a_hex=f"{hashes[i]:016x}",
                        dhash_b_hex=f"{hashes[j]:016x}",
                    )
                )
    return findings


def audit_visual_style_continuity(
    scenes: Sequence[SceneFrameInput],
    *,
    palette: ChannelStylePalette,
    max_untransitioned_luma_jump: float = 55.0,
    sample_grid_size: int = 32,
    max_pixels: int = _DEFAULT_MAX_PIXELS,
) -> VisualStyleAuditResult:
    """Audit CIE L*a*b* brand-palette adherence, aspect-ratio uniformity, and flash jump-cuts."""
    if not scenes:
        raise StoryboardContinuityValidationError("scenes must not be empty.")
    if not math.isfinite(max_untransitioned_luma_jump) or not (5.0 <= max_untransitioned_luma_jump <= 100.0):
        raise StoryboardContinuityValidationError("max_untransitioned_luma_jump must be within [5.0, 100.0].")
    if isinstance(sample_grid_size, bool) or not (8 <= sample_grid_size <= 128):
        raise StoryboardContinuityValidationError("sample_grid_size must be within [8, 128].")

    palette_labs = [srgb_to_cie_lab(*_parse_hex_rgb(hc)) for hc in palette.hex_colors]
    lab_cache: dict[tuple[int, int, int], tuple[float, float, float]] = {}

    seen_ids: set[str] = set()
    metrics_list: list[SceneStyleMetrics] = []
    style_drift_scenes: list[str] = []
    ar_mismatch_scenes: list[str] = []
    flash_jumps: list[FlashJumpFinding] = []
    ref_ar: float | None = None

    for idx, sc in enumerate(scenes):
        if sc.scene_id in seen_ids:
            raise StoryboardContinuityValidationError(f"Duplicate scene_id: {sc.scene_id!r}")
        seen_ids.add(sc.scene_id)

        rgb_img = _load_pil_image(sc.image_path, label=f"scene[{sc.scene_id}]", max_pixels=max_pixels)
        width, height = rgb_img.size
        ar = width / height
        if ref_ar is None:
            ref_ar = ar
        elif abs(ar - ref_ar) > 0.02:
            ar_mismatch_scenes.append(sc.scene_id)

        thumb = rgb_img.resize((sample_grid_size, sample_grid_size), Image.Resampling.BILINEAR)
        raw_rgb = thumb.tobytes()
        n_px = sample_grid_size * sample_grid_size

        sum_l = 0.0
        sum_min_de = 0.0
        adherent_count = 0

        for px_off in range(0, len(raw_rgb), 3):
            key = (raw_rgb[px_off], raw_rgb[px_off + 1], raw_rgb[px_off + 2])
            lab = lab_cache.get(key)
            if lab is None:
                lab = srgb_to_cie_lab(key[0], key[1], key[2])
                lab_cache[key] = lab
            sum_l += lab[0]
            min_de = min(delta_e_76(lab, p_lab) for p_lab in palette_labs)
            sum_min_de += min_de
            if min_de <= palette.max_palette_delta_e:
                adherent_count += 1

        mean_l = sum_l / n_px
        mean_de = sum_min_de / n_px
        adherence_pct = (adherent_count / n_px) * 100.0

        if adherence_pct < palette.min_scene_adherence_pct or mean_de > palette.max_palette_delta_e:
            style_drift_scenes.append(sc.scene_id)

        if idx > 0:
            prev_l = metrics_list[idx - 1].mean_l_star
            delta_l = abs(mean_l - prev_l)
            if sc.transition_kind == "hard_cut" and delta_l > max_untransitioned_luma_jump:
                flash_jumps.append(
                    FlashJumpFinding(
                        from_scene_id=scenes[idx - 1].scene_id,
                        to_scene_id=sc.scene_id,
                        delta_l_star=round(delta_l, 4),
                        transition_kind=sc.transition_kind,
                    )
                )

        metrics_list.append(
            SceneStyleMetrics(
                scene_id=sc.scene_id,
                width=width,
                height=height,
                aspect_ratio=round(ar, 6),
                mean_l_star=round(mean_l, 4),
                mean_min_delta_e=round(mean_de, 4),
                palette_adherence_pct=round(adherence_pct, 4),
            )
        )

    overall_adherence = sum(m.palette_adherence_pct for m in metrics_list) / len(metrics_list)
    return VisualStyleAuditResult(
        palette_id=palette.palette_id,
        overall_palette_adherence_pct=round(overall_adherence, 4),
        style_drift_scenes=style_drift_scenes,
        aspect_ratio_mismatch_scenes=ar_mismatch_scenes,
        flash_jumps=flash_jumps,
        scene_metrics=metrics_list,
    )


def derive_entity_seed(project_id: str, entity_id: str) -> int:
    """Derive a deterministic positive 31-bit integer seed (1..2147483647) for a visual entity."""
    clean_proj = _validate_safe_id(project_id, "project_id")
    clean_ent = _validate_safe_id(entity_id, "entity_id")
    digest = hashlib.sha256(f"filmfusion:entity-seed:v1:{clean_proj}:{clean_ent}".encode()).digest()
    val = int.from_bytes(digest[:4], "big") & 0x7FFF_FFFF
    return val if val > 0 else 1


def verify_entity_prompt_continuity(
    registry: EntityRegistry,
    scene_prompts: Sequence[ScenePromptSpec],
) -> PromptContinuityResult:
    """Verify recurring character/prop prompt anchors, negative hygiene, and seed consistency."""
    entity_map = {ent.entity_id: ent for ent in registry.entities}
    expected_seeds = {ent_id: derive_entity_seed(registry.project_id, ent_id) for ent_id in entity_map}

    violations: list[PromptAnchorViolation] = []
    prefix_lower = registry.global_style_prefix.strip().lower()
    seen_scenes: set[str] = set()

    for sp in scene_prompts:
        if sp.scene_id in seen_scenes:
            raise StoryboardContinuityValidationError(f"Duplicate prompt scene_id: {sp.scene_id!r}")
        seen_scenes.add(sp.scene_id)

        pos_lower = sp.positive_prompt.lower()
        neg_lower = sp.negative_prompt.lower()

        if prefix_lower not in pos_lower:
            violations.append(
                PromptAnchorViolation(
                    scene_id=sp.scene_id,
                    entity_id=None,
                    violation_kind="missing_global_style_prefix",
                    detail=f"Missing global_style_prefix {registry.global_style_prefix!r}.",
                )
            )

        for req_neg in registry.required_negative_tokens:
            if req_neg.strip().lower() not in neg_lower:
                violations.append(
                    PromptAnchorViolation(
                        scene_id=sp.scene_id,
                        entity_id=None,
                        violation_kind="missing_negative_hygiene_token",
                        detail=f"Missing negative prompt hygiene token {req_neg!r}.",
                    )
                )

        for ent_id in sp.referenced_entity_ids:
            spec = entity_map.get(ent_id)
            if spec is None:
                raise StoryboardContinuityValidationError(
                    f"Scene {sp.scene_id!r} references unregistered entity_id {ent_id!r}."
                )
            for anchor in spec.canonical_anchor_tokens:
                if anchor.strip().lower() not in pos_lower:
                    violations.append(
                        PromptAnchorViolation(
                            scene_id=sp.scene_id,
                            entity_id=ent_id,
                            violation_kind="missing_entity_anchor_token",
                            detail=f"Entity {ent_id!r} missing anchor token {anchor!r}.",
                        )
                    )
            for st_tok in spec.required_style_tokens:
                if st_tok.strip().lower() not in pos_lower:
                    violations.append(
                        PromptAnchorViolation(
                            scene_id=sp.scene_id,
                            entity_id=ent_id,
                            violation_kind="missing_entity_style_token",
                            detail=f"Entity {ent_id!r} missing style token {st_tok!r}.",
                        )
                    )
            for banned in spec.banned_artifact_tokens:
                if banned.strip().lower() in pos_lower:
                    violations.append(
                        PromptAnchorViolation(
                            scene_id=sp.scene_id,
                            entity_id=ent_id,
                            violation_kind="banned_artifact_in_positive_prompt",
                            detail=f"Positive prompt contains banned artifact {banned!r}.",
                        )
                    )

        if sp.assigned_seed is not None and len(sp.referenced_entity_ids) == 1:
            primary_ent = sp.referenced_entity_ids[0]
            exp_seed = expected_seeds[primary_ent]
            if sp.assigned_seed != exp_seed:
                violations.append(
                    PromptAnchorViolation(
                        scene_id=sp.scene_id,
                        entity_id=primary_ent,
                        violation_kind="entity_seed_mismatch",
                        detail=f"Expected seed {exp_seed} for {primary_ent!r}, got {sp.assigned_seed}.",
                    )
                )

    return PromptContinuityResult(
        passed=len(violations) == 0,
        expected_entity_seeds=expected_seeds,
        violations=violations,
    )


def _canonical_receipt_bytes(data: dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in data.items() if k != "signature_hmac_sha256"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_receipt_dict(data: dict[str, Any], secret_bytes: bytes) -> str:
    return hmac.new(secret_bytes, _canonical_receipt_bytes(data), hashlib.sha256).hexdigest()


def verify_continuity_receipt(
    receipt: StoryboardContinuityReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify HMAC-SHA256 integrity of a StoryboardContinuityReceipt; raises 422 on tamper."""
    secret_bytes = _validate_signing_secret(signing_secret)
    expected = _sign_receipt_dict(receipt.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(expected, receipt.signature_hmac_sha256):
        raise StoryboardContinuityValidationError("StoryboardContinuityReceipt HMAC verification failed.")
    return True


def evaluate_storyboard_continuity(
    *,
    tenant_id: str,
    project_id: str,
    storyboard_id: str,
    scenes: Sequence[SceneFrameInput],
    palette: ChannelStylePalette,
    registry: EntityRegistry,
    scene_prompts: Sequence[ScenePromptSpec],
    signing_secret: str | bytes,
    max_duplicate_hamming: int = 6,
    loop_seam_pair: tuple[str, str] | None = None,
    max_untransitioned_luma_jump: float = 55.0,
) -> StoryboardContinuityReceipt:
    """Run full visual + prompt storyboard continuity audit and return an HMAC-signed receipt."""
    clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
    clean_proj = _validate_safe_id(project_id, "project_id")
    clean_sb = _validate_safe_id(storyboard_id, "storyboard_id")
    if registry.project_id != clean_proj:
        raise StoryboardContinuityValidationError(
            f"registry.project_id ({registry.project_id!r}) must match project_id ({clean_proj!r})."
        )
    secret_bytes = _validate_signing_secret(signing_secret)

    dups = detect_duplicate_scene_frames(
        scenes,
        max_duplicate_hamming=max_duplicate_hamming,
        loop_seam_pair=loop_seam_pair,
    )
    style_res = audit_visual_style_continuity(
        scenes,
        palette=palette,
        max_untransitioned_luma_jump=max_untransitioned_luma_jump,
    )
    prompt_res = verify_entity_prompt_continuity(registry, scene_prompts)

    penalty = (
        25.0 * len(dups)
        + 15.0 * len(style_res.style_drift_scenes)
        + 25.0 * len(style_res.aspect_ratio_mismatch_scenes)
        + 15.0 * len(style_res.flash_jumps)
        + 8.0 * len(prompt_res.violations)
    )
    score = round(max(0.0, min(100.0, 100.0 - penalty)), 2)
    overall_passed = (
        len(dups) == 0
        and len(style_res.style_drift_scenes) == 0
        and len(style_res.aspect_ratio_mismatch_scenes) == 0
        and len(style_res.flash_jumps) == 0
        and prompt_res.passed
    )

    unsigned: dict[str, Any] = {
        "receipt_id": f"sbc_{uuid.uuid4().hex}",
        "tenant_id": clean_tenant,
        "project_id": clean_proj,
        "storyboard_id": clean_sb,
        "overall_passed": overall_passed,
        "continuity_score": score,
        "duplicate_findings": [d.model_dump(mode="json") for d in dups],
        "style_audit": style_res.model_dump(mode="json"),
        "prompt_continuity": prompt_res.model_dump(mode="json"),
        "created_at": datetime.now(UTC).isoformat(),
    }
    sig = _sign_receipt_dict(unsigned, secret_bytes)
    return StoryboardContinuityReceipt(**unsigned, signature_hmac_sha256=sig)


class StoryboardContinuityStore:
    """SQLite WAL store for HMAC-signed StoryboardContinuityReceipt records."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        self._db_path = _reject_symlink_chain(Path(db_path), label="db_path")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if self._db_path.exists() and self._db_path.is_symlink():
            raise StoryboardContinuityValidationError(f"Symlink db_path rejected: {self._db_path}")
        self._secret_bytes = _validate_signing_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"StoryboardContinuityStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.exists() and self._db_path.is_symlink():
            raise StoryboardContinuityValidationError(f"Symlink db_path rejected: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS storyboard_continuity_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    storyboard_id TEXT NOT NULL,
                    overall_passed INTEGER NOT NULL,
                    continuity_score REAL NOT NULL,
                    duplicate_findings_json TEXT NOT NULL,
                    style_audit_json TEXT NOT NULL,
                    prompt_continuity_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    signature_hmac_sha256 TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_storyboard_continuity_tenant_sb
                ON storyboard_continuity_receipts (tenant_id, storyboard_id, created_at)
                """
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def inspect_pragmas(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}
        finally:
            conn.close()

    def save_receipt(self, receipt: StoryboardContinuityReceipt) -> StoryboardContinuityReceipt:
        verify_continuity_receipt(receipt, signing_secret=self._secret_bytes)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO storyboard_continuity_receipts (
                    receipt_id, tenant_id, project_id, storyboard_id,
                    overall_passed, continuity_score, duplicate_findings_json,
                    style_audit_json, prompt_continuity_json, created_at,
                    signature_hmac_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.tenant_id,
                    receipt.project_id,
                    receipt.storyboard_id,
                    1 if receipt.overall_passed else 0,
                    receipt.continuity_score,
                    json.dumps(
                        [d.model_dump(mode="json") for d in receipt.duplicate_findings],
                        separators=(",", ":"),
                    ),
                    json.dumps(receipt.style_audit.model_dump(mode="json"), separators=(",", ":")),
                    json.dumps(
                        receipt.prompt_continuity.model_dump(mode="json"),
                        separators=(",", ":"),
                    ),
                    receipt.created_at,
                    receipt.signature_hmac_sha256,
                ),
            )
            conn.execute("COMMIT")
            return receipt
        except sqlite3.IntegrityError as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise StoryboardContinuityValidationError(f"Duplicate receipt_id {receipt.receipt_id!r}.") from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_receipt(self, tenant_id: str, receipt_id: str) -> StoryboardContinuityReceipt:
        clean_tenant = _validate_safe_id(tenant_id, "tenant_id")
        clean_id = _validate_safe_id(receipt_id, "receipt_id")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM storyboard_continuity_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (clean_id, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise StoryboardContinuityNotFoundError(
                f"StoryboardContinuityReceipt {clean_id!r} not found for tenant {clean_tenant!r}."
            )
        try:
            rec = StoryboardContinuityReceipt(
                receipt_id=str(row["receipt_id"]),
                tenant_id=str(row["tenant_id"]),
                project_id=str(row["project_id"]),
                storyboard_id=str(row["storyboard_id"]),
                overall_passed=bool(row["overall_passed"]),
                continuity_score=float(row["continuity_score"]),
                duplicate_findings=[
                    DuplicateSceneFinding(**d) for d in json.loads(str(row["duplicate_findings_json"]))
                ],
                style_audit=VisualStyleAuditResult(**json.loads(str(row["style_audit_json"]))),
                prompt_continuity=PromptContinuityResult(**json.loads(str(row["prompt_continuity_json"]))),
                created_at=str(row["created_at"]),
                signature_hmac_sha256=str(row["signature_hmac_sha256"]),
            )
        except (ValidationError, ValueError, TypeError) as exc:
            raise StoryboardContinuityValidationError(f"Corrupted receipt row: {exc}") from exc

        verify_continuity_receipt(rec, signing_secret=self._secret_bytes)
        return rec
