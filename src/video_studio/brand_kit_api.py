"""Tenant brand kits HTTP API (VS-08-007): logo watermarks, caption colors/fonts, and intro/outro clips.

  POST   /v1/brand-kits                  create a brand kit (name, slug, is_default, colors)
  GET    /v1/brand-kits                  list this tenant's active brand kits (default first)
  GET    /v1/brand-kits/default          fetch this tenant's default brand kit (404 when unset)
  GET    /v1/brand-kits/{kit_id}         fetch one brand kit (404 for missing or other tenant's)
  PATCH  /v1/brand-kits/{kit_id}         update metadata, colors, logo placement, or clear assets
  DELETE /v1/brand-kits/{kit_id}         soft-delete a brand kit and unlink its stored assets
  PUT    /v1/brand-kits/{kit_id}/logo    upload/replace RGBA logo watermark (raw PNG/WebP/JPEG bytes)
  PUT    /v1/brand-kits/{kit_id}/font    upload/replace custom caption font (raw TTF/OTF bytes)
  PUT    /v1/brand-kits/{kit_id}/intro   upload/replace intro bumper clip (raw MP4/MOV/WebM/MKV bytes)
  PUT    /v1/brand-kits/{kit_id}/outro   upload/replace outro bumper clip (raw MP4/MOV/WebM/MKV bytes)

Pass a brand kit id as `brand_kit_id` or `brand_kit` (or `"default"`) in POST /v1/jobs.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from video_studio import brand_kit as bk
from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()


class BrandColorsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary_text_color: str | None = None
    stroke_color: str | None = None
    box_color: str | None = None
    highlight_color: str | None = None
    font_size: int | None = Field(default=None, ge=16, le=200)
    stroke_width: int | None = Field(default=None, ge=0, le=20)
    y_ratio: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)


class LowerThirdStyleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bg_color: str = "#000000CC"
    text_color: str = "#FFFFFF"
    font_name: str = "Montserrat-Bold"
    font_size: int = Field(default=36, ge=14, le=120)
    position: bk.LowerThirdPosition = "bottom-left"
    padding: int = Field(default=20, ge=0, le=100)
    margin_bottom: int = Field(default=80, ge=0, le=400)


class LowerThirdStyleOut(BaseModel):
    bg_color: str
    text_color: str
    font_name: str
    font_size: int
    position: bk.LowerThirdPosition
    padding: int
    margin_bottom: int


class BrandKitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=80)
    is_default: bool = False
    colors: BrandColorsIn | None = None
    lower_third: LowerThirdStyleIn | None = None


class BrandKitYamlImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(min_length=1, max_length=65536)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=80)
    is_default: bool = False


class BrandKitPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    slug: str | None = Field(default=None, max_length=80)
    is_default: bool | None = None
    colors: BrandColorsIn | None = None
    lower_third: LowerThirdStyleIn | None = None
    logo_position: bk.WatermarkPosition | None = None
    logo_opacity: float | None = Field(default=None, ge=0.05, le=1.0, allow_inf_nan=False)
    logo_scale_width_ratio: float | None = Field(default=None, ge=0.05, le=0.40, allow_inf_nan=False)
    logo_margin_px: int | None = Field(default=None, ge=0, le=240)
    watermark_position: bk.WatermarkPosition | None = None
    watermark_opacity: float | None = Field(default=None, ge=0.05, le=1.0, allow_inf_nan=False)
    watermark_scale_width_ratio: float | None = Field(default=None, ge=0.05, le=0.40, allow_inf_nan=False)
    watermark_margin_px: int | None = Field(default=None, ge=0, le=240)
    clear_logo: bool = False
    clear_watermark: bool = False
    clear_lower_third: bool = False
    clear_font: bool = False
    clear_intro: bool = False
    clear_outro: bool = False


class LogoWatermarkOut(BaseModel):
    asset_id: str
    canonical_ext: str
    sha256: str
    size_bytes: int
    width: int
    height: int
    has_alpha: bool
    position: bk.WatermarkPosition
    opacity: float
    scale_width_ratio: float
    margin_px: int


class BrandColorsOut(BaseModel):
    primary_text_color: str
    stroke_color: str
    box_color: str | None
    highlight_color: str
    font_size: int | None
    stroke_width: int | None
    y_ratio: float | None


class BrandFontOut(BaseModel):
    font_id: uuid.UUID
    family: str
    format: Literal["ttf", "otf"]
    sha256: str
    size_bytes: int


class BrandClipOut(BaseModel):
    asset_id: str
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


class BrandKitOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    is_default: bool
    logo: LogoWatermarkOut | None
    watermark: LogoWatermarkOut | None = None
    lower_third: LowerThirdStyleOut | None = None
    colors: BrandColorsOut
    font: BrandFontOut | None
    intro_clip: BrandClipOut | None
    outro_clip: BrandClipOut | None
    created_at: datetime
    updated_at: datetime


def _logo_out(spec: bk.LogoWatermarkSpec | None) -> LogoWatermarkOut | None:
    if spec is None:
        return None
    return LogoWatermarkOut(
        asset_id=spec.asset_id,
        canonical_ext=spec.canonical_ext,
        sha256=spec.sha256,
        size_bytes=spec.size_bytes,
        width=spec.width,
        height=spec.height,
        has_alpha=spec.has_alpha,
        position=spec.position,
        opacity=spec.opacity,
        scale_width_ratio=spec.scale_width_ratio,
        margin_px=spec.margin_px,
    )


def _kit_out(kit: bk.BrandKit) -> BrandKitOut:
    return BrandKitOut(
        id=kit.kit_id,
        name=kit.name,
        slug=kit.slug,
        is_default=kit.is_default,
        logo=_logo_out(kit.logo),
        watermark=_logo_out(kit.watermark),
        lower_third=(LowerThirdStyleOut(**kit.lower_third.to_dict()) if kit.lower_third is not None else None),
        colors=BrandColorsOut(
            primary_text_color=kit.colors.primary_text_color,
            stroke_color=kit.colors.stroke_color,
            box_color=kit.colors.box_color,
            highlight_color=kit.colors.highlight_color,
            font_size=kit.colors.font_size,
            stroke_width=kit.colors.stroke_width,
            y_ratio=kit.colors.y_ratio,
        ),
        font=(
            BrandFontOut(
                font_id=kit.font.font_id,
                family=kit.font.family,
                format=kit.font.format,
                sha256=kit.font.sha256,
                size_bytes=kit.font.size_bytes,
            )
            if kit.font is not None
            else None
        ),
        intro_clip=(
            BrandClipOut(
                asset_id=kit.intro_clip.asset_id,
                canonical_ext=kit.intro_clip.canonical_ext,
                container=kit.intro_clip.container,
                sha256=kit.intro_clip.sha256,
                size_bytes=kit.intro_clip.size_bytes,
                duration_ms=kit.intro_clip.duration_ms,
                width=kit.intro_clip.width,
                height=kit.intro_clip.height,
                has_audio=kit.intro_clip.has_audio,
                video_codec=kit.intro_clip.video_codec,
                audio_codec=kit.intro_clip.audio_codec,
            )
            if kit.intro_clip is not None
            else None
        ),
        outro_clip=(
            BrandClipOut(
                asset_id=kit.outro_clip.asset_id,
                canonical_ext=kit.outro_clip.canonical_ext,
                container=kit.outro_clip.container,
                sha256=kit.outro_clip.sha256,
                size_bytes=kit.outro_clip.size_bytes,
                duration_ms=kit.outro_clip.duration_ms,
                width=kit.outro_clip.width,
                height=kit.outro_clip.height,
                has_audio=kit.outro_clip.has_audio,
                video_codec=kit.outro_clip.video_codec,
                audio_codec=kit.outro_clip.audio_codec,
            )
            if kit.outro_clip is not None
            else None
        ),
        created_at=kit.created_at,
        updated_at=kit.updated_at,
    )


def _storage_root():
    return bk.brand_kit_root(get_settings().data_dir)


def _merge_colors(base: bk.BrandColorsSpec, patch: BrandColorsIn | None) -> bk.BrandColorsSpec:
    if patch is None:
        return base
    fields = patch.model_fields_set
    return bk.BrandColorsSpec(
        primary_text_color=patch.primary_text_color
        if "primary_text_color" in fields and patch.primary_text_color is not None
        else base.primary_text_color,
        stroke_color=patch.stroke_color
        if "stroke_color" in fields and patch.stroke_color is not None
        else base.stroke_color,
        box_color=patch.box_color if "box_color" in fields else base.box_color,
        highlight_color=patch.highlight_color
        if "highlight_color" in fields and patch.highlight_color is not None
        else base.highlight_color,
        font_size=patch.font_size if "font_size" in fields else base.font_size,
        stroke_width=patch.stroke_width if "stroke_width" in fields else base.stroke_width,
        y_ratio=patch.y_ratio if "y_ratio" in fields else base.y_ratio,
    )


def _handle_bk_error(exc: bk.BrandKitError) -> HTTPException:
    if isinstance(exc, bk.BrandKitNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, bk.BrandKitValidationError):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    return HTTPException(exc.status_code, str(exc))


async def _read_stream_bounded(request: Request, max_bytes: int, label: str) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > max_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"{label} exceeds maximum size of {max_bytes} bytes",
            )
    return bytes(buf)


@router.post("/v1/brand-kits", status_code=status.HTTP_201_CREATED, response_model=BrandKitOut)
def create_brand_kit(body: BrandKitCreate, tenant_id: TenantId) -> BrandKitOut:
    """Create a tenant-scoped brand kit with colors and metadata; attach logo, font, intro and outro via PUT."""
    colors = _merge_colors(bk.BrandColorsSpec(), body.colors)
    lt_spec = bk.LowerThirdStyleSpec(**body.lower_third.model_dump()) if body.lower_third is not None else None
    try:
        kit = bk.upsert_brand_kit(
            _storage_root(),
            tenant_id=tenant_id,
            name=body.name,
            slug=body.slug,
            is_default=body.is_default,
            colors=colors,
            lower_third=lt_spec,
        )
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.created", kit_id=str(kit.kit_id), is_default=kit.is_default)
    return _kit_out(kit)


@router.post("/v1/brand-kits/import-yaml", status_code=status.HTTP_201_CREATED, response_model=BrandKitOut)
def import_brand_kit_yaml(body: BrandKitYamlImportIn, tenant_id: TenantId) -> BrandKitOut:
    """Import a brand kit from inline YAML (colors, fonts, lower-third defaults; upload binary assets via PUT)."""
    import yaml as pyyaml

    from video_studio.brand_kit_yaml import import_brand_kit_from_yaml

    try:
        loaded = pyyaml.safe_load(body.yaml)
    except pyyaml.YAMLError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid YAML: {exc}") from exc
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "brand kit YAML root must be a mapping")
    try:
        kit = import_brand_kit_from_yaml(
            _storage_root(),
            tenant_id=tenant_id,
            yaml_source=loaded,
            name=body.name,
            slug=body.slug,
            is_default=body.is_default,
            allow_local_assets=False,
        )
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.imported_yaml", kit_id=str(kit.kit_id), is_default=kit.is_default)
    return _kit_out(kit)


@router.get("/v1/brand-kits", response_model=list[BrandKitOut])
def list_brand_kits(tenant_id: TenantId) -> list[BrandKitOut]:
    """List this tenant's active brand kits, default kit first."""
    return [_kit_out(k) for k in bk.list_brand_kits(_storage_root(), tenant_id)]


@router.get("/v1/brand-kits/default", response_model=BrandKitOut)
def get_default_brand_kit(tenant_id: TenantId) -> BrandKitOut:
    """Return this tenant's default brand kit, or 404 when no default is set."""
    try:
        kit = bk.get_default_brand_kit(_storage_root(), tenant_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    return _kit_out(kit)


@router.get("/v1/brand-kits/{kit_id}", response_model=BrandKitOut)
def get_brand_kit(kit_id: str, tenant_id: TenantId) -> BrandKitOut:
    """Return one tenant-owned brand kit, or 404 for unknown, malformed, or cross-tenant ids."""
    try:
        kit = bk.get_brand_kit(_storage_root(), tenant_id, kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    return _kit_out(kit)


@router.patch("/v1/brand-kits/{kit_id}", response_model=BrandKitOut)
def patch_brand_kit(kit_id: str, body: BrandKitPatch, tenant_id: TenantId) -> BrandKitOut:
    """Update a brand kit's name, slug, default flag, caption colors, logo placement, or clear stored assets."""
    root = _storage_root()
    try:
        existing = bk.get_brand_kit(root, tenant_id, kit_id)
        colors = _merge_colors(existing.colors, body.colors)
        lt_spec = bk.LowerThirdStyleSpec(**body.lower_third.model_dump()) if body.lower_third is not None else None
        kit = bk.upsert_brand_kit(
            root,
            tenant_id=tenant_id,
            kit_id=existing.kit_id,
            name=body.name if body.name is not None else existing.name,
            slug=body.slug if body.slug is not None else existing.slug,
            is_default=bool(body.is_default) if body.is_default is not None else False,
            unset_default=body.is_default is False,
            colors=colors,
            lower_third=lt_spec,
            clear_logo=body.clear_logo,
            clear_watermark=body.clear_watermark,
            clear_lower_third=body.clear_lower_third,
            clear_font=body.clear_font,
            clear_intro=body.clear_intro,
            clear_outro=body.clear_outro,
            logo_position=body.logo_position,
            logo_opacity=body.logo_opacity,
            logo_scale_width_ratio=body.logo_scale_width_ratio,
            logo_margin_px=body.logo_margin_px,
            watermark_position=body.watermark_position,
            watermark_opacity=body.watermark_opacity,
            watermark_scale_width_ratio=body.watermark_scale_width_ratio,
            watermark_margin_px=body.watermark_margin_px,
        )
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.updated", kit_id=str(kit.kit_id), is_default=kit.is_default)
    return _kit_out(kit)


@router.delete("/v1/brand-kits/{kit_id}", response_model=dict)
def delete_brand_kit(kit_id: str, tenant_id: TenantId) -> dict:
    """Soft-delete a tenant-owned brand kit and unlink its stored media files."""
    try:
        kit = bk.get_brand_kit(_storage_root(), tenant_id, kit_id)
        bk.delete_brand_kit(_storage_root(), tenant_id, kit.kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.deleted", kit_id=str(kit.kit_id))
    return {"deleted": str(kit.kit_id)}


@router.put("/v1/brand-kits/{kit_id}/logo", response_model=BrandKitOut)
async def upload_brand_kit_logo(
    kit_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=1, max_length=200)] = "logo.png",
    position: Annotated[bk.WatermarkPosition, Query()] = "top-right",
    opacity: Annotated[float, Query(ge=0.05, le=1.0)] = 0.85,
    scale_width_ratio: Annotated[float, Query(ge=0.05, le=0.40)] = 0.18,
    margin_px: Annotated[int, Query(ge=0, le=240)] = 48,
) -> BrandKitOut:
    """Upload or replace the brand kit's RGBA logo watermark (raw PNG/WebP/JPEG bytes as the request body)."""
    root = _storage_root()
    try:
        existing = await run_in_threadpool(bk.get_brand_kit, root, tenant_id, kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    data = await _read_stream_bounded(request, bk.MAX_LOGO_BYTES, "logo")
    logo_in = bk.LogoWatermarkInput(
        data=data,
        filename=filename,
        position=position,
        opacity=opacity,
        scale_width_ratio=scale_width_ratio,
        margin_px=margin_px,
    )

    def _save() -> bk.BrandKit:
        return bk.upsert_brand_kit(
            root,
            tenant_id=tenant_id,
            kit_id=existing.kit_id,
            name=existing.name,
            slug=existing.slug,
            logo=logo_in,
        )

    try:
        kit = await run_in_threadpool(_save)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.logo_updated", kit_id=str(kit.kit_id), position=position, opacity=opacity)
    return _kit_out(kit)


@router.put("/v1/brand-kits/{kit_id}/watermark", response_model=BrandKitOut)
async def upload_brand_kit_watermark(
    kit_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=1, max_length=200)] = "watermark.png",
    position: Annotated[bk.WatermarkPosition, Query()] = "bottom-right",
    opacity: Annotated[float, Query(ge=0.05, le=1.0)] = 0.3,
    scale_width_ratio: Annotated[float, Query(ge=0.05, le=0.40)] = 0.08,
    margin_px: Annotated[int, Query(ge=0, le=240)] = 48,
) -> BrandKitOut:
    """Upload or replace the brand kit's independent RGBA watermark overlay (raw PNG/WebP/JPEG bytes)."""
    root = _storage_root()
    try:
        existing = await run_in_threadpool(bk.get_brand_kit, root, tenant_id, kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    data = await _read_stream_bounded(request, bk.MAX_LOGO_BYTES, "watermark")
    wm_in = bk.LogoWatermarkInput(
        data=data,
        filename=filename,
        position=position,
        opacity=opacity,
        scale_width_ratio=scale_width_ratio,
        margin_px=margin_px,
    )

    def _save() -> bk.BrandKit:
        return bk.upsert_brand_kit(
            root,
            tenant_id=tenant_id,
            kit_id=existing.kit_id,
            name=existing.name,
            slug=existing.slug,
            watermark=wm_in,
        )

    try:
        kit = await run_in_threadpool(_save)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.watermark_updated", kit_id=str(kit.kit_id), position=position, opacity=opacity)
    return _kit_out(kit)


@router.put("/v1/brand-kits/{kit_id}/font", response_model=BrandKitOut)
async def upload_brand_kit_font(
    kit_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=5, max_length=200, description="must end in .ttf or .otf")] = "brand.ttf",
) -> BrandKitOut:
    """Upload or replace the brand kit's custom caption font (raw TTF/OTF bytes as the request body)."""
    root = _storage_root()
    try:
        existing = await run_in_threadpool(bk.get_brand_kit, root, tenant_id, kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    data = await _read_stream_bounded(request, bk.MAX_FONT_BYTES, "font")
    font_in = bk.BrandFontInput(data=data, filename=filename)

    def _save() -> bk.BrandKit:
        return bk.upsert_brand_kit(
            root,
            tenant_id=tenant_id,
            kit_id=existing.kit_id,
            name=existing.name,
            slug=existing.slug,
            font=font_in,
        )

    try:
        kit = await run_in_threadpool(_save)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit("brand_kit.font_updated", kit_id=str(kit.kit_id), family=kit.font.family if kit.font else None)
    return _kit_out(kit)


async def _upload_bumper_clip(
    kit_id: str,
    role: Literal["intro", "outro"],
    request: Request,
    tenant_id: TenantId,
    filename: str,
) -> BrandKitOut:
    root = _storage_root()
    try:
        existing = await run_in_threadpool(bk.get_brand_kit, root, tenant_id, kit_id)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    data = await _read_stream_bounded(request, bk.MAX_CLIP_BYTES, f"{role} clip")
    clip_in = bk.BrandClipInput(data=data, filename=filename)

    def _save() -> bk.BrandKit:
        kwargs = {"intro_clip": clip_in} if role == "intro" else {"outro_clip": clip_in}
        return bk.upsert_brand_kit(
            root,
            tenant_id=tenant_id,
            kit_id=existing.kit_id,
            name=existing.name,
            slug=existing.slug,
            **kwargs,
        )

    try:
        kit = await run_in_threadpool(_save)
    except bk.BrandKitError as exc:
        raise _handle_bk_error(exc) from exc
    audit(f"brand_kit.{role}_updated", kit_id=str(kit.kit_id))
    return _kit_out(kit)


@router.put("/v1/brand-kits/{kit_id}/intro", response_model=BrandKitOut)
async def upload_brand_kit_intro(
    kit_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=5, max_length=200)] = "intro.mp4",
) -> BrandKitOut:
    """Upload or replace the brand kit's intro bumper clip (500ms..15000ms MP4/MOV/WebM/MKV)."""
    return await _upload_bumper_clip(kit_id, "intro", request, tenant_id, filename)


@router.put("/v1/brand-kits/{kit_id}/outro", response_model=BrandKitOut)
async def upload_brand_kit_outro(
    kit_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=5, max_length=200)] = "outro.mp4",
) -> BrandKitOut:
    """Upload or replace the brand kit's outro bumper clip (500ms..15000ms MP4/MOV/WebM/MKV)."""
    return await _upload_bumper_clip(kit_id, "outro", request, tenant_id, filename)
