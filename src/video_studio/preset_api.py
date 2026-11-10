"""Presets and brand kits (docs/API.md "Presets and brand kits").

  POST   /v1/presets           create one (kind "preset" or "brand_kit")
  GET    /v1/presets           this tenant's, newest first; ?kind= filters
  GET    /v1/presets/{id}
  PATCH  /v1/presets/{id}      rename, or replace the whole config
  DELETE /v1/presets/{id}
Pass an id as `preset_id` or `brand_kit_id` in POST /v1/jobs.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import presets
from video_studio.api import DbSession, TenantId
from video_studio.db import Preset, utcnow
from video_studio.observability import audit
from video_studio.validation_errors import public_errors

router = APIRouter()


class PresetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["preset", "brand_kit"]
    name: str = Field(min_length=1, max_length=100)
    config: dict = Field(default_factory=dict)


class PresetPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    # The whole config; it replaces the stored one.
    config: dict | None = None


class PresetOut(BaseModel):
    id: uuid.UUID
    kind: str
    name: str
    config: dict
    created_at: datetime
    updated_at: datetime


def _checked(kind: str, config: dict) -> dict:
    from pydantic import ValidationError

    try:
        return presets.check_config(kind, config)
    except ValidationError as exc:
        errors = [
            {**e, "loc": ("body", "config", *e.get("loc", ()))}
            for e in exc.errors(include_url=False, include_context=False, include_input=False)
        ]
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, public_errors(errors)) from exc


def _get(db: Session, tenant_id: uuid.UUID, preset_id: uuid.UUID) -> Preset:
    row = presets.owned(db, tenant_id, preset_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "preset not found")
    return row


@router.post("/v1/presets", status_code=status.HTTP_201_CREATED, response_model=PresetOut)
def create_preset(body: PresetCreate, tenant_id: TenantId, db: DbSession) -> Preset:
    row = Preset(tenant_id=tenant_id, kind=body.kind, name=body.name, config=_checked(body.kind, body.config))
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a {body.kind} named {body.name!r} already exists") from exc
    db.refresh(row)
    audit("preset.created", preset_id=str(row.id), kind=row.kind)
    return row


@router.get("/v1/presets", response_model=list[PresetOut])
def list_presets(
    tenant_id: TenantId, db: DbSession, kind: Annotated[Literal["preset", "brand_kit"] | None, Query()] = None
) -> list[Preset]:
    q = select(Preset).where(Preset.tenant_id == tenant_id).order_by(Preset.created_at.desc())
    if kind is not None:
        q = q.where(Preset.kind == kind)
    return list(db.execute(q).scalars())


@router.get("/v1/presets/{preset_id}", response_model=PresetOut)
def get_preset(preset_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Preset:
    return _get(db, tenant_id, preset_id)


@router.patch("/v1/presets/{preset_id}", response_model=PresetOut)
def patch_preset(preset_id: uuid.UUID, body: PresetPatch, tenant_id: TenantId, db: DbSession) -> Preset:
    row = _get(db, tenant_id, preset_id)
    if body.name is not None:
        row.name = body.name
    if body.config is not None:
        row.config = _checked(row.kind, body.config)
    row.updated_at = utcnow()
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"a {row.kind} named {body.name!r} already exists") from exc
    db.refresh(row)
    audit("preset.updated", preset_id=str(row.id))
    return row


@router.delete("/v1/presets/{preset_id}", response_model=PresetOut)
def delete_preset(preset_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Preset:
    """Jobs made from it keep the values they copied."""
    row = _get(db, tenant_id, preset_id)
    out = PresetOut.model_validate(row, from_attributes=True)
    db.delete(row)
    db.commit()
    audit("preset.deleted", preset_id=str(out.id))
    return out  # type: ignore[return-value]
