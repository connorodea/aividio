"""Talking AI avatar presenter HTTP API (VS-10-004).

GET    /v1/avatars/stock                              list commercial-licensed stock avatars
GET    /v1/avatars/stock/{avatar_id}                  show one stock avatar
GET    /v1/avatars/providers                          list commercial lip-sync providers & tenant connection state
PUT    /v1/avatars/providers/{provider}               save tenant credentials & live-call approval for external provider
DELETE /v1/avatars/providers/{provider}               disconnect an external lip-sync provider
POST   /v1/avatars/custom                             create a tenant-private custom avatar (consent required)
GET    /v1/avatars/custom                             list tenant's custom avatars
GET    /v1/avatars/custom/{avatar_id}                 show one custom avatar (404 across tenants)
DELETE /v1/avatars/custom/{avatar_id}                 delete one custom avatar (404 across tenants)
POST   /v1/avatars/scenes                             create an avatar presenter scene (scene_type="avatar")
GET    /v1/avatars/scenes                             list tenant's avatar scenes
GET    /v1/avatars/scenes/{scene_id}                  show one avatar scene (404 across tenants)
PATCH  /v1/avatars/scenes/{scene_id}                  update an avatar scene (404 across tenants)
DELETE /v1/avatars/scenes/{scene_id}                  delete an avatar scene (404 across tenants)
POST   /v1/avatars/scenes/{scene_id}/render           render avatar scene to MP4 with AI-generated disclosure metadata
GET    /v1/avatars/scenes/{scene_id}/disclosure       inspect AI-generated disclosure & provenance metadata
GET    /v1/avatars/scenes/{scene_id}/artifacts/{name} download output.mp4, preview.png, metadata/provenance/captions
"""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import avatars as av
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import AvatarProviderConnection, AvatarScene, CustomAvatar, Job, JobStatus, utcnow
from video_studio.observability import audit
from video_studio.providers.base import ProviderError

router = APIRouter()

_MEDIA_TYPES = {
    "output.mp4": "video/mp4",
    "preview.png": "image/png",
    "metadata.json": "application/json",
    "provenance.json": "application/json",
    "captions.srt": "application/x-subrip",
}


# ---------- Pydantic Schemas ----------


class StockAvatarOut(BaseModel):
    id: str
    kind: str = "stock"
    name: str
    role: str
    description: str
    default_voice: str
    gender: str
    style_preset: str
    license: str
    commercial_output_allowed: bool
    is_real_person: bool
    requires_consent: bool
    palette: dict[str, str]


class AvatarProviderOut(BaseModel):
    id: str
    name: str
    license: str
    commercial_output_allowed: bool
    requires_external_credentials: bool
    requires_explicit_approval: bool
    description: str
    default_base_url: str | None = None
    configured: bool
    approved_for_live_calls: bool
    cost_per_minute_usd: float | None = None


class AvatarProviderConfigureIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str | None = Field(default=None, max_length=500)
    api_key: str | None = Field(default=None, max_length=512)
    clear_api_key: bool = False
    approved_for_live_calls: bool = False
    cost_per_minute_usd: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)


class CustomAvatarCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    image_base64: str = Field(min_length=16, max_length=15_000_000)
    license_attestation: str = Field(min_length=10, max_length=500)
    consent_attestation: av.AvatarConsentAttestation
    voice_id: str | None = Field(default=None, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    style_preset: str = Field(default="studio_neutral", min_length=1, max_length=32)


class CustomAvatarOut(BaseModel):
    id: uuid.UUID
    kind: str = "custom"
    name: str
    description: str
    image_sha256: str
    license_attestation: str
    consent_attestation: dict[str, Any]
    voice_id: str | None = None
    voice_consent_recorded: bool
    style_preset: str
    created_at: datetime
    updated_at: datetime


class AvatarSceneCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    avatar_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    script: str = Field(min_length=3, max_length=4000)
    voice: str | None = Field(default=None, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    speed: float = Field(default=1.0, ge=0.7, le=1.3, allow_inf_nan=False)
    lipsync_provider: str = Field(default="native_lipsync", min_length=1, max_length=32)
    width: int = Field(default=1080, ge=240, le=2160, multiple_of=2)
    height: int = Field(default=1920, ge=240, le=3840, multiple_of=2)
    fps: int = Field(default=30, ge=15, le=60)
    background_color: str = Field(default="#111827", min_length=7, max_length=16)
    caption_style: str = Field(default="clean", min_length=1, max_length=32)
    watermark_text: str = Field(default=av.DEFAULT_WATERMARK_TEXT, min_length=1, max_length=80)


class AvatarSceneUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    avatar_id: str | None = Field(default=None, min_length=1, max_length=80)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    script: str | None = Field(default=None, min_length=3, max_length=4000)
    voice: str | None = Field(default=None, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    lipsync_provider: str | None = Field(default=None, min_length=1, max_length=32)
    width: int | None = Field(default=None, ge=240, le=2160, multiple_of=2)
    height: int | None = Field(default=None, ge=240, le=3840, multiple_of=2)
    fps: int | None = Field(default=None, ge=15, le=60)
    background_color: str | None = Field(default=None, min_length=7, max_length=16)
    caption_style: str | None = Field(default=None, min_length=1, max_length=32)
    watermark_text: str | None = Field(default=None, min_length=1, max_length=80)


class AvatarSceneRenderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve_external_provider: bool = False
    async_job: bool = False


class AvatarSceneOut(BaseModel):
    id: uuid.UUID
    avatar_id: str
    avatar_kind: str
    scene_type: str = "avatar"
    title: str
    script: str
    voice: str
    voice_consent_recorded: bool
    speed: float
    lipsync_provider: str
    lipsync_license: str
    commercial_output_allowed: bool = True
    width: int
    height: int
    fps: int
    background_color: str
    caption_style: str
    watermark_text: str
    status: str
    job_id: uuid.UUID | None = None
    output_sha256: str | None = None
    duration_ms: int | None = None
    disclosure: dict[str, Any]
    provenance: dict[str, Any]
    estimate: dict[str, Any]
    artifacts: list[str]
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class AvatarDisclosureOut(BaseModel):
    scene_id: uuid.UUID
    ai_generated: bool = True
    disclosure: dict[str, Any]
    provenance: dict[str, Any]


class AvatarRenderOut(BaseModel):
    scene: AvatarSceneOut
    job_id: uuid.UUID | None = None
    probe: dict[str, Any] | None = None
    artifacts: list[str]


# ---------- Helpers ----------


def _handle_avatar_error(exc: Exception) -> HTTPException:
    if isinstance(exc, av.AvatarNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, av.AvatarApprovalRequiredError):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    if isinstance(exc, (av.AvatarValidationError, ValueError)):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    if isinstance(exc, ProviderError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))


def _custom_avatar_out(row: CustomAvatar) -> CustomAvatarOut:
    return CustomAvatarOut(
        id=row.id,
        kind="custom",
        name=row.name,
        description=row.description,
        image_sha256=row.image_sha256,
        license_attestation=row.license_attestation,
        consent_attestation=dict(row.consent_attestation or {}),
        voice_id=row.voice_id,
        voice_consent_recorded=bool(row.voice_consent_attestation),
        style_preset=row.style_preset,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _get_provider_conn(db: Session, tenant_id: uuid.UUID, provider: str) -> AvatarProviderConnection | None:
    return db.execute(
        select(AvatarProviderConnection).where(
            AvatarProviderConnection.tenant_id == tenant_id,
            AvatarProviderConnection.provider == provider,
        )
    ).scalar_one_or_none()


def _scene_out(row: AvatarScene, db: Session) -> AvatarSceneOut:
    conn = _get_provider_conn(db, row.tenant_id, row.lipsync_provider)
    est = av.estimate_avatar_scene(row.script, row.speed, row.lipsync_provider, conn)
    artifacts = sorted(av.ALLOWED_ARTIFACT_NAMES) if row.output_path else []
    return AvatarSceneOut(
        id=row.id,
        avatar_id=row.avatar_id,
        avatar_kind=row.avatar_kind,
        scene_type=row.scene_type,
        title=row.title,
        script=row.script,
        voice=row.voice,
        voice_consent_recorded=bool(row.voice_consent_attestation),
        speed=row.speed,
        lipsync_provider=row.lipsync_provider,
        lipsync_license=row.lipsync_license,
        commercial_output_allowed=True,
        width=row.width,
        height=row.height,
        fps=row.fps,
        background_color=row.background_color,
        caption_style=row.caption_style,
        watermark_text=row.watermark_text,
        status=row.status,
        job_id=row.job_id,
        output_sha256=row.output_sha256,
        duration_ms=row.duration_ms,
        disclosure=dict(row.disclosure or {}),
        provenance=dict(row.provenance or {}),
        estimate=est,
        artifacts=artifacts,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _resolve_avatar_ref(
    db: Session,
    tenant_id: uuid.UUID,
    avatar_id: str,
) -> tuple[str, str, str, str, str | None, str | None]:
    """Return (avatar_id, avatar_kind, avatar_name, default_voice, consent_sha256, voice_consent_default)."""
    key = avatar_id.strip()
    if key in av.STOCK_AVATARS:
        spec = av.STOCK_AVATARS[key]
        return spec.id, "stock", spec.name, spec.default_voice, None, None
    try:
        cid = uuid.UUID(key)
    except ValueError as exc:
        raise av.AvatarNotFoundError(f"avatar not found: {avatar_id}") from exc
    row = db.execute(
        select(CustomAvatar).where(CustomAvatar.id == cid, CustomAvatar.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise av.AvatarNotFoundError("avatar not found")
    consent_sha = (row.consent_attestation or {}).get("sha256")
    return str(row.id), "custom", row.name, row.voice_id or "af_bella", consent_sha, row.voice_consent_attestation


def _owned_custom_avatar(db: Session, tenant_id: uuid.UUID, avatar_id: uuid.UUID) -> CustomAvatar:
    row = db.execute(
        select(CustomAvatar).where(CustomAvatar.id == avatar_id, CustomAvatar.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "custom avatar not found")
    return row


def _owned_scene(db: Session, tenant_id: uuid.UUID, scene_id: uuid.UUID) -> AvatarScene:
    row = db.execute(
        select(AvatarScene).where(AvatarScene.id == scene_id, AvatarScene.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "avatar scene not found")
    return row


# ---------- Routes: Stock Catalog & Lip-Sync Providers ----------


@router.get("/v1/avatars/stock", response_model=list[StockAvatarOut])
def list_stock_avatars_endpoint(_tenant_id: TenantId) -> list[StockAvatarOut]:
    """List first-party commercially licensed stock talking avatars."""
    return [StockAvatarOut(**item) for item in av.list_stock_avatars()]


@router.get("/v1/avatars/stock/{avatar_id}", response_model=StockAvatarOut)
def get_stock_avatar_endpoint(avatar_id: str, _tenant_id: TenantId) -> StockAvatarOut:
    """Get details for one stock talking avatar."""
    try:
        spec = av.get_stock_avatar(avatar_id)
    except av.AvatarError as exc:
        raise _handle_avatar_error(exc) from exc
    return StockAvatarOut(**spec.to_dict())


@router.get("/v1/avatars/providers", response_model=list[AvatarProviderOut])
def list_avatar_providers_endpoint(tenant_id: TenantId, db: DbSession) -> list[AvatarProviderOut]:
    """List supported commercial lip-sync providers and this tenant's connection/approval state."""
    conns = {
        c.provider: c
        for c in db.execute(
            select(AvatarProviderConnection).where(AvatarProviderConnection.tenant_id == tenant_id)
        ).scalars()
    }
    return [
        AvatarProviderOut(**av.LIPSYNC_PROVIDERS[pid].to_dict(conn=conns.get(pid)))
        for pid in sorted(av.LIPSYNC_PROVIDERS)
    ]


@router.put("/v1/avatars/providers/{provider}", response_model=AvatarProviderOut)
def configure_avatar_provider_endpoint(
    provider: str,
    body: AvatarProviderConfigureIn,
    tenant_id: TenantId,
    db: DbSession,
) -> AvatarProviderOut:
    """Save tenant HTTPS endpoint, sealed key, and live-call approval for an external commercial lip-sync provider."""
    settings = get_settings()
    try:
        conn = av.save_provider_connection(
            db,
            settings,
            tenant_id,
            provider_id=provider,
            base_url=body.base_url,
            api_key=body.api_key,
            clear_api_key=body.clear_api_key,
            approved_for_live_calls=body.approved_for_live_calls,
            cost_per_minute_usd=body.cost_per_minute_usd,
        )
    except (av.AvatarError, ProviderError, ValueError) as exc:
        raise _handle_avatar_error(exc) from exc
    spec = av.LIPSYNC_PROVIDERS[conn.provider]
    audit("avatar.provider.configured", provider=conn.provider, approved=conn.approved_for_live_calls)
    return AvatarProviderOut(**spec.to_dict(conn=conn))


@router.delete("/v1/avatars/providers/{provider}", status_code=status.HTTP_204_NO_CONTENT)
def delete_avatar_provider_endpoint(provider: str, tenant_id: TenantId, db: DbSession) -> None:
    """Disconnect a tenant's external commercial lip-sync provider."""
    conn = _get_provider_conn(db, tenant_id, provider)
    if conn is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "avatar provider connection not found")
    db.delete(conn)
    db.flush()
    audit("avatar.provider.disconnected", provider=provider)


# ---------- Routes: Custom Consented Avatars ----------


@router.post("/v1/avatars/custom", status_code=status.HTTP_201_CREATED, response_model=CustomAvatarOut)
def create_custom_avatar_endpoint(
    body: CustomAvatarCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> CustomAvatarOut:
    """Register a tenant-private custom avatar. Requires recorded consent attestation and blocks impersonation."""
    settings = get_settings()
    try:
        av.check_public_figure_impersonation(
            body.name,
            body.description,
            body.consent_attestation.subject_name,
            body.consent_attestation.scope,
        )
        voice_id: str | None = None
        voice_consent: str | None = None
        if body.voice_id is not None:
            voice_id, voice_consent = av.validate_voice_and_consent(
                body.voice_id,
                body.voice_consent_attestation,
                settings=settings,
                db=db,
                tenant_id=tenant_id,
            )
        img_bytes = av.decode_image_b64(body.image_base64)
        avatar_uuid = uuid.uuid4()
        rel_path, img_sha = av.save_custom_portrait(settings.data_dir, tenant_id, avatar_uuid, img_bytes)
        canonical_consent = body.consent_attestation.canonical_dict()
    except (av.AvatarError, ProviderError, ValueError) as exc:
        raise _handle_avatar_error(exc) from exc

    row = CustomAvatar(
        id=avatar_uuid,
        tenant_id=tenant_id,
        name=" ".join(body.name.split()).strip(),
        description=" ".join(body.description.split()).strip(),
        image_path=rel_path,
        image_sha256=img_sha,
        license_attestation=" ".join(body.license_attestation.split()).strip(),
        consent_attestation=canonical_consent,
        voice_id=voice_id,
        voice_consent_attestation=voice_consent,
        style_preset=body.style_preset.strip(),
    )
    db.add(row)
    db.flush()
    audit("avatar.custom.created", avatar_id=str(row.id), consent_sha256=canonical_consent["sha256"])
    return _custom_avatar_out(row)


@router.get("/v1/avatars/custom", response_model=list[CustomAvatarOut])
def list_custom_avatars_endpoint(
    tenant_id: TenantId,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[CustomAvatarOut]:
    """List this tenant's custom consented avatars."""
    rows = db.execute(
        select(CustomAvatar)
        .where(CustomAvatar.tenant_id == tenant_id)
        .order_by(CustomAvatar.created_at.desc())
        .limit(limit)
    ).scalars()
    return [_custom_avatar_out(r) for r in rows]


@router.get("/v1/avatars/custom/{avatar_id}", response_model=CustomAvatarOut)
def get_custom_avatar_endpoint(avatar_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> CustomAvatarOut:
    """Get one tenant-private custom avatar (404 for another tenant)."""
    return _custom_avatar_out(_owned_custom_avatar(db, tenant_id, avatar_id))


@router.delete("/v1/avatars/custom/{avatar_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_custom_avatar_endpoint(avatar_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    """Delete a tenant-private custom avatar and its stored portrait file."""
    row = _owned_custom_avatar(db, tenant_id, avatar_id)
    settings = get_settings()
    avatar_dir = settings.data_dir / "avatars" / str(tenant_id) / "custom" / str(row.id)
    db.delete(row)
    db.flush()
    if avatar_dir.exists():
        shutil.rmtree(avatar_dir, ignore_errors=True)
    audit("avatar.custom.deleted", avatar_id=str(avatar_id))


# ---------- Routes: Avatar Scenes ----------


@router.post("/v1/avatars/scenes", status_code=status.HTTP_201_CREATED, response_model=AvatarSceneOut)
def create_avatar_scene_endpoint(
    body: AvatarSceneCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> AvatarSceneOut:
    """Create a talking AI avatar presenter scene (stock or consented custom avatar)."""
    settings = get_settings()
    try:
        provider = av.validate_lipsync_provider(body.lipsync_provider)
        av.check_public_figure_impersonation(body.title, body.script)
        watermark = av.validate_watermark_text(body.watermark_text)
        bg_color = av.validate_hex_color(body.background_color)
        avatar_id, avatar_kind, avatar_name, default_voice, consent_sha, default_vconsent = _resolve_avatar_ref(
            db, tenant_id, body.avatar_id
        )
        chosen_voice = body.voice if body.voice is not None else default_voice
        chosen_vconsent = (
            body.voice_consent_attestation if body.voice_consent_attestation is not None else default_vconsent
        )
        voice, voice_consent = av.validate_voice_and_consent(
            chosen_voice,
            chosen_vconsent,
            settings=settings,
            db=db,
            tenant_id=tenant_id,
        )
    except (av.AvatarError, ProviderError, ValueError) as exc:
        raise _handle_avatar_error(exc) from exc

    disclosure = av.build_disclosure_metadata(
        avatar_id=avatar_id,
        avatar_kind=avatar_kind,
        avatar_name=avatar_name,
        lipsync_provider=provider.id,
        lipsync_license=provider.license,
        voice=voice,
        watermark_text=watermark,
        consent_recorded=bool(consent_sha or voice_consent),
        consent_sha256=consent_sha,
    )
    row = AvatarScene(
        tenant_id=tenant_id,
        avatar_id=avatar_id,
        avatar_kind=avatar_kind,
        scene_type="avatar",
        title=" ".join(body.title.split()).strip(),
        script=body.script.strip(),
        voice=voice,
        voice_consent_attestation=voice_consent,
        speed=body.speed,
        lipsync_provider=provider.id,
        lipsync_license=provider.license,
        width=body.width,
        height=body.height,
        fps=body.fps,
        background_color=bg_color,
        caption_style=body.caption_style.strip(),
        watermark_text=watermark,
        status="draft",
        disclosure=disclosure,
        provenance={},
    )
    db.add(row)
    db.flush()
    audit("avatar.scene.created", scene_id=str(row.id), avatar_id=avatar_id, provider=provider.id)
    return _scene_out(row, db)


@router.get("/v1/avatars/scenes", response_model=list[AvatarSceneOut])
def list_avatar_scenes_endpoint(
    tenant_id: TenantId,
    db: DbSession,
    avatar_id: str | None = Query(default=None, max_length=80),
    status_filter: str | None = Query(default=None, alias="status", max_length=24),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[AvatarSceneOut]:
    """List this tenant's talking avatar scenes."""
    stmt = select(AvatarScene).where(AvatarScene.tenant_id == tenant_id)
    if avatar_id:
        stmt = stmt.where(AvatarScene.avatar_id == avatar_id.strip())
    if status_filter:
        stmt = stmt.where(AvatarScene.status == status_filter.strip())
    rows = db.execute(stmt.order_by(AvatarScene.created_at.desc()).limit(limit)).scalars()
    return [_scene_out(r, db) for r in rows]


@router.get("/v1/avatars/scenes/{scene_id}", response_model=AvatarSceneOut)
def get_avatar_scene_endpoint(scene_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> AvatarSceneOut:
    """Get one talking avatar scene (404 for another tenant)."""
    return _scene_out(_owned_scene(db, tenant_id, scene_id), db)


@router.patch("/v1/avatars/scenes/{scene_id}", response_model=AvatarSceneOut)
def update_avatar_scene_endpoint(
    scene_id: uuid.UUID,
    body: AvatarSceneUpdateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> AvatarSceneOut:
    """Update a talking avatar scene and re-validate license, consent, and anti-impersonation rules."""
    row = _owned_scene(db, tenant_id, scene_id)
    settings = get_settings()
    try:
        new_title = " ".join(body.title.split()).strip() if body.title is not None else row.title
        new_script = body.script.strip() if body.script is not None else row.script
        av.check_public_figure_impersonation(new_title, new_script)

        if body.avatar_id is not None:
            avatar_id, avatar_kind, avatar_name, _default_voice, consent_sha, _ = _resolve_avatar_ref(
                db, tenant_id, body.avatar_id
            )
            row.avatar_id = avatar_id
            row.avatar_kind = avatar_kind
        else:
            _, _, avatar_name, _, consent_sha, _ = _resolve_avatar_ref(db, tenant_id, row.avatar_id)

        if body.lipsync_provider is not None:
            provider = av.validate_lipsync_provider(body.lipsync_provider)
            row.lipsync_provider = provider.id
            row.lipsync_license = provider.license
        else:
            provider = av.validate_lipsync_provider(row.lipsync_provider)

        new_voice = body.voice if body.voice is not None else row.voice
        new_vconsent = (
            body.voice_consent_attestation
            if body.voice_consent_attestation is not None
            else row.voice_consent_attestation
        )
        voice, voice_consent = av.validate_voice_and_consent(
            new_voice,
            new_vconsent,
            settings=settings,
            db=db,
            tenant_id=tenant_id,
        )
        row.voice = voice
        row.voice_consent_attestation = voice_consent
        row.title = new_title
        row.script = new_script
        if body.speed is not None:
            row.speed = body.speed
        if body.width is not None:
            row.width = body.width
        if body.height is not None:
            row.height = body.height
        if body.fps is not None:
            row.fps = body.fps
        if body.background_color is not None:
            row.background_color = av.validate_hex_color(body.background_color)
        if body.caption_style is not None:
            row.caption_style = body.caption_style.strip()
        if body.watermark_text is not None:
            row.watermark_text = av.validate_watermark_text(body.watermark_text)

        row.disclosure = av.build_disclosure_metadata(
            avatar_id=row.avatar_id,
            avatar_kind=row.avatar_kind,
            avatar_name=avatar_name,
            lipsync_provider=provider.id,
            lipsync_license=provider.license,
            voice=row.voice,
            watermark_text=row.watermark_text,
            consent_recorded=bool(consent_sha or row.voice_consent_attestation),
            consent_sha256=consent_sha,
        )
        row.updated_at = utcnow()
    except (av.AvatarError, ProviderError, ValueError) as exc:
        raise _handle_avatar_error(exc) from exc

    db.flush()
    audit("avatar.scene.updated", scene_id=str(row.id))
    return _scene_out(row, db)


@router.delete("/v1/avatars/scenes/{scene_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_avatar_scene_endpoint(scene_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> None:
    """Delete a talking avatar scene and its rendered artifacts."""
    row = _owned_scene(db, tenant_id, scene_id)
    settings = get_settings()
    sdir = settings.data_dir / "avatars" / str(tenant_id) / "scenes" / str(row.id)
    db.delete(row)
    db.flush()
    if sdir.exists():
        shutil.rmtree(sdir, ignore_errors=True)
    audit("avatar.scene.deleted", scene_id=str(scene_id))


@router.post("/v1/avatars/scenes/{scene_id}/render", response_model=AvatarRenderOut)
def render_avatar_scene_endpoint(
    scene_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: AvatarSceneRenderIn | None = None,
) -> AvatarRenderOut:
    """Render an avatar scene to a verified playable MP4 with AI-generated disclosure metadata and watermark."""
    req = body or AvatarSceneRenderIn()
    row = _owned_scene(db, tenant_id, scene_id)
    settings = get_settings()

    if req.async_job:
        from video_studio import worker

        # Pre-validate commercial provider, approval, consent, and impersonation before queuing.
        try:
            provider = av.validate_lipsync_provider(row.lipsync_provider)
            av.check_public_figure_impersonation(row.title, row.script)
            av.validate_voice_and_consent(
                row.voice,
                row.voice_consent_attestation,
                settings=settings,
                db=db,
                tenant_id=tenant_id,
            )
            if provider.requires_external_credentials:
                conn = _get_provider_conn(db, tenant_id, provider.id)
                if conn is None or not conn.approved_for_live_calls or not req.approve_external_provider:
                    raise av.AvatarApprovalRequiredError(
                        f"external lip-sync provider {provider.id!r} requires tenant credentials and explicit approval"
                    )
        except (av.AvatarError, ProviderError, ValueError) as exc:
            raise _handle_avatar_error(exc) from exc

        job = Job(
            tenant_id=tenant_id,
            kind="avatar_render",
            topic=row.title,
            template="minimal",
            status=JobStatus.QUEUED,
            options={
                "scene_type": "avatar",
                "avatar_scene_id": str(row.id),
                "avatar_id": row.avatar_id,
                "lipsync_provider": row.lipsync_provider,
                "approve_external_provider": req.approve_external_provider,
            },
        )
        db.add(job)
        db.flush()
        row.job_id = job.id
        row.status = "queued"
        row.error = None
        row.updated_at = utcnow()
        db.flush()
        worker.enqueue(job.id)
        audit("avatar.scene.queued", scene_id=str(row.id), job_id=str(job.id))
        return AvatarRenderOut(scene=_scene_out(row, db), job_id=job.id, probe=None, artifacts=[])

    try:
        result = av.render_avatar_scene_files(
            scene=row,
            settings=settings,
            db=db,
            approve_external_provider=req.approve_external_provider,
        )
    except (av.AvatarError, ProviderError, ValueError) as exc:
        row.status = "failed"
        row.error = str(exc)
        row.updated_at = utcnow()
        db.flush()
        raise _handle_avatar_error(exc) from exc

    row.status = "rendered"
    row.output_path = result["output_path"]
    row.output_sha256 = result["output_sha256"]
    row.duration_ms = result["duration_ms"]
    row.disclosure = result["disclosure"]
    row.provenance = result["provenance"]
    row.error = None
    row.updated_at = utcnow()
    db.flush()
    audit(
        "avatar.scene.rendered",
        scene_id=str(row.id),
        provider=row.lipsync_provider,
        duration_ms=row.duration_ms,
        output_sha256=row.output_sha256,
    )
    return AvatarRenderOut(
        scene=_scene_out(row, db),
        job_id=row.job_id,
        probe=result["probe"],
        artifacts=result["artifacts"],
    )


@router.get("/v1/avatars/scenes/{scene_id}/disclosure", response_model=AvatarDisclosureOut)
def get_avatar_scene_disclosure_endpoint(
    scene_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> AvatarDisclosureOut:
    """Return the mandatory AI-generated disclosure and cryptographic provenance metadata for an avatar scene."""
    row = _owned_scene(db, tenant_id, scene_id)
    return AvatarDisclosureOut(
        scene_id=row.id,
        ai_generated=True,
        disclosure=dict(row.disclosure or {}),
        provenance=dict(row.provenance or {}),
    )


@router.get("/v1/avatars/scenes/{scene_id}/artifacts/{filename}")
def download_avatar_scene_artifact_endpoint(
    scene_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download a rendered avatar artifact (output.mp4, preview.png, metadata.json, provenance.json, captions.srt)."""
    if filename not in av.ALLOWED_ARTIFACT_NAMES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    row = _owned_scene(db, tenant_id, scene_id)
    if not row.output_path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "avatar scene has not been rendered yet")
    settings = get_settings()
    base = (settings.data_dir / "avatars" / str(tenant_id) / "scenes" / str(row.id)).resolve()
    target: Path = (base / filename).resolve()
    if target.parent != base or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact file not found")
    return FileResponse(path=str(target), media_type=_MEDIA_TYPES[filename], filename=filename)
