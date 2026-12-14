"""YAML channel brand-kit loader & importer for Studio tenant brand kits (G85).

Reads both standalone ``brand_kit.yaml`` files and nested ``brand_kit:`` / ``brand:`` blocks
inside Aividio channel profile YAMLs (such as ``default.yml`` and ``spiritrising.yml``),
preserving independent logo and watermark placement/opacity, color palette, font names,
intro/outro clip references, and styled lower-third defaults.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from video_studio.brand_kit import (
    BrandClipInput,
    BrandColorsSpec,
    BrandFontInput,
    BrandKit,
    BrandKitValidationError,
    LogoWatermarkInput,
    LowerThirdPosition,
    LowerThirdStyleSpec,
    WatermarkPosition,
    normalize_lower_third_position,
    normalize_watermark_position,
    upsert_brand_kit,
)
from video_studio.timeline import Provenance


@dataclass(frozen=True)
class ParsedBrandKitYaml:
    """Normalized representation of a YAML brand kit before asset ingestion."""

    name: str = "Channel Brand Kit"
    slug: str | None = None
    logo_path: str | None = None
    logo_position: WatermarkPosition = "top-right"
    logo_opacity: float = 0.8
    logo_scale: float = 0.1
    watermark_path: str | None = None
    watermark_position: WatermarkPosition = "bottom-right"
    watermark_opacity: float = 0.3
    watermark_scale: float = 0.08
    colors: BrandColorsSpec = field(default_factory=BrandColorsSpec)
    heading_font: str = "Montserrat-Bold"
    body_font: str = "Open Sans"
    caption_font: str = "Montserrat-Bold"
    intro_video_path: str | None = None
    outro_video_path: str | None = None
    lower_third: LowerThirdStyleSpec = field(default_factory=LowerThirdStyleSpec)
    raw: dict[str, Any] = field(default_factory=dict)


def _parse_yaml_int(raw: Any, field_name: str, *, default: int, lo: int, hi: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise BrandKitValidationError(f"{field_name} must be an integer in {lo}..{hi}")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise BrandKitValidationError(f"{field_name} must be an integer in {lo}..{hi}")
        val = int(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise BrandKitValidationError(f"{field_name} must be an integer in {lo}..{hi}")
        try:
            val = int(cleaned)
        except ValueError as exc:
            raise BrandKitValidationError(f"{field_name} must be an integer in {lo}..{hi} (got {raw!r})") from exc
    else:
        raise BrandKitValidationError(f"{field_name} must be an integer in {lo}..{hi}")
    if not (lo <= val <= hi):
        raise BrandKitValidationError(f"{field_name} must be in {lo}..{hi} (got {val})")
    return val


def _parse_yaml_float(raw: Any, field_name: str, *, default: float, lo: float, hi: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise BrandKitValidationError(f"{field_name} must be a number in {lo}..{hi}")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise BrandKitValidationError(f"{field_name} must be a number in {lo}..{hi} (got {raw!r})") from exc
    if not math.isfinite(val):
        raise BrandKitValidationError(f"{field_name} must be a finite number in {lo}..{hi}")
    if not (lo <= val <= hi):
        raise BrandKitValidationError(f"{field_name} must be in {lo}..{hi} (got {val})")
    return val


def _require_optional_mapping(raw: Any, field_name: str) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise BrandKitValidationError(f"{field_name} must be a YAML mapping")
    return raw


def parse_brand_kit_yaml_dict(
    data: Mapping[str, Any],
    *,
    name: str | None = None,
    slug: str | None = None,
) -> ParsedBrandKitYaml:
    """Parse a standalone ``brand_kit.yaml`` dict OR a channel YAML with ``brand_kit`` / ``brand`` keys."""
    if not isinstance(data, Mapping):
        raise BrandKitValidationError("brand kit YAML must be a mapping")

    # Extract nested brand_kit / brand block when reading a full channel profile YAML
    if isinstance(data.get("brand_kit"), Mapping):
        kit_block: dict[str, Any] = dict(data["brand_kit"])
        inferred_name = name or str(data.get("name") or "Channel Brand Kit")
    elif isinstance(data.get("brand"), Mapping):
        brand_block = data["brand"]
        kit_block = {
            "logo_path": brand_block.get("logo") or brand_block.get("logo_path"),
            "watermark_path": brand_block.get("watermark") or brand_block.get("watermark_path"),
            **{k: v for k, v in brand_block.items() if k not in ("logo", "watermark")},
        }
        inferred_name = name or str(data.get("name") or "Channel Brand Kit")
    else:
        kit_block = dict(data)
        inferred_name = name or str(kit_block.get("name") or "Channel Brand Kit")

    colors_raw = _require_optional_mapping(kit_block.get("colors"), "colors")
    fonts_raw = _require_optional_mapping(kit_block.get("fonts"), "fonts")
    if "lower_third_style" in kit_block and kit_block.get("lower_third_style") is not None:
        lt_raw = _require_optional_mapping(kit_block.get("lower_third_style"), "lower_third_style")
    else:
        lt_raw = _require_optional_mapping(kit_block.get("lower_third"), "lower_third")

    # Map legacy colors (primary, secondary, accent, background, text) into BrandColorsSpec
    text_col = str(colors_raw.get("text") or colors_raw.get("primary") or "#FFFFFF")
    stroke_col = str(colors_raw.get("secondary") or "#000000")
    highlight_col = str(colors_raw.get("accent") or "#FFE14D")
    box_col_raw = colors_raw.get("background")
    box_col = str(box_col_raw) if isinstance(box_col_raw, str) and box_col_raw.startswith("#") else "#000000A0"
    colors = BrandColorsSpec(
        primary_text_color=text_col,
        stroke_color=stroke_col,
        box_color=box_col,
        highlight_color=highlight_col,
    ).validate()

    lt_pos: LowerThirdPosition = normalize_lower_third_position(str(lt_raw.get("position") or "bottom-left"))
    lower_third = LowerThirdStyleSpec(
        bg_color=str(lt_raw.get("bg_color") or "#000000CC"),
        text_color=str(lt_raw.get("text_color") or "#FFFFFF"),
        font_name=str(lt_raw.get("font") or lt_raw.get("font_name") or "Montserrat-Bold"),
        font_size=_parse_yaml_int(lt_raw.get("font_size"), "lower_third_style.font_size", default=36, lo=14, hi=120),
        position=lt_pos,
        padding=_parse_yaml_int(lt_raw.get("padding"), "lower_third_style.padding", default=20, lo=0, hi=100),
        margin_bottom=_parse_yaml_int(
            lt_raw.get("margin_bottom"), "lower_third_style.margin_bottom", default=80, lo=0, hi=400
        ),
    ).validate()

    logo_path = str(kit_block["logo_path"]) if kit_block.get("logo_path") else None
    watermark_path = str(kit_block["watermark_path"]) if kit_block.get("watermark_path") else None
    intro_path = str(kit_block["intro_video_path"]) if kit_block.get("intro_video_path") else None
    outro_path = str(kit_block["outro_video_path"]) if kit_block.get("outro_video_path") else None

    return ParsedBrandKitYaml(
        name=inferred_name,
        slug=slug,
        logo_path=logo_path,
        logo_position=normalize_watermark_position(str(kit_block.get("logo_position") or "top-right")),
        logo_opacity=_parse_yaml_float(kit_block.get("logo_opacity"), "logo_opacity", default=0.8, lo=0.05, hi=1.0),
        logo_scale=_parse_yaml_float(kit_block.get("logo_scale"), "logo_scale", default=0.1, lo=0.05, hi=0.40),
        watermark_path=watermark_path,
        watermark_position=normalize_watermark_position(
            str(kit_block.get("watermark_position") or "bottom-right"),
            default="bottom-right",
        ),
        watermark_opacity=_parse_yaml_float(
            kit_block.get("watermark_opacity"), "watermark_opacity", default=0.3, lo=0.05, hi=1.0
        ),
        watermark_scale=_parse_yaml_float(
            kit_block.get("watermark_scale"), "watermark_scale", default=0.08, lo=0.05, hi=0.40
        ),
        colors=colors,
        heading_font=str(fonts_raw.get("heading") or "Montserrat-Bold"),
        body_font=str(fonts_raw.get("body") or "Open Sans"),
        caption_font=str(fonts_raw.get("caption") or "Montserrat-Bold"),
        intro_video_path=intro_path,
        outro_video_path=outro_path,
        lower_third=lower_third,
        raw=dict(data),
    )


def load_brand_kit_yaml_file(
    path: str | Path, *, name: str | None = None, slug: str | None = None
) -> ParsedBrandKitYaml:
    """Load and parse a YAML brand kit (or channel profile YAML) from disk."""
    yaml_path = Path(path)
    if not yaml_path.is_file():
        raise FileNotFoundError(f"Brand kit YAML not found: {yaml_path}")
    loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, Mapping):
        raise BrandKitValidationError("brand kit YAML root must be a mapping")
    return parse_brand_kit_yaml_dict(loaded, name=name or yaml_path.stem, slug=slug)


def _resolve_asset_path(raw_path: str, base_dir: Path | None) -> Path:
    candidate = Path(raw_path)
    if base_dir is not None:
        joined = candidate if candidate.is_absolute() else (base_dir / candidate)
        if joined.is_symlink():
            raise BrandKitValidationError(f"asset path {raw_path!r} cannot be a symlink")
        resolved = joined.resolve()
        root = base_dir.resolve()
        if not resolved.is_relative_to(root):
            raise BrandKitValidationError(f"asset path {raw_path!r} escapes base_dir")
        return resolved
    if candidate.is_symlink():
        raise BrandKitValidationError(f"asset path {raw_path!r} cannot be a symlink")
    return candidate


def validate_brand_kit_yaml(parsed: ParsedBrandKitYaml, *, base_dir: Path | None = None) -> list[str]:
    """Check that all referenced asset paths in *parsed* stay within *base_dir* and exist on disk."""
    issues: list[str] = []
    for label, raw in (
        ("Logo", parsed.logo_path),
        ("Watermark", parsed.watermark_path),
        ("Intro video", parsed.intro_video_path),
        ("Outro video", parsed.outro_video_path),
    ):
        if not raw:
            continue
        try:
            resolved = _resolve_asset_path(raw, base_dir)
        except BrandKitValidationError as exc:
            issues.append(f"{label}: {exc}")
            continue
        if not resolved.is_file():
            issues.append(f"{label} file not found: {raw}")
    return issues


def _resolve_brand_font_input(
    font_name: str,
    *,
    base_dir: Path | None,
    allow_local_assets: bool,
) -> BrandFontInput | None:
    cleaned = str(font_name or "").strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.endswith((".ttf", ".otf")) or "/" in cleaned or "\\" in cleaned:
        if not allow_local_assets:
            raise BrandKitValidationError("local filesystem font paths are not allowed in inline YAML imports")
        font_p = _resolve_asset_path(cleaned, base_dir)
        if not font_p.is_file():
            return None
        return BrandFontInput(
            data=font_p,
            filename=font_p.name,
            provenance=Provenance(source="brand-kit-yaml", license="customer-owned"),
        )
    from video_studio.caption_presets import bundled_font_license, resolve_bundled_font_path

    resolved = resolve_bundled_font_path(cleaned)
    if not resolved.is_file():
        return None
    return BrandFontInput(
        data=resolved,
        filename=resolved.name,
        provenance=Provenance(source="bundled-font", license=bundled_font_license(resolved)),
    )


def import_brand_kit_from_yaml(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    yaml_source: str | Path | Mapping[str, Any] | ParsedBrandKitYaml,
    base_dir: Path | None = None,
    name: str | None = None,
    slug: str | None = None,
    is_default: bool = False,
    strict_assets: bool = False,
    allow_local_assets: bool = True,
) -> BrandKit:
    """Import a YAML brand kit (or channel profile's brand block) into Studio's tenant BrandKitStore."""
    if isinstance(yaml_source, ParsedBrandKitYaml):
        parsed = yaml_source
    elif isinstance(yaml_source, Mapping):
        parsed = parse_brand_kit_yaml_dict(yaml_source, name=name, slug=slug)
    else:
        src_path = Path(yaml_source)
        parsed = load_brand_kit_yaml_file(src_path, name=name, slug=slug)
        if base_dir is None:
            base_dir = src_path.parent

    if not allow_local_assets:
        for label, raw in (
            ("logo_path", parsed.logo_path),
            ("watermark_path", parsed.watermark_path),
            ("intro_video_path", parsed.intro_video_path),
            ("outro_video_path", parsed.outro_video_path),
        ):
            if raw:
                raise BrandKitValidationError(
                    f"{label} local filesystem paths are not allowed in inline YAML imports; upload assets via API"
                )

    if strict_assets:
        issues = validate_brand_kit_yaml(parsed, base_dir=base_dir)
        if issues:
            raise BrandKitValidationError("; ".join(issues))

    logo_in: LogoWatermarkInput | None = None
    if allow_local_assets and parsed.logo_path:
        logo_p = _resolve_asset_path(parsed.logo_path, base_dir)
        if logo_p.is_file():
            logo_in = LogoWatermarkInput(
                data=logo_p,
                filename=logo_p.name,
                position=parsed.logo_position,
                opacity=parsed.logo_opacity,
                scale_width_ratio=parsed.logo_scale,
            )

    watermark_in: LogoWatermarkInput | None = None
    if allow_local_assets and parsed.watermark_path:
        wm_p = _resolve_asset_path(parsed.watermark_path, base_dir)
        if wm_p.is_file():
            watermark_in = LogoWatermarkInput(
                data=wm_p,
                filename=wm_p.name,
                position=parsed.watermark_position,
                opacity=parsed.watermark_opacity,
                scale_width_ratio=parsed.watermark_scale,
            )

    intro_in: BrandClipInput | None = None
    if allow_local_assets and parsed.intro_video_path:
        intro_p = _resolve_asset_path(parsed.intro_video_path, base_dir)
        if intro_p.is_file():
            intro_in = BrandClipInput(data=intro_p, filename=intro_p.name)

    outro_in: BrandClipInput | None = None
    if allow_local_assets and parsed.outro_video_path:
        outro_p = _resolve_asset_path(parsed.outro_video_path, base_dir)
        if outro_p.is_file():
            outro_in = BrandClipInput(data=outro_p, filename=outro_p.name)

    font_in = _resolve_brand_font_input(
        parsed.caption_font or parsed.heading_font,
        base_dir=base_dir,
        allow_local_assets=allow_local_assets,
    )

    return upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        name=name or parsed.name,
        slug=slug or parsed.slug,
        is_default=is_default,
        logo=logo_in,
        watermark=watermark_in,
        lower_third=parsed.lower_third,
        colors=parsed.colors,
        font=font_in,
        intro_clip=intro_in,
        outro_clip=outro_in,
    )


__all__ = [
    "ParsedBrandKitYaml",
    "import_brand_kit_from_yaml",
    "load_brand_kit_yaml_file",
    "parse_brand_kit_yaml_dict",
    "validate_brand_kit_yaml",
]
