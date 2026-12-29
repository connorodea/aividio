"""User-saved job presets, custom tenant templates with preview frames, and single/batch reuse.

Supports saving a job's creative settings (template, caption style/preset, voice & speed, music bed,
effects, and cut transition) as a named tenant-scoped preset, reusing presets across single jobs and
multi-item batches with non-mutating overrides, managing custom tenant templates alongside built-in
templates with deterministic Pillow PNG preview frames, and rendering playable vertical MP4 outputs.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import struct
import threading
import uuid
import wave
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio import caption_styles, voices
from video_studio.effects import EffectsSpec
from video_studio.render import FONT_PATH, render, verify_output
from video_studio.templates import DEFAULT_TEMPLATE, TEMPLATES, Motion, Template
from video_studio.timeline import (
    XFADE_TRANSITIONS,
    Asset,
    AudioClip,
    Caption,
    CaptionPreset,
    CaptionStyle,
    CaptionWord,
    CutFx,
    EffectAsset,
    Effects,
    MusicFx,
    Provenance,
    Timeline,
    VisualClip,
    Xfade,
)

_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TENANT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX_COLOR_RE: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")

DEFAULT_PREVIEW_WIDTH: Final[int] = 540
DEFAULT_PREVIEW_HEIGHT: Final[int] = 960


class CustomPresetNotFoundError(LookupError):
    """Raised with HTTP-compatible status 404 when a preset, template, preview, or job is missing or cross-tenant."""

    status_code: int = 404

    def __init__(self, message: str = "custom preset or template not found") -> None:
        super().__init__(message)
        self.status_code = 404


class PresetValidationError(ValueError):
    """Raised with HTTP-compatible status 422 when preset, batch, or custom template inputs fail validation."""

    status_code: int = 422

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 422


class CustomTemplateConflictError(PresetValidationError):
    """Raised with HTTP-compatible status 409 when a tenant creates a custom template id it already owns."""

    status_code: int = 409

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 409


class SavedJobPreset(BaseModel):
    """Immutable tenant-scoped creative preset reusable across single jobs and batches."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    preset_id: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    tenant_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=400)
    source_job_id: str | None = Field(default=None, max_length=128)
    created_at: str
    updated_at: str
    sha256: str = Field(min_length=64, max_length=64)

    template_id: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    caption_style: CaptionStyle = Field(default_factory=CaptionStyle)
    caption_preset: CaptionPreset | None = None
    voice: str | None = None
    voice_speed: float = 1.0
    music: MusicFx | str | None = None
    effects: EffectsSpec | None = None
    transition: Xfade = "fade"


class CatalogTemplateEntry(BaseModel):
    """A template catalog entry (built-in or tenant custom) paired with its verified PNG preview frame."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    origin: Literal["builtin", "tenant"]
    tenant_id: str | None = None
    template: Template
    preview_frame_path: str
    preview_sha256: str = Field(min_length=64, max_length=64)
    preview_dimensions: tuple[int, int]


CustomTemplateEntry = CatalogTemplateEntry


class PresetSceneInput(BaseModel):
    """One scene input for rendering a playable job from a saved preset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    narration_text: str = Field(min_length=1, max_length=600)
    duration_ms: int | None = Field(default=None, ge=500, le=60_000)
    visual_path: str | Path | None = None
    audio_path: str | Path | None = None
    backdrop_color: str = Field(default="#16213E", pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(default="#FFD166", pattern=r"^#[0-9A-Fa-f]{6}$")
    headline: str = Field(default="", max_length=80)
    motion: Motion | None = None


class PresetRenderResult(BaseModel):
    """Paths and verified metadata produced by `render_job_from_preset`."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    output_path: Path
    timeline_path: Path
    verify_path: Path
    job_meta_path: Path
    timeline: Timeline
    preset: SavedJobPreset
    template_entry: CatalogTemplateEntry
    verified: dict[str, Any]


# --- Security, digest, and validation helpers ----------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_traversal_tokens(raw: str) -> bool:
    return not raw or "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw


def _validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or _has_traversal_tokens(tenant_id) or not _TENANT_RE.match(tenant_id):
        raise CustomPresetNotFoundError("resource not found")
    return tenant_id


def _validate_lookup_slug(identifier: str) -> str:
    if (
        not isinstance(identifier, str)
        or _has_traversal_tokens(identifier)
        or len(identifier) > 96
        or not _SLUG_RE.match(identifier)
    ):
        raise CustomPresetNotFoundError("resource not found")
    return identifier


def _validate_create_slug(identifier: str, *, field_name: str) -> str:
    if not isinstance(identifier, str):
        raise PresetValidationError(f"{field_name} must be a string")
    if _has_traversal_tokens(identifier):
        raise CustomPresetNotFoundError("resource not found")
    if len(identifier) > 96 or not _SLUG_RE.match(identifier):
        raise PresetValidationError(f"{field_name} must be lowercase alphanumeric hyphenated slug (1..96 chars)")
    return identifier


def _slugify_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-")
    suffix = uuid.uuid4().hex[:8]
    return f"{slug}-{suffix}" if slug else f"preset-{suffix}"


def _check_safe_subpath(root: Path, parts: Sequence[str], *, create_dirs: bool = False) -> Path:
    """Verify no symlink exists along `root / *parts` and resolved path stays inside `root.resolve()`."""
    if root.exists() and root.is_symlink():
        raise CustomPresetNotFoundError("resource not found")
    if create_dirs:
        root.mkdir(parents=True, exist_ok=True)
    if not root.exists():
        raise CustomPresetNotFoundError("resource not found")
    resolved_root = root.resolve()

    cur = root
    for idx, part in enumerate(parts):
        if _has_traversal_tokens(part) or part in (".", ".."):
            raise CustomPresetNotFoundError("resource not found")
        cur = cur / part
        is_last = idx == len(parts) - 1
        if cur.is_symlink():
            raise CustomPresetNotFoundError("resource not found")
        if not is_last:
            if create_dirs:
                cur.mkdir(parents=True, exist_ok=True)
            elif not cur.is_dir():
                raise CustomPresetNotFoundError("resource not found")
            if not cur.resolve().is_relative_to(resolved_root):
                raise CustomPresetNotFoundError("resource not found")
        else:
            parent_resolved = cur.parent.resolve()
            if not parent_resolved.is_relative_to(resolved_root):
                raise CustomPresetNotFoundError("resource not found")
            if cur.exists() and not cur.resolve().is_relative_to(resolved_root):
                raise CustomPresetNotFoundError("resource not found")
    return cur


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_json(dest: Path, payload: Mapping[str, Any]) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(dest, encoded)


def _validate_voice_and_speed(voice: str | None, voice_speed: float) -> tuple[str | None, float]:
    if voice is not None:
        if not isinstance(voice, str) or not voices.VOICE_ID.match(voice) or voices.parse_voice_id(voice) is None:
            raise PresetValidationError(f"invalid Kokoro voice id: {voice!r}")
    if isinstance(voice_speed, bool) or not isinstance(voice_speed, int | float) or not math.isfinite(voice_speed):
        raise PresetValidationError("voice_speed must be a finite number")
    speed_f = float(voice_speed)
    if speed_f < voices.MIN_SPEED or speed_f > voices.MAX_SPEED:
        raise PresetValidationError(f"voice_speed {speed_f} outside [{voices.MIN_SPEED}, {voices.MAX_SPEED}]")
    return voice, speed_f


def _coerce_caption_style(style: CaptionStyle | Mapping[str, Any]) -> CaptionStyle:
    try:
        if isinstance(style, CaptionStyle):
            return CaptionStyle.model_validate(style.model_dump())
        if isinstance(style, Mapping):
            return CaptionStyle.model_validate(dict(style))
    except ValidationError as exc:
        raise PresetValidationError(f"invalid caption_style: {exc}") from exc
    raise PresetValidationError("caption_style must be a CaptionStyle or mapping")


def _coerce_caption_preset(preset: CaptionPreset | Mapping[str, Any] | None) -> CaptionPreset | None:
    if preset is None:
        return None
    try:
        cp = (
            CaptionPreset.model_validate(preset.model_dump())
            if isinstance(preset, CaptionPreset)
            else CaptionPreset.model_validate(dict(preset))
        )
    except (ValidationError, TypeError) as exc:
        raise PresetValidationError(f"invalid caption_preset: {exc}") from exc
    if not caption_styles.is_known_style(cp.style):
        raise PresetValidationError(f"unknown caption_preset style {cp.style!r}")
    return cp


def _coerce_music(music: MusicFx | Mapping[str, Any] | str | None) -> MusicFx | str | None:
    if music is None:
        return None
    if isinstance(music, str):
        cleaned = music.strip()
        if not cleaned or len(cleaned) > 128 or _has_traversal_tokens(cleaned):
            raise PresetValidationError("invalid music track identifier")
        return cleaned
    try:
        if isinstance(music, MusicFx):
            return MusicFx.model_validate(music.model_dump())
        if isinstance(music, Mapping):
            return MusicFx.model_validate(dict(music))
    except ValidationError as exc:
        raise PresetValidationError(f"invalid music configuration: {exc}") from exc
    raise PresetValidationError("music must be MusicFx, track id string, or None")


def _coerce_effects_spec(effects: EffectsSpec | Mapping[str, Any] | None) -> EffectsSpec | None:
    if effects is None:
        return None
    try:
        if isinstance(effects, EffectsSpec):
            return EffectsSpec.model_validate(effects.model_dump())
        if isinstance(effects, Mapping):
            return EffectsSpec.model_validate(dict(effects))
    except ValidationError as exc:
        raise PresetValidationError(f"invalid effects specification: {exc}") from exc
    raise PresetValidationError("effects must be an EffectsSpec or mapping")


def _validate_transition(transition: str) -> Xfade:
    if not isinstance(transition, str) or transition not in XFADE_TRANSITIONS:
        raise PresetValidationError(f"unknown transition {transition!r}; choose from {', '.join(XFADE_TRANSITIONS)}")
    return transition  # type: ignore[return-value]


def _parse_hex_rgba(color: str) -> tuple[int, int, int, int]:
    v = color.lstrip("#")
    r = int(v[0:2], 16)
    g = int(v[2:4], 16)
    b = int(v[4:6], 16)
    a = int(v[6:8], 16) if len(v) == 8 else 255
    return r, g, b, a


# --- Deterministic Template Preview Frame Renderer -----------------------------------------------------------


def _wrap_preview_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    words = text.split()
    if not words:
        return [text]
    lines = [words[0]]
    for word in words[1:]:
        candidate = f"{lines[-1]} {word}"
        if draw.textlength(candidate, font=font) <= max_w:
            lines[-1] = candidate
        else:
            lines.append(word)
    return lines[:3]


def render_template_preview_frame(
    template: Template,
    out_path: Path,
    *,
    width: int = DEFAULT_PREVIEW_WIDTH,
    height: int = DEFAULT_PREVIEW_HEIGHT,
    sample_text: str | None = None,
) -> tuple[Path, str]:
    """Deterministically render a crisp vertical PNG preview frame for `template` via Pillow."""
    if width < 120 or height < 120 or width > 4096 or height > 4096:
        raise PresetValidationError("preview dimensions must be between 120 and 4096")

    seed_bytes = hashlib.sha256(
        f"{template.id}:{template.name}:{template.transition}:{','.join(template.motion_pattern)}".encode()
    ).digest()
    text_r, text_g, text_b, _ = _parse_hex_rgba(template.caption_style.text_color)

    top_rgb = (
        18 + (seed_bytes[0] % 70),
        22 + (seed_bytes[1] % 70),
        44 + (seed_bytes[2] % 95),
    )
    bot_rgb = (
        12 + (seed_bytes[3] % 55),
        16 + (seed_bytes[4] % 60),
        28 + (seed_bytes[5] % 80),
    )
    mid_accent = (
        (top_rgb[0] * 2 + text_r) // 3,
        (top_rgb[1] * 2 + text_g) // 3,
        (top_rgb[2] * 2 + text_b) // 3,
    )

    # Build deterministic vertical gradient with editorial horizon glow.
    grad = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        glow = math.exp(-(((t - 0.42) / 0.24) ** 2)) * 0.38
        r = round((top_rgb[0] * (1.0 - t) + bot_rgb[0] * t) * (1.0 - glow) + mid_accent[0] * glow)
        g = round((top_rgb[1] * (1.0 - t) + bot_rgb[1] * t) * (1.0 - glow) + mid_accent[1] * glow)
        b = round((top_rgb[2] * (1.0 - t) + bot_rgb[2] * t) * (1.0 - glow) + mid_accent[2] * glow)
        grad.putpixel((0, y), (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))))
    canvas = grad.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Editorial framing guides & decorative geometric motif seeded from template.
    margin = max(16, width // 18)
    guide_color = (255, 255, 255, 42)
    odraw.rounded_rectangle(
        [margin, margin, width - margin, height - margin],
        radius=max(12, width // 26),
        outline=guide_color,
        width=2,
    )

    orb_r = max(40, width // 4)
    orb_cx = int(width * (0.28 + (seed_bytes[6] / 255.0) * 0.44))
    orb_cy = int(height * 0.36)
    odraw.ellipse(
        [orb_cx - orb_r, orb_cy - orb_r, orb_cx + orb_r, orb_cy + orb_r],
        fill=(text_r, text_g, text_b, 38),
        outline=(text_r, text_g, text_b, 92),
        width=3,
    )

    # Header pill showing template name + pacing.
    title_size = max(16, round(width * 0.048))
    meta_size = max(12, round(width * 0.028))
    title_font = ImageFont.truetype(str(FONT_PATH), title_size)
    meta_font = ImageFont.truetype(str(FONT_PATH), meta_size)

    header_top = margin + max(12, height // 48)
    header_h = title_size + meta_size + max(22, height // 40)
    odraw.rounded_rectangle(
        [margin + 12, header_top, width - margin - 12, header_top + header_h],
        radius=max(10, header_h // 4),
        fill=(10, 14, 26, 196),
        outline=(255, 255, 255, 58),
        width=1,
    )
    odraw.text(
        (margin + 26, header_top + 10),
        template.name,
        font=title_font,
        fill=(255, 255, 255, 248),
    )
    pacing_label = (
        f"{template.tts_words_per_minute} WPM  |  {template.words_per_caption} WORDS/CUE  |  "
        f"CUT: {template.transition.upper()}"
    )
    odraw.text(
        (margin + 26, header_top + 14 + title_size),
        pacing_label,
        font=meta_font,
        fill=(205, 218, 240, 225),
    )

    # Motion badge near upper-middle frame.
    motion_label = " -> ".join(m.upper().replace("_", " ") for m in template.motion_pattern)
    badge_w = min(width - 2 * (margin + 20), int(odraw.textlength(motion_label, font=meta_font)) + 36)
    badge_x0 = (width - badge_w) // 2
    badge_y0 = int(height * 0.24)
    badge_h = meta_size + 16
    odraw.rounded_rectangle(
        [badge_x0, badge_y0, badge_x0 + badge_w, badge_y0 + badge_h],
        radius=badge_h // 2,
        fill=(16, 22, 38, 184),
        outline=(text_r, text_g, text_b, 140),
        width=2,
    )
    odraw.text(
        (width / 2, badge_y0 + badge_h / 2),
        motion_label,
        font=meta_font,
        fill=(text_r, text_g, text_b, 245),
        anchor="mm",
    )

    # Render caption preview faithfully reflecting template.caption_style at y_ratio.
    style = template.caption_style
    scale = width / 1080.0
    cap_font_px = max(16, round(style.font_size * scale))
    cap_stroke_px = max(0, round(style.stroke_width * scale))
    cap_font = ImageFont.truetype(str(FONT_PATH), cap_font_px)

    caption_copy = (sample_text or f"{template.name.upper()} STYLE PREVIEW").strip()
    max_cap_w = max(80, int(width * style.max_width_ratio))
    lines = _wrap_preview_lines(odraw, caption_copy, cap_font, max_cap_w)
    line_h = max(cap_font_px + 4, int(cap_font_px * 1.24))
    pad = max(8, cap_font_px // 3 + cap_stroke_px)
    text_w = max(int(odraw.textlength(line, font=cap_font)) for line in lines)
    box_w = min(width - 16, text_w + 2 * pad)
    box_h = line_h * len(lines) + 2 * pad
    box_x = (width - box_w) // 2
    box_y = min(max(int(height * style.y_ratio) - box_h // 2, header_top + header_h + 12), height - margin - box_h)

    if style.box_color is not None:
        odraw.rounded_rectangle(
            [box_x, box_y, box_x + box_w, box_y + box_h],
            radius=max(6, pad),
            fill=_parse_hex_rgba(style.box_color),
        )

    fill_rgba = _parse_hex_rgba(style.text_color)
    stroke_rgba = _parse_hex_rgba(style.stroke_color)
    for idx, line in enumerate(lines):
        lw = odraw.textlength(line, font=cap_font)
        tx = box_x + (box_w - lw) / 2
        ty = box_y + pad + idx * line_h
        odraw.text(
            (tx, ty),
            line,
            font=cap_font,
            fill=fill_rgba,
            stroke_width=cap_stroke_px,
            stroke_fill=stroke_rgba,
        )

    final_img = Image.alpha_composite(canvas, overlay).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.png")
    try:
        final_img.save(tmp_out, format="PNG", compress_level=6)
        os.replace(tmp_out, out_path)
    finally:
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)

    return out_path, _file_sha256(out_path)


# --- Preset Reuse (Single Job & Batch) -----------------------------------------------------------------------


def _preset_payload_for_hash(data: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "sha256"}


def apply_preset_to_job_spec(
    preset: SavedJobPreset,
    job_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deep-merge `preset` into a clean job specification dict without mutating `preset` or `job_overrides`."""
    base_caption_style = preset.caption_style.model_dump()
    base_caption_preset = preset.caption_preset.model_dump() if preset.caption_preset is not None else None
    base_music = preset.music.model_dump() if isinstance(preset.music, MusicFx) else copy.deepcopy(preset.music)
    base_effects = preset.effects.model_dump() if preset.effects is not None else None

    merged: dict[str, Any] = {
        "preset_id": preset.preset_id,
        "template_id": preset.template_id,
        "caption_style": copy.deepcopy(base_caption_style),
        "caption_preset": copy.deepcopy(base_caption_preset),
        "voice": preset.voice,
        "voice_speed": preset.voice_speed,
        "music": copy.deepcopy(base_music),
        "effects": copy.deepcopy(base_effects),
        "transition": preset.transition,
    }

    if not job_overrides:
        return merged

    for key, raw_val in job_overrides.items():
        if key == "preset_id":
            continue
        if raw_val is None:
            continue
        val = copy.deepcopy(raw_val)
        if key == "caption_style":
            if isinstance(val, CaptionStyle):
                merged_style = _coerce_caption_style(val)
            elif isinstance(val, Mapping):
                combined = {**merged["caption_style"], **dict(val)}
                merged_style = _coerce_caption_style(combined)
            else:
                raise PresetValidationError("caption_style override must be a CaptionStyle or mapping")
            merged["caption_style"] = merged_style.model_dump()
        elif key == "caption_preset":
            cp = _coerce_caption_preset(val)
            merged["caption_preset"] = cp.model_dump() if cp is not None else None
        elif key == "voice":
            v, _ = _validate_voice_and_speed(val, merged["voice_speed"])
            merged["voice"] = v
        elif key == "voice_speed":
            _, sp = _validate_voice_and_speed(merged["voice"], val)
            merged["voice_speed"] = sp
        elif key == "music":
            mus = _coerce_music(val)
            merged["music"] = mus.model_dump() if isinstance(mus, MusicFx) else mus
        elif key == "effects":
            fx = _coerce_effects_spec(val)
            merged["effects"] = fx.model_dump() if fx is not None else None
        elif key == "transition":
            merged["transition"] = _validate_transition(val)
        elif key == "template_id":
            merged["template_id"] = _validate_create_slug(val, field_name="template_id")
        else:
            merged[key] = val

    return merged


def apply_preset_to_batch_specs(
    preset: SavedJobPreset,
    batch_items: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Apply `preset` independently across each item in `batch_items` with zero cross-item state bleed."""
    if not isinstance(batch_items, Sequence) or isinstance(batch_items, str | bytes) or len(batch_items) == 0:
        raise PresetValidationError("batch_items must be a non-empty sequence of job override mappings")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(batch_items):
        if not isinstance(item, Mapping):
            raise PresetValidationError(f"batch_items[{idx}] must be a mapping")
        out.append(apply_preset_to_job_spec(preset, item))
    return out


# --- Tenant-Isolated Custom Preset & Template Store ----------------------------------------------------------


class CustomPresetStore:
    """Filesystem-backed, tenant-isolated store for saved presets, custom templates, and PNG preview frames."""

    def __init__(
        self,
        storage_root: Path | str,
        *,
        preview_width: int = DEFAULT_PREVIEW_WIDTH,
        preview_height: int = DEFAULT_PREVIEW_HEIGHT,
    ) -> None:
        self._root = Path(storage_root)
        if self._root.exists() and self._root.is_symlink():
            raise CustomPresetNotFoundError("storage root not found")
        self._root.mkdir(parents=True, exist_ok=True)
        self._preview_dims = (preview_width, preview_height)

    @property
    def storage_root(self) -> Path:
        return self._root

    def _coerce_custom_template(self, template: Template | Mapping[str, Any]) -> Template:
        if isinstance(template, Template):
            tpl = Template.model_validate(template.model_dump())
        elif isinstance(template, Mapping):
            raw = dict(template)
            if "id" in raw:
                _validate_create_slug(str(raw["id"]), field_name="template.id")
            try:
                tpl = Template.model_validate(raw)
            except ValidationError as exc:
                raise PresetValidationError(f"invalid custom template: {exc}") from exc
        else:
            raise PresetValidationError("template must be a Template or mapping")

        if tpl.id in TEMPLATES:
            raise PresetValidationError(f"custom template id {tpl.id!r} collides with built-in template")
        if tpl.voice is not None and voices.parse_voice_id(tpl.voice) is None:
            raise PresetValidationError(f"invalid Kokoro voice id on template: {tpl.voice!r}")
        return tpl

    def _template_exists_in_other_tenant(self, caller_tenant_id: str, template_id: str) -> bool:
        tenants_dir = self._root / "tenants"
        if not tenants_dir.is_dir() or tenants_dir.is_symlink():
            return False
        for entry in tenants_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir() or entry.name == caller_tenant_id:
                continue
            cand = entry / "templates" / f"{template_id}.json"
            if cand.exists() or cand.is_symlink():
                return True
        return False

    def _ensure_builtin_entry(self, template: Template) -> CatalogTemplateEntry:
        w, h = self._preview_dims
        preview_path = _check_safe_subpath(
            self._root,
            ("builtin_previews", f"{template.id}.png"),
            create_dirs=True,
        )
        meta_path = _check_safe_subpath(
            self._root,
            ("builtin_previews", f"{template.id}.json"),
            create_dirs=True,
        )
        if preview_path.is_file() and meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expected_sha = str(meta["preview_sha256"])
                dims = tuple(meta["preview_dimensions"])
                actual_sha = _file_sha256(preview_path)
                if dims == (w, h) and hmac.compare_digest(actual_sha, expected_sha):
                    return CatalogTemplateEntry(
                        id=template.id,
                        origin="builtin",
                        tenant_id=None,
                        template=template,
                        preview_frame_path=str(preview_path),
                        preview_sha256=actual_sha,
                        preview_dimensions=(w, h),
                    )
            except (OSError, ValueError, KeyError, TypeError):
                pass

        _, sha_hex = render_template_preview_frame(template, preview_path, width=w, height=h)
        _atomic_write_json(
            meta_path,
            {
                "id": template.id,
                "preview_sha256": sha_hex,
                "preview_dimensions": [w, h],
            },
        )
        return CatalogTemplateEntry(
            id=template.id,
            origin="builtin",
            tenant_id=None,
            template=template,
            preview_frame_path=str(preview_path),
            preview_sha256=sha_hex,
            preview_dimensions=(w, h),
        )

    def _load_verified_custom_template(self, tenant_id: str, template_id: str) -> CatalogTemplateEntry:
        manifest_path = _check_safe_subpath(
            self._root,
            ("tenants", tenant_id, "templates", f"{template_id}.json"),
            create_dirs=False,
        )
        if not manifest_path.is_file():
            raise CustomPresetNotFoundError("template not found")
        preview_path = _check_safe_subpath(
            self._root,
            ("tenants", tenant_id, "previews", f"{template_id}.png"),
            create_dirs=False,
        )
        if not preview_path.is_file():
            raise CustomPresetNotFoundError("template preview not found")

        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            stored_manifest_sha = str(raw["manifest_sha256"])
            core = {k: v for k, v in raw.items() if k != "manifest_sha256"}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CustomPresetNotFoundError("template not found") from exc

        if not hmac.compare_digest(_canonical_sha256(core), stored_manifest_sha):
            raise CustomPresetNotFoundError("template not found")
        if core.get("tenant_id") != tenant_id or core.get("id") != template_id:
            raise CustomPresetNotFoundError("template not found")

        expected_png_sha = str(core.get("preview_sha256", ""))
        actual_png_sha = _file_sha256(preview_path)
        if not expected_png_sha or not hmac.compare_digest(actual_png_sha, expected_png_sha):
            raise CustomPresetNotFoundError("template preview not found")

        try:
            tpl = Template.model_validate(core["template"])
            dims_raw = core["preview_dimensions"]
            dims = (int(dims_raw[0]), int(dims_raw[1]))
            return CatalogTemplateEntry(
                id=tpl.id,
                origin="tenant",
                tenant_id=tenant_id,
                template=tpl,
                preview_frame_path=str(preview_path),
                preview_sha256=actual_png_sha,
                preview_dimensions=dims,
            )
        except (ValidationError, KeyError, ValueError, TypeError, IndexError) as exc:
            raise CustomPresetNotFoundError("template not found") from exc

    # --- Custom Template CRUD & Unified Catalog --------------------------------------------------------------

    def create_custom_template(
        self,
        tenant_id: str,
        template: Template | Mapping[str, Any],
    ) -> CatalogTemplateEntry:
        clean_tenant = _validate_tenant_id(tenant_id)
        tpl = self._coerce_custom_template(template)

        manifest_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "templates", f"{tpl.id}.json"),
            create_dirs=True,
        )
        if manifest_path.exists():
            raise CustomTemplateConflictError(f"custom template {tpl.id!r} already exists for tenant")

        preview_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "previews", f"{tpl.id}.png"),
            create_dirs=True,
        )
        w, h = (self._preview_dims[1], self._preview_dims[0]) if tpl.is_landscape else self._preview_dims
        _, png_sha = render_template_preview_frame(tpl, preview_path, width=w, height=h)

        core_manifest: dict[str, Any] = {
            "id": tpl.id,
            "tenant_id": clean_tenant,
            "template": tpl.model_dump(mode="json"),
            "preview_sha256": png_sha,
            "preview_dimensions": [w, h],
            "created_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
        }
        full_manifest = {**core_manifest, "manifest_sha256": _canonical_sha256(core_manifest)}
        _atomic_write_json(manifest_path, full_manifest)

        return CatalogTemplateEntry(
            id=tpl.id,
            origin="tenant",
            tenant_id=clean_tenant,
            template=tpl,
            preview_frame_path=str(preview_path),
            preview_sha256=png_sha,
            preview_dimensions=(w, h),
        )

    def update_custom_template(
        self,
        tenant_id: str,
        template_id: str,
        updates: Mapping[str, Any],
    ) -> CatalogTemplateEntry:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_id = _validate_lookup_slug(template_id)
        if clean_id in TEMPLATES:
            raise PresetValidationError(f"cannot modify built-in template {clean_id!r}")

        existing = self._load_verified_custom_template(clean_tenant, clean_id)
        if not isinstance(updates, Mapping):
            raise PresetValidationError("updates must be a mapping")
        if "id" in updates and updates["id"] != clean_id:
            raise PresetValidationError("custom template id cannot be changed after creation")

        merged_raw = existing.template.model_dump(mode="json")
        for key, val in updates.items():
            if key == "caption_style" and isinstance(val, Mapping):
                merged_raw["caption_style"] = {**merged_raw["caption_style"], **dict(val)}
            else:
                merged_raw[key] = copy.deepcopy(val)
        updated_tpl = self._coerce_custom_template(merged_raw)

        manifest_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "templates", f"{clean_id}.json"),
            create_dirs=False,
        )
        old_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        preview_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "previews", f"{clean_id}.png"),
            create_dirs=True,
        )
        w, h = (self._preview_dims[1], self._preview_dims[0]) if updated_tpl.is_landscape else self._preview_dims
        _, png_sha = render_template_preview_frame(updated_tpl, preview_path, width=w, height=h)

        core_manifest: dict[str, Any] = {
            "id": clean_id,
            "tenant_id": clean_tenant,
            "template": updated_tpl.model_dump(mode="json"),
            "preview_sha256": png_sha,
            "preview_dimensions": [w, h],
            "created_at": str(old_raw.get("created_at", _utc_now_iso())),
            "updated_at": _utc_now_iso(),
        }
        full_manifest = {**core_manifest, "manifest_sha256": _canonical_sha256(core_manifest)}
        _atomic_write_json(manifest_path, full_manifest)

        return CatalogTemplateEntry(
            id=clean_id,
            origin="tenant",
            tenant_id=clean_tenant,
            template=updated_tpl,
            preview_frame_path=str(preview_path),
            preview_sha256=png_sha,
            preview_dimensions=(w, h),
        )

    def delete_custom_template(self, tenant_id: str, template_id: str) -> None:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_id = _validate_lookup_slug(template_id)
        if clean_id in TEMPLATES:
            raise CustomPresetNotFoundError("custom template not found")

        self._load_verified_custom_template(clean_tenant, clean_id)
        manifest_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "templates", f"{clean_id}.json"),
            create_dirs=False,
        )
        preview_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "previews", f"{clean_id}.png"),
            create_dirs=False,
        )
        manifest_path.unlink(missing_ok=True)
        preview_path.unlink(missing_ok=True)

    def list_template_catalog(self, tenant_id: str) -> list[CatalogTemplateEntry]:
        clean_tenant = _validate_tenant_id(tenant_id)
        entries: list[CatalogTemplateEntry] = [self._ensure_builtin_entry(tpl) for tpl in TEMPLATES.values()]

        tenant_tpl_dir = self._root / "tenants" / clean_tenant / "templates"
        if tenant_tpl_dir.exists():
            safe_dir = _check_safe_subpath(
                self._root,
                ("tenants", clean_tenant, "templates"),
                create_dirs=False,
            )
            for p in sorted(safe_dir.glob("*.json")):
                if p.name.startswith("."):
                    continue
                tpl_id = _validate_lookup_slug(p.stem)
                entries.append(self._load_verified_custom_template(clean_tenant, tpl_id))
        return entries

    def get_catalog_template(self, tenant_id: str, template_id: str) -> CatalogTemplateEntry:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_id = _validate_lookup_slug(template_id)
        if clean_id in TEMPLATES:
            return self._ensure_builtin_entry(TEMPLATES[clean_id])
        return self._load_verified_custom_template(clean_tenant, clean_id)

    def get_template_preview_frame(self, tenant_id: str, template_id: str) -> Path:
        entry = self.get_catalog_template(tenant_id, template_id)
        return Path(entry.preview_frame_path)

    def _resolve_template_for_preset_write(self, tenant_id: str, template_id: str) -> Template:
        clean_id = _validate_create_slug(template_id, field_name="template_id")
        if clean_id in TEMPLATES:
            return TEMPLATES[clean_id]
        manifest_cand = self._root / "tenants" / tenant_id / "templates" / f"{clean_id}.json"
        if manifest_cand.exists() or manifest_cand.is_symlink():
            return self._load_verified_custom_template(tenant_id, clean_id).template
        if self._template_exists_in_other_tenant(tenant_id, clean_id):
            raise CustomPresetNotFoundError("template not found")
        raise PresetValidationError(f"unknown template_id {clean_id!r}")

    # --- Saved Job Presets CRUD & Job Extraction -------------------------------------------------------------

    def _load_verified_preset(self, tenant_id: str, preset_id: str) -> SavedJobPreset:
        preset_path = _check_safe_subpath(
            self._root,
            ("tenants", tenant_id, "presets", f"{preset_id}.json"),
            create_dirs=False,
        )
        if not preset_path.is_file():
            raise CustomPresetNotFoundError("preset not found")

        try:
            raw = json.loads(preset_path.read_text(encoding="utf-8"))
            stored_sha = str(raw["sha256"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CustomPresetNotFoundError("preset not found") from exc

        expected_sha = _canonical_sha256(_preset_payload_for_hash(raw))
        if not hmac.compare_digest(stored_sha, expected_sha):
            raise CustomPresetNotFoundError("preset not found")
        if raw.get("tenant_id") != tenant_id or raw.get("preset_id") != preset_id:
            raise CustomPresetNotFoundError("preset not found")

        try:
            return SavedJobPreset.model_validate(raw)
        except ValidationError as exc:
            raise CustomPresetNotFoundError("preset not found") from exc

    def create_preset(
        self,
        tenant_id: str,
        *,
        name: str,
        template_id: str = DEFAULT_TEMPLATE,
        caption_style: CaptionStyle | Mapping[str, Any] | None = None,
        caption_preset: CaptionPreset | Mapping[str, Any] | None = None,
        voice: str | None = None,
        voice_speed: float = 1.0,
        music: MusicFx | Mapping[str, Any] | str | None = None,
        effects: EffectsSpec | Mapping[str, Any] | None = None,
        transition: Xfade | str | None = None,
        description: str = "",
        preset_id: str | None = None,
        source_job_id: str | None = None,
    ) -> SavedJobPreset:
        clean_tenant = _validate_tenant_id(tenant_id)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise PresetValidationError("preset name must be 1..80 non-blank characters")
        clean_name = name.strip()
        if not isinstance(description, str) or len(description) > 400:
            raise PresetValidationError("description must be <= 400 characters")

        resolved_tpl = self._resolve_template_for_preset_write(clean_tenant, template_id)

        eff_caption_style = (
            _coerce_caption_style(caption_style)
            if caption_style is not None
            else CaptionStyle.model_validate(resolved_tpl.caption_style.model_dump())
        )
        eff_caption_preset = _coerce_caption_preset(caption_preset)
        eff_voice_candidate = voice if voice is not None else resolved_tpl.voice
        eff_voice, eff_speed = _validate_voice_and_speed(eff_voice_candidate, voice_speed)
        eff_music = _coerce_music(music)
        eff_effects = (
            _coerce_effects_spec(effects)
            if effects is not None
            else (EffectsSpec.model_validate(resolved_tpl.effects.model_dump()) if resolved_tpl.effects else None)
        )
        eff_transition = _validate_transition(transition) if transition is not None else resolved_tpl.transition

        final_id = (
            _validate_create_slug(preset_id, field_name="preset_id")
            if preset_id is not None
            else _slugify_name(clean_name)
        )
        preset_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "presets", f"{final_id}.json"),
            create_dirs=True,
        )
        if preset_path.exists():
            raise PresetValidationError(f"preset_id {final_id!r} already exists")

        now_iso = _utc_now_iso()
        raw_payload: dict[str, Any] = {
            "preset_id": final_id,
            "tenant_id": clean_tenant,
            "name": clean_name,
            "description": description,
            "source_job_id": source_job_id,
            "created_at": now_iso,
            "updated_at": now_iso,
            "template_id": resolved_tpl.id,
            "caption_style": eff_caption_style.model_dump(mode="json"),
            "caption_preset": eff_caption_preset.model_dump(mode="json") if eff_caption_preset else None,
            "voice": eff_voice,
            "voice_speed": eff_speed,
            "music": eff_music.model_dump(mode="json") if isinstance(eff_music, MusicFx) else eff_music,
            "effects": eff_effects.model_dump(mode="json") if eff_effects else None,
            "transition": eff_transition,
        }
        digest = _canonical_sha256(raw_payload)
        stored = {**raw_payload, "sha256": digest}
        _atomic_write_json(preset_path, stored)
        return SavedJobPreset.model_validate(stored)

    def save_preset_from_job(
        self,
        tenant_id: str,
        *,
        job_dir: Path | str,
        name: str,
        description: str = "",
        job_meta: Mapping[str, Any] | None = None,
        preset_id: str | None = None,
    ) -> SavedJobPreset:
        """Extract reusable creative settings from a tenant-owned job directory and persist as a preset."""
        clean_tenant = _validate_tenant_id(tenant_id)
        jdir = Path(job_dir)
        if "\x00" in str(jdir) or ".." in jdir.parts:
            raise CustomPresetNotFoundError("job not found")
        if jdir.is_symlink() or not jdir.exists() or not jdir.is_dir():
            raise CustomPresetNotFoundError("job not found")

        # Reject any symlink component inside storage_root or on job files.
        resolved_root = self._root.resolve()
        resolved_jdir = jdir.resolve()
        in_tenant_namespace = False
        if resolved_jdir.is_relative_to(resolved_root):
            rel_parts = resolved_jdir.relative_to(resolved_root).parts
            _check_safe_subpath(self._root, rel_parts, create_dirs=False)
            if len(rel_parts) >= 2 and rel_parts[0] == "tenants":
                if rel_parts[1] != clean_tenant:
                    raise CustomPresetNotFoundError("job not found")
                in_tenant_namespace = True

        tl_file = jdir / "timeline.json"
        job_file = jdir / "job.json"
        verify_file = jdir / "verify.json"
        for candidate in (tl_file, job_file, verify_file):
            if candidate.is_symlink():
                raise CustomPresetNotFoundError("job not found")

        disk_job_meta: dict[str, Any] = {}
        if job_file.is_file():
            try:
                disk_job_meta = json.loads(job_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CustomPresetNotFoundError("job not found") from exc

        verify_meta: dict[str, Any] = {}
        if verify_file.is_file():
            try:
                verify_meta = json.loads(verify_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CustomPresetNotFoundError("job not found") from exc

        caller_meta: dict[str, Any] = dict(job_meta) if job_meta is not None else {}

        declared_tenants = [
            str(m["tenant_id"])
            for m in (disk_job_meta, verify_meta, caller_meta)
            if isinstance(m, Mapping) and m.get("tenant_id") is not None
        ]
        if any(t != clean_tenant for t in declared_tenants):
            raise CustomPresetNotFoundError("job not found")
        if not in_tenant_namespace and not declared_tenants:
            raise CustomPresetNotFoundError("job not found")

        if not tl_file.is_file() and not disk_job_meta and not caller_meta:
            raise CustomPresetNotFoundError("job not found")

        tl: Timeline | None = None
        if tl_file.is_file():
            expected_tl_sha = verify_meta.get("timeline_sha256")
            if isinstance(expected_tl_sha, str) and not hmac.compare_digest(_file_sha256(tl_file), expected_tl_sha):
                raise CustomPresetNotFoundError("job not found")
            try:
                tl = Timeline.model_validate(json.loads(tl_file.read_text(encoding="utf-8")))
            except (OSError, ValueError, ValidationError) as exc:
                raise CustomPresetNotFoundError("job not found") from exc

        combined_meta = {**verify_meta, **disk_job_meta, **caller_meta}
        source_job_id = str(combined_meta.get("job_id") or jdir.name)
        template_id = str(combined_meta.get("template_id") or DEFAULT_TEMPLATE)

        # Extract voice & speed from timeline narration Provenance first, then metadata.
        ext_voice: str | None = combined_meta.get("voice")
        ext_speed: float = float(combined_meta.get("voice_speed", 1.0))
        if tl is not None:
            for a_clip in tl.audio():
                prov = tl.asset(a_clip.asset_id).provenance
                if prov.voice is not None:
                    ext_voice = prov.voice
                if prov.speed is not None:
                    ext_speed = float(prov.speed)
                if prov.voice is not None or prov.speed is not None:
                    break

        ext_caption_style = tl.caption_style if tl is not None else combined_meta.get("caption_style")
        ext_caption_preset = tl.caption_preset if tl is not None else combined_meta.get("caption_preset")
        ext_transition = tl.cuts[0].name if (tl is not None and tl.cuts) else combined_meta.get("transition")
        ext_music: MusicFx | Mapping[str, Any] | str | None = (
            tl.effects.music
            if (tl is not None and tl.effects is not None and tl.effects.music is not None)
            else combined_meta.get("music")
        )
        ext_effects = combined_meta.get("effects")

        return self.create_preset(
            clean_tenant,
            name=name,
            description=description,
            template_id=template_id,
            caption_style=ext_caption_style,
            caption_preset=ext_caption_preset,
            voice=ext_voice,
            voice_speed=ext_speed,
            music=ext_music,
            effects=ext_effects,
            transition=ext_transition,
            preset_id=preset_id,
            source_job_id=source_job_id,
        )

    def get_preset(self, tenant_id: str, preset_id: str) -> SavedJobPreset:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_id = _validate_lookup_slug(preset_id)
        return self._load_verified_preset(clean_tenant, clean_id)

    def list_presets(self, tenant_id: str) -> list[SavedJobPreset]:
        clean_tenant = _validate_tenant_id(tenant_id)
        presets_dir = self._root / "tenants" / clean_tenant / "presets"
        if not presets_dir.exists():
            return []
        safe_dir = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "presets"),
            create_dirs=False,
        )
        out: list[SavedJobPreset] = []
        for p in sorted(safe_dir.glob("*.json")):
            if p.name.startswith("."):
                continue
            pid = _validate_lookup_slug(p.stem)
            out.append(self._load_verified_preset(clean_tenant, pid))
        return out

    def delete_preset(self, tenant_id: str, preset_id: str) -> None:
        clean_tenant = _validate_tenant_id(tenant_id)
        clean_id = _validate_lookup_slug(preset_id)
        self._load_verified_preset(clean_tenant, clean_id)
        preset_path = _check_safe_subpath(
            self._root,
            ("tenants", clean_tenant, "presets", f"{clean_id}.json"),
            create_dirs=False,
        )
        preset_path.unlink(missing_ok=True)

    def apply_preset(
        self,
        tenant_id: str,
        preset_id: str,
        job_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        preset = self.get_preset(tenant_id, preset_id)
        spec = apply_preset_to_job_spec(preset, job_overrides)
        self.get_catalog_template(tenant_id, spec["template_id"])
        return spec

    def apply_preset_to_batch(
        self,
        tenant_id: str,
        preset_id: str,
        batch_items: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        preset = self.get_preset(tenant_id, preset_id)
        specs = apply_preset_to_batch_specs(preset, batch_items)
        for spec in specs:
            self.get_catalog_template(tenant_id, spec["template_id"])
        return specs


# --- End-to-End Render Using Saved Preset & Custom Template --------------------------------------------------


def _render_scene_backdrop_png(
    out_path: Path,
    *,
    width: int,
    height: int,
    backdrop_hex: str,
    accent_hex: str,
    headline: str,
    scene_index: int,
) -> Path:
    br, bg, bb, _ = _parse_hex_rgba(backdrop_hex)
    ar, ag, ab, _ = _parse_hex_rgba(accent_hex)

    grad = Image.new("RGB", (1, height))
    for y in range(height):
        t = y / max(1, height - 1)
        r = max(0, min(255, round(br * (1.0 - 0.35 * t) + 8 * t)))
        g = max(0, min(255, round(bg * (1.0 - 0.35 * t) + 12 * t)))
        b = max(0, min(255, round(bb * (1.0 - 0.35 * t) + 20 * t)))
        grad.putpixel((0, y), (r, g, b))
    img = grad.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")
    draw = ImageDraw.Draw(img)

    # Subtle accent frame + upper editorial headline clear of center (540, 500) & lower caption band.
    margin = max(24, width // 18)
    draw.rounded_rectangle(
        [margin, margin, width - margin, height - margin],
        radius=max(16, width // 28),
        outline=(ar, ag, ab, 128),
        width=4,
    )
    label = headline.strip() or f"SCENE {scene_index + 1}"
    font_sz = max(24, round(width * 0.046))
    font = ImageFont.truetype(str(FONT_PATH), font_sz)
    pill_y = margin + max(28, height // 28)
    tw = int(draw.textlength(label, font=font))
    pill_w = min(width - 4 * margin, tw + 56)
    pill_x = (width - pill_w) // 2
    pill_h = font_sz + 28
    draw.rounded_rectangle(
        [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
        radius=pill_h // 2,
        fill=(10, 14, 26, 192),
        outline=(ar, ag, ab, 200),
        width=2,
    )
    draw.text((width / 2, pill_y + pill_h / 2), label, font=font, fill=(ar, ag, ab, 255), anchor="mm")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out_path, format="PNG")
    return out_path


def _synthesize_narration_wav(
    out_path: Path,
    *,
    duration_ms: int,
    text: str,
    voice: str | None,
    voice_speed: float,
) -> Path:
    sr = 44100
    total_samples = max(1, round(sr * duration_ms / 1000.0))
    words = [w for w in text.split() if w] or ["scene"]
    seed = hashlib.sha256(f"{voice or 'default'}:{text}".encode()).digest()
    base_f0 = 165.0 + (seed[0] % 55) * (0.9 + 0.1 * voice_speed)

    span = duration_ms / max(1, len(words))
    bursts: list[tuple[float, float, float]] = []
    for idx, _ in enumerate(words):
        s_s = (idx * span + span * 0.08) / 1000.0
        e_s = ((idx + 1) * span - span * 0.12) / 1000.0
        f0 = base_f0 * (1.0 + 0.04 * ((idx % 3) - 1))
        bursts.append((s_s, max(s_s + 0.04, e_s), f0))

    pcm = bytearray()
    for i in range(total_samples):
        t = i / sr
        val_f = 0.0
        for s_s, e_s, f0 in bursts:
            if s_s <= t <= e_s:
                u = (t - s_s) / (e_s - s_s)
                env = math.sin(math.pi * u) ** 0.7
                val_f = (
                    env
                    * 0.38
                    * (
                        0.6 * math.sin(2.0 * math.pi * f0 * t)
                        + 0.28 * math.sin(2.0 * math.pi * 2.0 * f0 * t)
                        + 0.12 * math.sin(2.0 * math.pi * 3.0 * f0 * t)
                    )
                )
                break
        sample = max(-32767, min(32767, int(val_f * 32767)))
        pcm += struct.pack("<hh", sample, sample)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return out_path


def _build_scene_captions(
    text: str,
    *,
    scene_start_ms: int,
    scene_duration_ms: int,
    words_per_caption: int,
) -> list[Caption]:
    words = [w for w in text.strip().split() if w]
    if not words:
        return []
    groups = [words[i : i + words_per_caption] for i in range(0, len(words), words_per_caption)]
    usable_ms = max(240, scene_duration_ms - 160)
    base_start = scene_start_ms + min(80, (scene_duration_ms - usable_ms) // 2)
    per_group_ms = max(120, usable_ms // len(groups))

    cues: list[Caption] = []
    for g_idx, grp in enumerate(groups):
        g_start = base_start + g_idx * per_group_ms
        g_end = base_start + usable_ms if g_idx == len(groups) - 1 else base_start + (g_idx + 1) * per_group_ms
        g_dur = max(80, min(g_end - g_start, scene_start_ms + scene_duration_ms - g_start))
        word_span = max(20, g_dur // len(grp))
        timed_words: list[CaptionWord] = []
        for w_idx, token in enumerate(grp):
            w_start = g_start + w_idx * word_span
            w_end = g_start + g_dur if w_idx == len(grp) - 1 else g_start + (w_idx + 1) * word_span
            timed_words.append(CaptionWord(text=token[:100], start_ms=w_start, end_ms=max(w_start + 1, w_end)))
        cues.append(
            Caption(
                text=" ".join(grp)[:200],
                start_ms=g_start,
                duration_ms=g_dur,
                words=timed_words,
            )
        )
    return cues


def render_job_from_preset(
    store: CustomPresetStore,
    *,
    tenant_id: str,
    preset_id: str,
    scenes: Sequence[PresetSceneInput | Mapping[str, Any]],
    job_dir: Path | str,
    work_dir: Path | str | None = None,
    job_overrides: Mapping[str, Any] | None = None,
    music_wav_path: Path | str | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    timeout_s: int = 300,
) -> PresetRenderResult:
    """Build a canonical Timeline from a tenant's saved preset + catalog template and render playable MP4."""
    preset = store.get_preset(tenant_id, preset_id)
    effective = apply_preset_to_job_spec(preset, job_overrides)
    template_entry = store.get_catalog_template(tenant_id, str(effective["template_id"]))
    template = template_entry.template

    if not scenes:
        raise PresetValidationError("scenes must contain at least one scene")

    parsed_scenes: list[PresetSceneInput] = []
    for raw_scene in scenes:
        try:
            parsed_scenes.append(
                raw_scene
                if isinstance(raw_scene, PresetSceneInput)
                else PresetSceneInput.model_validate(dict(raw_scene))
            )
        except ValidationError as exc:
            raise PresetValidationError(f"invalid scene input: {exc}") from exc

    jdir = Path(job_dir)
    if jdir.exists() and jdir.is_symlink():
        raise CustomPresetNotFoundError("job directory not found")
    jdir.mkdir(parents=True, exist_ok=True)
    assets_dir = jdir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    actual_work_dir = Path(work_dir) if work_dir is not None else (jdir / "_work")
    actual_work_dir.mkdir(parents=True, exist_ok=True)

    eff_caption_style = CaptionStyle.model_validate(effective["caption_style"])
    eff_caption_preset = (
        CaptionPreset.model_validate(effective["caption_preset"])
        if effective.get("caption_preset") is not None
        else None
    )
    eff_voice: str | None = effective.get("voice")
    eff_speed: float = float(effective.get("voice_speed", 1.0))
    eff_transition: Xfade = _validate_transition(str(effective.get("transition", template.transition)))

    tl_assets: list[Asset] = []
    tl_items: list[Any] = []
    tl_cuts: list[CutFx] = []
    cursor_ms = 0

    for idx, sc in enumerate(parsed_scenes):
        if sc.duration_ms is not None:
            dur_ms = sc.duration_ms
        else:
            w_count = max(1, len(sc.narration_text.split()))
            pace_wpm = max(80.0, template.tts_words_per_minute * eff_speed)
            dur_ms = max(1200, round(w_count / pace_wpm * 60_000) + template.tail_ms)

        if idx > 0:
            cut_dur = max(100, min(500, dur_ms // 3))
            tl_cuts.append(CutFx(at_ms=cursor_ms, name=eff_transition, duration_ms=cut_dur))

        vis_id = f"scene_{idx:02d}_vis"
        if sc.visual_path is not None:
            src_vis = Path(sc.visual_path)
            if not src_vis.is_file() or src_vis.is_symlink():
                raise PresetValidationError(f"scene {idx} visual_path does not exist")
            ext = src_vis.suffix.lower() or ".png"
            vis_rel = f"assets/{vis_id}{ext}"
            dst_vis = jdir / vis_rel
            shutil.copy2(src_vis, dst_vis)
            vis_kind: Literal["image", "video"] = "video" if ext in {".mp4", ".mov", ".webm", ".mkv"} else "image"
        else:
            vis_rel = f"assets/{vis_id}.png"
            dst_vis = _render_scene_backdrop_png(
                jdir / vis_rel,
                width=width,
                height=height,
                backdrop_hex=sc.backdrop_color,
                accent_hex=sc.accent_color,
                headline=sc.headline,
                scene_index=idx,
            )
            vis_kind = "image"

        tl_assets.append(
            Asset(
                id=vis_id,
                kind=vis_kind,
                path=vis_rel,
                sha256=_file_sha256(dst_vis),
                provenance=Provenance(source="preset", license="tenant-owned"),
            )
        )
        motion: Motion = sc.motion if sc.motion is not None else template.motion_for(idx)
        tl_items.append(
            VisualClip(
                asset_id=vis_id,
                start_ms=cursor_ms,
                duration_ms=dur_ms,
                motion=motion,
            )
        )

        aud_id = f"scene_{idx:02d}_aud"
        aud_rel = f"assets/{aud_id}.wav"
        dst_aud = jdir / aud_rel
        if sc.audio_path is not None:
            src_aud = Path(sc.audio_path)
            if not src_aud.is_file() or src_aud.is_symlink():
                raise PresetValidationError(f"scene {idx} audio_path does not exist")
            shutil.copy2(src_aud, dst_aud)
        else:
            _synthesize_narration_wav(
                dst_aud,
                duration_ms=dur_ms,
                text=sc.narration_text,
                voice=eff_voice,
                voice_speed=eff_speed,
            )

        tl_assets.append(
            Asset(
                id=aud_id,
                kind="audio",
                path=aud_rel,
                sha256=_file_sha256(dst_aud),
                provenance=Provenance(
                    source="preset",
                    license="tenant-owned",
                    engine="preset-synth",
                    voice=eff_voice,
                    speed=eff_speed,
                ),
            )
        )
        tl_items.append(
            AudioClip(
                asset_id=aud_id,
                start_ms=cursor_ms,
                duration_ms=dur_ms,
                gain_db=0.0,
            )
        )

        tl_items.extend(
            _build_scene_captions(
                sc.narration_text,
                scene_start_ms=cursor_ms,
                scene_duration_ms=dur_ms,
                words_per_caption=template.words_per_caption,
            )
        )
        cursor_ms += dur_ms

    # Configure optional ducked MusicFx when music_wav_path is supplied.
    tl_effects: Effects | None = None
    eff_music_cfg = effective.get("music")
    if music_wav_path is not None:
        mpath = Path(music_wav_path)
        if not mpath.is_file() or mpath.is_symlink():
            raise PresetValidationError("music_wav_path must point to an existing regular audio file")
        if isinstance(eff_music_cfg, Mapping):
            mfx = MusicFx.model_validate(eff_music_cfg)
        elif isinstance(eff_music_cfg, str) and eff_music_cfg:
            mfx = MusicFx(
                asset_id=eff_music_cfg,
                offset_ms=0,
                gain_db=template.effects.music_gain_db if template.effects else -18.0,
                duck=template.effects.duck if template.effects else True,
            )
        else:
            mfx = MusicFx(asset_id="preset-music-bed", offset_ms=0, gain_db=-18.0, duck=True)

        music_rel = f"assets/music_{mfx.asset_id}.wav"
        dst_music = jdir / music_rel
        shutil.copy2(mpath, dst_music)
        tl_effects = Effects(
            seed=f"{preset.preset_id}:{jdir.name}",
            assets=[
                EffectAsset(
                    id=mfx.asset_id,
                    kind="music",
                    path=music_rel,
                    sha256=_file_sha256(dst_music),
                    duration_ms=cursor_ms,
                    provenance=Provenance(source="preset", license="tenant-owned"),
                )
            ],
            music=mfx,
        )

    tl = Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=cursor_ms,
        assets=tl_assets,
        items=tl_items,
        caption_style=eff_caption_style,
        effects=tl_effects,
        cuts=tl_cuts,
        caption_preset=eff_caption_preset,
    )

    out_mp4 = jdir / "output.mp4"
    render(
        tl,
        asset_root=jdir,
        work_dir=actual_work_dir,
        out_path=out_mp4,
        timeout_s=timeout_s,
        effects_root=jdir,
    )
    verified = verify_output(out_mp4, tl, tolerance_ms=150)

    timeline_path = jdir / "timeline.json"
    _atomic_write_bytes(
        timeline_path,
        (json.dumps(tl.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    tl_sha = _file_sha256(timeline_path)
    out_sha = _file_sha256(out_mp4)

    job_meta_path = jdir / "job.json"
    _atomic_write_json(
        job_meta_path,
        {
            "job_id": jdir.name,
            "tenant_id": preset.tenant_id,
            "preset_id": preset.preset_id,
            "template_id": template_entry.id,
            "template_origin": template_entry.origin,
            "voice": eff_voice,
            "voice_speed": eff_speed,
            "transition": eff_transition,
            "created_at": _utc_now_iso(),
        },
    )

    verify_path = jdir / "verify.json"
    _atomic_write_json(
        verify_path,
        {
            "job_id": jdir.name,
            "tenant_id": preset.tenant_id,
            "preset_id": preset.preset_id,
            "template_id": template_entry.id,
            "template_origin": template_entry.origin,
            "output_sha256": out_sha,
            "timeline_sha256": tl_sha,
            "probe": verified,
        },
    )

    return PresetRenderResult(
        output_path=out_mp4,
        timeline_path=timeline_path,
        verify_path=verify_path,
        job_meta_path=job_meta_path,
        timeline=tl,
        preset=preset,
        template_entry=template_entry,
        verified=verified,
    )


# --- Module-Level Convenience Wrappers -----------------------------------------------------------------------


def create_preset(
    storage_root: CustomPresetStore | Path | str,
    tenant_id: str,
    **kwargs: Any,
) -> SavedJobPreset:
    store = storage_root if isinstance(storage_root, CustomPresetStore) else CustomPresetStore(storage_root)
    return store.create_preset(tenant_id, **kwargs)


def save_preset_from_job(
    storage_root: CustomPresetStore | Path | str,
    tenant_id: str,
    **kwargs: Any,
) -> SavedJobPreset:
    store = storage_root if isinstance(storage_root, CustomPresetStore) else CustomPresetStore(storage_root)
    return store.save_preset_from_job(tenant_id, **kwargs)


def create_custom_template(
    storage_root: CustomPresetStore | Path | str,
    tenant_id: str,
    template: Template | Mapping[str, Any],
) -> CatalogTemplateEntry:
    store = storage_root if isinstance(storage_root, CustomPresetStore) else CustomPresetStore(storage_root)
    return store.create_custom_template(tenant_id, template)


def list_template_catalog(
    storage_root: CustomPresetStore | Path | str,
    tenant_id: str,
) -> list[CatalogTemplateEntry]:
    store = storage_root if isinstance(storage_root, CustomPresetStore) else CustomPresetStore(storage_root)
    return store.list_template_catalog(tenant_id)


def get_catalog_template(
    storage_root: CustomPresetStore | Path | str,
    tenant_id: str,
    template_id: str,
) -> CatalogTemplateEntry:
    store = storage_root if isinstance(storage_root, CustomPresetStore) else CustomPresetStore(storage_root)
    return store.get_catalog_template(tenant_id, template_id)


def store_for_settings(settings: Any | None = None) -> CustomPresetStore:
    """Open the server's tenant-isolated custom template & preview store rooted under `settings.data_dir`."""
    if settings is None:
        from video_studio.config import get_settings

        settings = get_settings()
    return CustomPresetStore(Path(settings.data_dir) / "custom_presets")


def resolve_template(
    tenant_id: str | uuid.UUID,
    template_id: str,
    *,
    settings: Any | None = None,
) -> Template:
    """Resolve a built-in or tenant custom template.

    Raises `CustomPresetNotFoundError` (404) if `template_id` belongs to another tenant or is unsafe,
    and `PresetValidationError` (422) if `template_id` does not exist anywhere.
    """
    if template_id in TEMPLATES:
        return TEMPLATES[template_id]
    store = store_for_settings(settings)
    return store._resolve_template_for_preset_write(str(tenant_id), template_id)


def template_catalog_entry_dict(entry: CatalogTemplateEntry, *, include_details: bool = False) -> dict[str, Any]:
    """Serialize a `CatalogTemplateEntry` into the REST API template representation."""
    tpl = entry.template
    out: dict[str, Any] = {
        "id": tpl.id,
        "name": tpl.name,
        "description": tpl.description,
        "caption_style": tpl.caption_style.model_dump(mode="json"),
        "voice": tpl.voice,
        "origin": entry.origin,
        "preview_url": f"/v1/templates/{tpl.id}/preview.png",
        "preview_sha256": entry.preview_sha256,
        "preview_dimensions": list(entry.preview_dimensions),
    }
    if include_details:
        out.update(
            {
                "canvas": list(tpl.canvas),
                "orientation": tpl.orientation,
                "aspect_ratio": tpl.aspect_ratio,
                "allows_longform": tpl.allows_longform,
                "max_duration_s": tpl.max_duration_s,
                "motion_pattern": list(tpl.motion_pattern),
                "words_per_caption": tpl.words_per_caption,
                "tts_words_per_minute": tpl.tts_words_per_minute,
                "tail_ms": tpl.tail_ms,
                "transition": tpl.transition,
            }
        )
        if entry.origin == "tenant" and tpl.effects is not None:
            out["effects"] = tpl.effects.model_dump(mode="json")
    return out


__all__ = [
    "CatalogTemplateEntry",
    "CustomPresetNotFoundError",
    "CustomPresetStore",
    "CustomTemplateConflictError",
    "CustomTemplateEntry",
    "PresetRenderResult",
    "PresetSceneInput",
    "PresetValidationError",
    "SavedJobPreset",
    "apply_preset_to_batch_specs",
    "apply_preset_to_job_spec",
    "create_custom_template",
    "create_preset",
    "get_catalog_template",
    "list_template_catalog",
    "render_job_from_preset",
    "render_template_preview_frame",
    "resolve_template",
    "save_preset_from_job",
    "store_for_settings",
    "template_catalog_entry_dict",
]
