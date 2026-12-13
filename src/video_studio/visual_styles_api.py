"""Tenant-scoped visual style presets & fal.ai model quality tiers API (VS-08-012).

GET    /v1/visual-styles              list built-in + this tenant's custom visual styles and quality tiers
POST   /v1/visual-styles              create a custom visual style preset owned by this tenant
GET    /v1/visual-styles/{style_id}   inspect one built-in or tenant-owned visual style (404 for another tenant's)
PATCH  /v1/visual-styles/{style_id}   update a tenant-owned custom visual style (404 for another tenant's)
DELETE /v1/visual-styles/{style_id}   delete a tenant-owned custom visual style (404 for another tenant's)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import visual_styles
from video_studio.api import DbSession, TenantId, _unprocessable
from video_studio.config import get_settings
from video_studio.db import Tenant, VisualStylePreset, utcnow
from video_studio.observability import audit

router = APIRouter()


class VisualStyleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    prompt_suffix: str = Field(min_length=3, max_length=500)
    negative_prompt: str | None = Field(default=None, max_length=500)
    default_quality_tier: visual_styles.QualityTier | None = None

    @field_validator("slug")
    @classmethod
    def _valid_slug(cls, v: str) -> str:
        norm = visual_styles.normalize_style_slug(v)
        if not visual_styles.STYLE_SLUG_RE.fullmatch(norm):
            raise ValueError("slug must use lowercase letters, digits and hyphens (e.g. 'studio-noir')")
        if norm in visual_styles.BUILTIN_VISUAL_STYLES:
            raise ValueError(f"slug {norm!r} is reserved by a built-in visual style")
        return norm

    @field_validator("name", "prompt_suffix")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("negative_prompt")
    @classmethod
    def _clean_neg(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        return cleaned or None


class VisualStylePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    prompt_suffix: str | None = Field(default=None, min_length=3, max_length=500)
    negative_prompt: str | None = Field(default=None, max_length=500)
    default_quality_tier: visual_styles.QualityTier | None = None

    @field_validator("name", "prompt_suffix")
    @classmethod
    def _non_blank(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str | None) -> str | None:
        return None if v is None else " ".join(v.split())

    @field_validator("negative_prompt")
    @classmethod
    def _clean_neg(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = " ".join(v.split())
        return cleaned or None


class VisualStyleOut(BaseModel):
    id: uuid.UUID | None = None
    slug: str
    name: str
    description: str
    prompt_suffix: str
    negative_prompt: str | None = None
    default_quality_tier: str | None = None
    origin: Literal["builtin", "tenant"]
    created_at: datetime | None = None
    updated_at: datetime | None = None


class QualityTierOut(BaseModel):
    id: visual_styles.QualityTier
    name: str
    description: str
    image_model: str
    video_model: str
    image_price_per_megapixel_usd: float | None = None
    video_price_usd: float | None = None
    max_usd_per_job: float
    allowed_on_plan: bool


class VisualStylesCatalogOut(BaseModel):
    default_quality_tier: str
    fal_max_usd_per_job: float
    styles: list[VisualStyleOut]
    tiers: list[QualityTierOut]


def _row_out(row: VisualStylePreset) -> VisualStyleOut:
    return VisualStyleOut(
        id=row.id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        prompt_suffix=row.prompt_suffix,
        negative_prompt=row.negative_prompt,
        default_quality_tier=row.default_quality_tier,
        origin="tenant",
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _builtin_out(spec: visual_styles.VisualStyleSpec) -> VisualStyleOut:
    return VisualStyleOut(
        id=None,
        slug=spec.id,
        name=spec.name,
        description=spec.description,
        prompt_suffix=spec.prompt_suffix,
        negative_prompt=spec.negative_prompt,
        default_quality_tier=spec.default_quality_tier,
        origin="builtin",
        created_at=None,
        updated_at=None,
    )


def _owned_or_404(db: Session, tenant_id: uuid.UUID, style_id: str) -> VisualStylePreset:
    if visual_styles.normalize_style_slug(style_id) in visual_styles.BUILTIN_VISUAL_STYLES:
        raise HTTPException(status.HTTP_409_CONFLICT, "built-in visual styles cannot be modified or deleted")
    row = visual_styles.owned_visual_style(db, tenant_id, style_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "visual style not found")
    return row


@router.get("/v1/visual-styles", response_model=VisualStylesCatalogOut)
def list_visual_styles(
    tenant_id: TenantId,
    db: DbSession,
    origin: Annotated[Literal["builtin", "tenant"] | None, Query()] = None,
) -> dict:
    tenant = db.get(Tenant, tenant_id)
    plan_name = tenant.plan if tenant is not None else None
    return visual_styles.list_visual_styles_catalog(db, tenant_id, get_settings(), plan_name=plan_name, origin=origin)


@router.post("/v1/visual-styles", status_code=status.HTTP_201_CREATED, response_model=VisualStyleOut)
def create_visual_style(body: VisualStyleCreate, tenant_id: TenantId, db: DbSession) -> VisualStyleOut:
    now = utcnow()
    row = VisualStylePreset(
        tenant_id=tenant_id,
        slug=body.slug,
        name=body.name,
        description=body.description,
        prompt_suffix=body.prompt_suffix,
        negative_prompt=body.negative_prompt,
        default_quality_tier=body.default_quality_tier,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a visual style with slug {body.slug!r} already exists") from exc
    db.refresh(row)
    audit("visual_style.created", visual_style_id=str(row.id), slug=row.slug)
    return _row_out(row)


@router.get("/v1/visual-styles/{style_id}", response_model=VisualStyleOut)
def get_visual_style(style_id: str, tenant_id: TenantId, db: DbSession) -> VisualStyleOut:
    norm = visual_styles.normalize_style_slug(style_id)
    if norm in visual_styles.BUILTIN_VISUAL_STYLES:
        return _builtin_out(visual_styles.BUILTIN_VISUAL_STYLES[norm])
    row = visual_styles.owned_visual_style(db, tenant_id, style_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "visual style not found")
    return _row_out(row)


@router.patch("/v1/visual-styles/{style_id}", response_model=VisualStyleOut)
def update_visual_style(style_id: str, body: VisualStylePatch, tenant_id: TenantId, db: DbSession) -> VisualStyleOut:
    if not body.model_fields_set:
        raise _unprocessable("body", "provide at least one field to update")
    row = _owned_or_404(db, tenant_id, style_id)
    if "name" in body.model_fields_set and body.name is not None:
        row.name = body.name
    if "description" in body.model_fields_set and body.description is not None:
        row.description = body.description
    if "prompt_suffix" in body.model_fields_set and body.prompt_suffix is not None:
        row.prompt_suffix = body.prompt_suffix
    if "negative_prompt" in body.model_fields_set:
        row.negative_prompt = body.negative_prompt
    if "default_quality_tier" in body.model_fields_set:
        row.default_quality_tier = body.default_quality_tier
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    audit("visual_style.updated", visual_style_id=str(row.id), slug=row.slug)
    return _row_out(row)


@router.delete("/v1/visual-styles/{style_id}", response_model=VisualStyleOut)
def delete_visual_style(style_id: str, tenant_id: TenantId, db: DbSession) -> VisualStyleOut:
    row = _owned_or_404(db, tenant_id, style_id)
    out = _row_out(row)
    db.delete(row)
    db.commit()
    audit("visual_style.deleted", visual_style_id=str(out.id), slug=out.slug)
    return out
