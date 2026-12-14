"""Template catalog & tenant custom templates HTTP API (VS-08-008).

GET    /v1/templates                       Built-in templates + this tenant's custom templates with preview metadata
POST   /v1/templates                       Create a tenant-owned custom template + deterministic PNG preview frame
GET    /v1/templates/{template_id}         Fetch one built-in or tenant-owned custom template (404 cross-tenant)
PATCH  /v1/templates/{template_id}         Update a tenant-owned custom template & regenerate preview (404 cross-tenant)
DELETE /v1/templates/{template_id}         Delete a tenant-owned custom template & preview (404 cross-tenant/built-in)
GET    /v1/templates/{template_id}/preview.png  Serve the verified PNG preview frame (404 cross-tenant/tampered)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.custom_presets import (
    CustomPresetNotFoundError,
    CustomTemplateConflictError,
    PresetValidationError,
    store_for_settings,
    template_catalog_entry_dict,
)
from video_studio.effects import EffectsSpec
from video_studio.observability import audit
from video_studio.templates import Motion
from video_studio.timeline import Canvas, CaptionStyle, Xfade

router = APIRouter()


class CustomTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=280)
    caption_style: CaptionStyle = Field(default_factory=CaptionStyle)
    canvas: Canvas | None = None
    allows_longform: bool = False
    max_duration_s: int | None = Field(default=None, ge=10, le=7200)
    motion_pattern: list[Motion] = Field(default_factory=lambda: ["zoom_in"], min_length=1, max_length=4)
    words_per_caption: int = Field(default=4, ge=2, le=6)
    tts_words_per_minute: int = Field(default=165, ge=130, le=200)
    tail_ms: int = Field(default=500, ge=300, le=1500)
    transition: Xfade = "fade"
    voice: str | None = Field(default=None, pattern=r"^[a-z][fm]_[a-z0-9]+$")
    effects: EffectsSpec | None = None


class CustomTemplateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, min_length=1, max_length=280)
    caption_style: dict[str, Any] | None = None
    canvas: Canvas | None = None
    allows_longform: bool | None = None
    max_duration_s: int | None = Field(default=None, ge=10, le=7200)
    motion_pattern: list[Motion] | None = Field(default=None, min_length=1, max_length=4)
    words_per_caption: int | None = Field(default=None, ge=2, le=6)
    tts_words_per_minute: int | None = Field(default=None, ge=130, le=200)
    tail_ms: int | None = Field(default=None, ge=300, le=1500)
    transition: Xfade | None = None
    voice: str | None = Field(default=None, pattern=r"^[a-z][fm]_[a-z0-9]+$")
    effects: EffectsSpec | None = None


@router.get("/v1/templates")
def list_templates(tenant_id: TenantId) -> list[dict[str, Any]]:
    """Built-in templates plus this tenant's custom templates, each with preview frame metadata."""
    store = store_for_settings(get_settings())
    entries = store.list_template_catalog(str(tenant_id))
    return [template_catalog_entry_dict(entry) for entry in entries]


@router.post("/v1/templates", status_code=status.HTTP_201_CREATED)
def create_custom_template(body: CustomTemplateCreate, tenant_id: TenantId) -> dict[str, Any]:
    """Create a tenant-owned custom video template and render its deterministic PNG preview frame."""
    store = store_for_settings(get_settings())
    try:
        payload = body.model_dump(mode="json")
        if payload.get("canvas") is None:
            payload.pop("canvas", None)
        entry = store.create_custom_template(str(tenant_id), payload)
    except CustomTemplateConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "a custom template with this id already exists") from exc
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found") from exc
    except PresetValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"type": "value_error", "loc": ["body", "id"], "msg": str(exc)}],
        ) from exc
    audit("template.created", template_id=entry.id)
    return template_catalog_entry_dict(entry, include_details=True)


@router.get("/v1/templates/{template_id}")
def get_template_detail(template_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Fetch one built-in or tenant-owned custom template with preview metadata."""
    store = store_for_settings(get_settings())
    try:
        entry = store.get_catalog_template(str(tenant_id), template_id)
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found") from exc
    return template_catalog_entry_dict(entry, include_details=True)


@router.patch("/v1/templates/{template_id}")
def update_custom_template(template_id: str, body: CustomTemplateUpdate, tenant_id: TenantId) -> dict[str, Any]:
    """Update a tenant-owned custom template and regenerate its PNG preview frame."""
    updates = body.model_dump(mode="json", exclude_unset=True)
    if not updates:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"type": "value_error", "loc": ["body"], "msg": "provide at least one field to update"}],
        )
    store = store_for_settings(get_settings())
    try:
        entry = store.update_custom_template(str(tenant_id), template_id, updates)
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found") from exc
    except PresetValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"type": "value_error", "loc": ["body"], "msg": str(exc)}],
        ) from exc
    audit("template.updated", template_id=entry.id)
    return template_catalog_entry_dict(entry, include_details=True)


@router.delete("/v1/templates/{template_id}")
def delete_custom_template(template_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Delete a tenant-owned custom template and its preview frame. Built-in or cross-tenant ids return 404."""
    store = store_for_settings(get_settings())
    try:
        entry = store.get_catalog_template(str(tenant_id), template_id)
        if entry.origin != "tenant":
            raise CustomPresetNotFoundError("template not found")
        out = template_catalog_entry_dict(entry, include_details=True)
        store.delete_custom_template(str(tenant_id), template_id)
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template not found") from exc
    audit("template.deleted", template_id=template_id)
    return out


@router.get("/v1/templates/{template_id}/preview.png")
def get_template_preview(template_id: str, tenant_id: TenantId) -> FileResponse:
    """Serve the verified PNG preview frame for a built-in or tenant-owned custom template."""
    store = store_for_settings(get_settings())
    try:
        preview_path = store.get_template_preview_frame(str(tenant_id), template_id)
    except CustomPresetNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "template preview not found") from exc
    return FileResponse(preview_path, media_type="image/png", filename=f"template-{template_id}.png")
