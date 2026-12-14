"""Custom avatar of yourself HTTP API (VS-10-005).

GET    /v1/self-avatars/consent-template                           consent template & recording policy
POST   /v1/self-avatars                                            enroll self-avatar (video + recorded consent)
GET    /v1/self-avatars                                            list tenant's self-avatars
GET    /v1/self-avatars/{avatar_id}                                get one self-avatar (404 across tenants)
PATCH  /v1/self-avatars/{avatar_id}                                update self-avatar defaults (404 across tenants)
DELETE /v1/self-avatars/{avatar_id}                                permanently delete avatar, media & renders
GET    /v1/self-avatars/{avatar_id}/consent                        inspect recorded consent metadata (404 cross-tenant)
GET    /v1/self-avatars/{avatar_id}/media/{kind}                   download portrait.png, source_video, consent audio
POST   /v1/self-avatars/{avatar_id}/renders                        render talking-head MP4 with disclosure & provenance
GET    /v1/self-avatars/{avatar_id}/renders                        list renders for a self-avatar (404 across tenants)
GET    /v1/self-avatars/{avatar_id}/renders/{render_id}            inspect one render (404 across tenants)
GET    /v1/self-avatars/{avatar_id}/renders/{render_id}/provenance inspect AI disclosure & provenance manifest
GET    /v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/{filename}  download render artifacts
DELETE /v1/self-avatars/{avatar_id}/renders/{render_id}            delete one render & its artifacts on request
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from video_studio import self_avatars as sa
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import SelfAvatar, SelfAvatarRender, utcnow
from video_studio.observability import audit

router = APIRouter()

_ARTIFACT_MEDIA_TYPES = {
    "output.mp4": "video/mp4",
    "preview.png": "image/png",
    "metadata.json": "application/json",
    "provenance.json": "application/json",
    "captions.srt": "application/x-subrip",
}


# ---------- Pydantic Schemas ----------


class SelfAvatarConsentTemplateOut(BaseModel):
    template_statement: str
    self_only: bool
    requires_recorded_video: bool
    requires_recorded_consent_statement: bool
    deletion_on_request: bool
    source_video_requirements: dict[str, Any]
    consent_recording_requirements: dict[str, Any]
    commercial_lipsync_providers: list[dict[str, Any]]
    prohibited_non_commercial_providers: list[str]
    voice_consent_reuse: dict[str, Any]


class SelfAvatarCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    source_video_upload_id: uuid.UUID | None = None
    source_video_base64: str | None = Field(default=None, max_length=30_000_000)
    source_video_filename: str | None = Field(default=None, max_length=200)
    consent_recording_upload_id: uuid.UUID | None = None
    consent_recording_base64: str | None = Field(default=None, max_length=30_000_000)
    consent_recording_filename: str | None = Field(default=None, max_length=200)
    consent_attestation: sa.SelfAvatarConsentAttestation
    default_voice: str = Field(default=sa.DEFAULT_VOICE, min_length=2, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    style_preset: str = Field(default=sa.DEFAULT_STYLE_PRESET, min_length=1, max_length=32)
    watermark_text: str = Field(default=sa.DEFAULT_WATERMARK_TEXT, min_length=4, max_length=80)


class SelfAvatarUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    default_voice: str | None = Field(default=None, min_length=2, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    style_preset: str | None = Field(default=None, min_length=1, max_length=32)
    watermark_text: str | None = Field(default=None, min_length=4, max_length=80)


class SelfAvatarOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    account_holder_name: str
    source_video_sha256: str
    source_video_duration_ms: int
    source_video_width: int
    source_video_height: int
    portrait_sha256: str
    consent_recording_sha256: str
    consent_recording_duration_ms: int
    consent_method: str
    consent_recorded: bool = True
    default_voice: str
    voice_consent_recorded: bool
    style_preset: str
    watermark_text: str
    created_at: datetime
    updated_at: datetime


class SelfAvatarConsentOut(BaseModel):
    avatar_id: uuid.UUID
    account_holder_name: str
    consent_method: str
    consent_recording_sha256: str
    consent_recording_duration_ms: int
    consent_attestation: dict[str, Any]
    source_video_sha256: str
    voice_consent_recorded: bool
    created_at: datetime


class SelfAvatarDeletionReceiptOut(BaseModel):
    deleted: bool
    avatar_id: uuid.UUID
    deleted_at: datetime
    renders_removed: int
    files_removed: int
    source_video_purged: bool
    consent_recording_purged: bool


class SelfAvatarRenderCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=200)
    script: str = Field(min_length=5, max_length=4000)
    voice: str | None = Field(default=None, min_length=2, max_length=80)
    voice_consent_attestation: str | None = Field(default=None, max_length=500)
    speed: float = Field(default=1.0, ge=0.7, le=1.3, allow_inf_nan=False)
    lipsync_provider: str = Field(default=sa.DEFAULT_LIPSYNC_PROVIDER, min_length=2, max_length=32)
    width: int = Field(default=1080, ge=360, le=2160)
    height: int = Field(default=1920, ge=360, le=3840)
    fps: int = Field(default=30, ge=24, le=60)
    background_color: str = Field(default=sa.DEFAULT_BACKGROUND_COLOR, min_length=7, max_length=16)
    caption_style: str = Field(default=sa.DEFAULT_CAPTION_STYLE, min_length=1, max_length=32)
    watermark_text: str | None = Field(default=None, min_length=4, max_length=80)


class SelfAvatarRenderOut(BaseModel):
    id: uuid.UUID
    avatar_id: uuid.UUID
    title: str
    script: str
    voice: str
    voice_consent_recorded: bool
    speed: float
    lipsync_provider: str
    lipsync_license: str
    width: int
    height: int
    fps: int
    background_color: str
    caption_style: str
    watermark_text: str
    status: str
    output_sha256: str | None = None
    duration_ms: int | None = None
    disclosure: dict[str, Any]
    provenance: dict[str, Any]
    artifacts: dict[str, str]
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class SelfAvatarProvenanceOut(BaseModel):
    render_id: uuid.UUID
    avatar_id: uuid.UUID
    ai_generated: bool
    disclosure: dict[str, Any]
    provenance: dict[str, Any]


class SelfAvatarRenderDeletionReceiptOut(BaseModel):
    deleted: bool
    avatar_id: uuid.UUID
    render_id: uuid.UUID
    deleted_at: datetime
    files_removed: int


# ---------- Helpers ----------


def _avatar_out(row: SelfAvatar) -> SelfAvatarOut:
    return SelfAvatarOut(
        id=row.id,
        name=row.name,
        description=row.description,
        account_holder_name=row.account_holder_name,
        source_video_sha256=row.source_video_sha256,
        source_video_duration_ms=row.source_video_duration_ms,
        source_video_width=row.source_video_width,
        source_video_height=row.source_video_height,
        portrait_sha256=row.portrait_sha256,
        consent_recording_sha256=row.consent_recording_sha256,
        consent_recording_duration_ms=row.consent_recording_duration_ms,
        consent_method=row.consent_method,
        consent_recorded=True,
        default_voice=row.default_voice,
        voice_consent_recorded=bool(row.voice_consent_attestation),
        style_preset=row.style_preset,
        watermark_text=row.watermark_text,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _render_out(row: SelfAvatarRender) -> SelfAvatarRenderOut:
    base = f"/v1/self-avatars/{row.avatar_id}/renders/{row.id}/artifacts"
    artifacts = (
        {name: f"{base}/{name}" for name in sorted(sa.ALLOWED_ARTIFACT_NAMES)} if row.status == "succeeded" else {}
    )
    return SelfAvatarRenderOut(
        id=row.id,
        avatar_id=row.avatar_id,
        title=row.title,
        script=row.script,
        voice=row.voice,
        voice_consent_recorded=bool(row.voice_consent_attestation),
        speed=row.speed,
        lipsync_provider=row.lipsync_provider,
        lipsync_license=row.lipsync_license,
        width=row.width,
        height=row.height,
        fps=row.fps,
        background_color=row.background_color,
        caption_style=row.caption_style,
        watermark_text=row.watermark_text,
        status=row.status,
        output_sha256=row.output_sha256,
        duration_ms=row.duration_ms,
        disclosure=dict(row.disclosure or {}),
        provenance=dict(row.provenance or {}),
        artifacts=artifacts,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _translate_error(exc: Exception) -> HTTPException:
    if isinstance(exc, sa.SelfAvatarNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, sa.SelfAvatarConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (sa.SelfAvatarValidationError, ValueError)):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


# ---------- Routes ----------


@router.get("/v1/self-avatars/consent-template", response_model=SelfAvatarConsentTemplateOut)
def get_consent_template(_tenant_id: TenantId) -> SelfAvatarConsentTemplateOut:
    return SelfAvatarConsentTemplateOut(**sa.consent_template_payload())


@router.post("/v1/self-avatars", status_code=status.HTTP_201_CREATED, response_model=SelfAvatarOut)
def create_self_avatar(
    body: SelfAvatarCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarOut:
    settings = get_settings()
    try:
        row = sa.create_self_avatar(
            db,
            settings,
            tenant_id,
            name=body.name,
            description=body.description,
            consent_attestation=body.consent_attestation,
            source_video_upload_id=body.source_video_upload_id,
            source_video_base64=body.source_video_base64,
            source_video_filename=body.source_video_filename,
            consent_recording_upload_id=body.consent_recording_upload_id,
            consent_recording_base64=body.consent_recording_base64,
            consent_recording_filename=body.consent_recording_filename,
            default_voice=body.default_voice,
            voice_consent_attestation=body.voice_consent_attestation,
            style_preset=body.style_preset,
            watermark_text=body.watermark_text,
        )
    except (sa.SelfAvatarError, ValueError) as exc:
        raise _translate_error(exc) from exc
    return _avatar_out(row)


@router.get("/v1/self-avatars", response_model=list[SelfAvatarOut])
def list_self_avatars(
    tenant_id: TenantId,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[SelfAvatarOut]:
    rows = db.scalars(
        select(SelfAvatar).where(SelfAvatar.tenant_id == tenant_id).order_by(SelfAvatar.created_at.desc()).limit(limit)
    ).all()
    return [_avatar_out(r) for r in rows]


@router.get("/v1/self-avatars/{avatar_id}", response_model=SelfAvatarOut)
def get_self_avatar(
    avatar_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarOut:
    try:
        row = sa.get_owned_self_avatar(db, tenant_id, avatar_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return _avatar_out(row)


@router.patch("/v1/self-avatars/{avatar_id}", response_model=SelfAvatarOut)
def update_self_avatar(
    avatar_id: uuid.UUID,
    body: SelfAvatarUpdateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarOut:
    try:
        row = sa.get_owned_self_avatar(db, tenant_id, avatar_id)
        if all(
            v is None
            for v in (
                body.name,
                body.description,
                body.default_voice,
                body.voice_consent_attestation,
                body.style_preset,
                body.watermark_text,
            )
        ):
            raise sa.SelfAvatarValidationError("provide at least one field to update")

        if body.name is not None:
            cleaned = sa._clean_text(body.name, field="name")
            if not cleaned:
                raise sa.SelfAvatarValidationError("name cannot be blank")
            sa.check_impersonation_and_self_only(cleaned, field="name")
            row.name = cleaned
        if body.description is not None:
            cleaned_desc = sa._clean_text(body.description, field="description")
            if cleaned_desc:
                sa.check_impersonation_and_self_only(cleaned_desc, field="description")
            row.description = cleaned_desc
        if body.default_voice is not None or body.voice_consent_attestation is not None:
            next_voice = body.default_voice if body.default_voice is not None else row.default_voice
            next_consent = (
                body.voice_consent_attestation
                if body.voice_consent_attestation is not None
                else row.voice_consent_attestation
            )
            cleaned_voice, cleaned_consent = sa.validate_voice_choice(db, tenant_id, next_voice, next_consent)
            row.default_voice = cleaned_voice
            row.voice_consent_attestation = cleaned_consent
        if body.style_preset is not None:
            row.style_preset = sa.validate_style_preset(body.style_preset)
        if body.watermark_text is not None:
            row.watermark_text = sa.validate_watermark_text(body.watermark_text)
        row.updated_at = utcnow()
        db.flush()
    except (sa.SelfAvatarError, ValueError) as exc:
        raise _translate_error(exc) from exc

    audit("self_avatar.updated", tenant_id=str(tenant_id), avatar_id=str(avatar_id))
    return _avatar_out(row)


@router.delete("/v1/self-avatars/{avatar_id}", response_model=SelfAvatarDeletionReceiptOut)
def delete_self_avatar(
    avatar_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarDeletionReceiptOut:
    settings = get_settings()
    try:
        receipt = sa.delete_self_avatar_on_request(db, settings, tenant_id, avatar_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return SelfAvatarDeletionReceiptOut(**receipt)


@router.get("/v1/self-avatars/{avatar_id}/consent", response_model=SelfAvatarConsentOut)
def get_self_avatar_consent(
    avatar_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarConsentOut:
    try:
        row = sa.get_owned_self_avatar(db, tenant_id, avatar_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return SelfAvatarConsentOut(
        avatar_id=row.id,
        account_holder_name=row.account_holder_name,
        consent_method=row.consent_method,
        consent_recording_sha256=row.consent_recording_sha256,
        consent_recording_duration_ms=row.consent_recording_duration_ms,
        consent_attestation=dict(row.consent_attestation or {}),
        source_video_sha256=row.source_video_sha256,
        voice_consent_recorded=bool(row.voice_consent_attestation),
        created_at=row.created_at,
    )


@router.get("/v1/self-avatars/{avatar_id}/media/{kind}")
def download_self_avatar_media(
    avatar_id: uuid.UUID,
    kind: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    try:
        row = sa.get_owned_self_avatar(db, tenant_id, avatar_id)
        path, media_type = sa.media_path_for(row, kind)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return FileResponse(path=str(path), media_type=media_type, filename=path.name)


@router.post(
    "/v1/self-avatars/{avatar_id}/renders",
    status_code=status.HTTP_201_CREATED,
    response_model=SelfAvatarRenderOut,
)
def create_self_avatar_render(
    avatar_id: uuid.UUID,
    body: SelfAvatarRenderCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarRenderOut:
    settings = get_settings()
    try:
        row = sa.render_self_avatar_video(
            db,
            settings,
            tenant_id,
            avatar_id,
            title=body.title,
            script=body.script,
            voice=body.voice,
            voice_consent_attestation=body.voice_consent_attestation,
            speed=body.speed,
            lipsync_provider=body.lipsync_provider,
            width=body.width,
            height=body.height,
            fps=body.fps,
            background_color=body.background_color,
            caption_style=body.caption_style,
            watermark_text=body.watermark_text,
        )
    except (sa.SelfAvatarError, ValueError) as exc:
        raise _translate_error(exc) from exc
    return _render_out(row)


@router.get("/v1/self-avatars/{avatar_id}/renders", response_model=list[SelfAvatarRenderOut])
def list_self_avatar_renders(
    avatar_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[SelfAvatarRenderOut]:
    try:
        sa.get_owned_self_avatar(db, tenant_id, avatar_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    rows = db.scalars(
        select(SelfAvatarRender)
        .where(SelfAvatarRender.avatar_id == avatar_id, SelfAvatarRender.tenant_id == tenant_id)
        .order_by(SelfAvatarRender.created_at.desc())
        .limit(limit)
    ).all()
    return [_render_out(r) for r in rows]


@router.get("/v1/self-avatars/{avatar_id}/renders/{render_id}", response_model=SelfAvatarRenderOut)
def get_self_avatar_render(
    avatar_id: uuid.UUID,
    render_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarRenderOut:
    try:
        row = sa.get_owned_self_avatar_render(db, tenant_id, avatar_id, render_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return _render_out(row)


@router.get(
    "/v1/self-avatars/{avatar_id}/renders/{render_id}/provenance",
    response_model=SelfAvatarProvenanceOut,
)
def get_self_avatar_render_provenance(
    avatar_id: uuid.UUID,
    render_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarProvenanceOut:
    try:
        row = sa.get_owned_self_avatar_render(db, tenant_id, avatar_id, render_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return SelfAvatarProvenanceOut(
        render_id=row.id,
        avatar_id=row.avatar_id,
        ai_generated=True,
        disclosure=dict(row.disclosure or {}),
        provenance=dict(row.provenance or {}),
    )


@router.get("/v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/{filename}")
def download_self_avatar_artifact(
    avatar_id: uuid.UUID,
    render_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    settings = get_settings()
    try:
        sa.get_owned_self_avatar_render(db, tenant_id, avatar_id, render_id)
        path = sa.artifact_path_for(settings, tenant_id, avatar_id, render_id, filename)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    media_type = _ARTIFACT_MEDIA_TYPES.get(filename, "application/octet-stream")
    return FileResponse(path=str(path), media_type=media_type, filename=filename)


@router.delete(
    "/v1/self-avatars/{avatar_id}/renders/{render_id}",
    response_model=SelfAvatarRenderDeletionReceiptOut,
)
def delete_self_avatar_render(
    avatar_id: uuid.UUID,
    render_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> SelfAvatarRenderDeletionReceiptOut:
    settings = get_settings()
    try:
        receipt = sa.delete_self_avatar_render_on_request(db, settings, tenant_id, avatar_id, render_id)
    except sa.SelfAvatarError as exc:
        raise _translate_error(exc) from exc
    return SelfAvatarRenderDeletionReceiptOut(**receipt)
