"""Consistent characters and photo-to-effect clips HTTP API (VS-10-008).

Routes (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  GET    /v1/characters/rigs                         list built-in commercial-safe VS-14 SVG rigs
  POST   /v1/characters                              create a consistent character (rig, doodle, or photo_reference)
  GET    /v1/characters                              list this tenant's active characters
  GET    /v1/characters/{character_id}               fetch one character (404 for missing or another tenant's)
  PATCH  /v1/characters/{character_id}               update character metadata or consent attestation
  DELETE /v1/characters/{character_id}               soft-delete a character and unlink its files
  PUT    /v1/characters/{character_id}/references    upload a verified PNG/JPEG/WebP reference photo
  PUT    /v1/characters/{character_id}/rig           upload a custom VS-14 SVG rig + RigManifest
  POST   /v1/characters/{character_id}/train         train/compile character identity pack once (idempotent)
  GET    /v1/characters/{character_id}/pose-sheet    download the trained character's pose/reference sheet PNG

  GET    /v1/photo-effects/presets                   list supported photo-to-effect presets & motions
  POST   /v1/photo-effects                           render a photo-to-effect MP4 clip (JSON: character/media/base64)
  POST   /v1/photo-effects/upload                    render a photo-to-effect MP4 clip from a multipart image upload
  GET    /v1/photo-effects                           list this tenant's photo-to-effect clips
  GET    /v1/photo-effects/{clip_id}                 fetch one photo-to-effect clip with ffprobe verify metadata
  GET    /v1/photo-effects/{clip_id}/files/{filename} download output.mp4 or verify.json
  DELETE /v1/photo-effects/{clip_id}                 soft-delete a photo-to-effect clip and unlink its files

Pass a trained character's UUID as `character_id` in `POST /v1/jobs` to reuse it across jobs.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from video_studio import characters as ch
from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()


class ConsentAttestationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: str = Field(min_length=1, max_length=200)
    when: str = Field(min_length=1, max_length=64)
    scope: str = Field(min_length=1, max_length=500)
    confirmed: bool = True
    attested_by: str | None = Field(default=None, max_length=160)


class ConsentAttestationOut(BaseModel):
    who: str
    when: str
    scope: str
    confirmed: bool
    attested_by: str | None = None


class CharacterReferenceOut(BaseModel):
    reference_id: str
    filename: str
    canonical_ext: str
    sha256: str
    size_bytes: int
    width: int
    height: int
    label: str | None = None
    created_at: str


class CharacterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    kind: ch.CharacterKind = "rig"
    slug: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=1000)
    appearance_notes: str | None = Field(default=None, max_length=2000)
    rig_id: str | None = Field(default=None, max_length=64)
    doodle_sheet: dict[str, Any] | None = None
    default_voice: str | None = Field(default=None, max_length=120)
    depicts_real_person: bool | None = None
    consent_attestation: ConsentAttestationIn | None = None
    rights_basis: ch.RightsBasis | None = None


class CharacterPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    appearance_notes: str | None = Field(default=None, max_length=2000)
    default_voice: str | None = Field(default=None, max_length=120)
    consent_attestation: ConsentAttestationIn | None = None


class CharacterRigUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    svg_text: str = Field(min_length=1, max_length=ch.MAX_RIG_SVG_BYTES)
    manifest: dict[str, Any]


class CharacterTrainIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False


class CharacterOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    kind: ch.CharacterKind
    description: str | None
    appearance_notes: str | None
    rig_id: str | None
    doodle_sheet: dict[str, Any] | None
    default_voice: str | None
    depicts_real_person: bool
    consent_attestation: ConsentAttestationOut | None
    rights_basis: ch.RightsBasis
    training_status: ch.TrainingStatus
    training_version: int
    identity_hash: str | None
    pose_sheet_sha256: str | None
    pose_sheet_size_bytes: int | None
    references: list[CharacterReferenceOut]
    reference_count: int
    jobs_used_count: int
    recent_job_ids: list[str]
    storage_bytes: int
    trained_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CharacterTrainOut(BaseModel):
    character: CharacterOut
    retrained: bool


class CharacterDeleteOut(BaseModel):
    deleted: bool
    id: uuid.UUID


class RigSummaryOut(BaseModel):
    rig_id: str
    version: int
    parts: list[str]
    mouth_shapes: list[str]
    rights_basis: str
    rights_record_id: str
    pose_sheet_sha256: str


class PhotoEffectPresetOut(BaseModel):
    id: ch.PhotoEffectPreset
    label: str
    description: str
    motion: str
    look: str
    vignette: float


class PhotoEffectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str | None = Field(default=None, min_length=1)
    filename: str = Field(default="photo.png", max_length=120)
    character_id: uuid.UUID | None = None
    source_media_id: uuid.UUID | None = None
    effect: ch.PhotoEffectPreset = "ken_burns_zoom_in"
    duration_s: float = Field(default=4.0, ge=ch.MIN_CLIP_DURATION_S, le=ch.MAX_CLIP_DURATION_S, allow_inf_nan=False)
    aspect: ch.AspectPreset = "vertical"
    fps: int = 30
    caption_text: str | None = Field(default=None, max_length=200)
    depicts_real_person: bool | None = None
    consent_attestation: ConsentAttestationIn | None = None
    rights_basis: ch.RightsBasis | None = None
    model_hint: str | None = Field(default=None, max_length=120)


class PhotoEffectClipOut(BaseModel):
    id: uuid.UUID
    effect: ch.PhotoEffectPreset
    motion: str
    aspect: ch.AspectPreset
    width: int
    height: int
    fps: int
    duration_ms: int
    caption_text: str | None
    character_id: uuid.UUID | None
    source_media_id: str | None
    source_sha256: str
    output_sha256: str
    output_size_bytes: int
    depicts_real_person: bool
    consent_attestation: ConsentAttestationOut | None
    rights_basis: ch.RightsBasis
    verify: dict[str, Any]
    provenance: dict[str, Any]
    created_at: datetime


class PhotoEffectDeleteOut(BaseModel):
    deleted: bool
    id: uuid.UUID


def _root():
    return ch.characters_root(get_settings().data_dir)


def _raise_for_error(exc: ch.CharacterError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _char_out(c: ch.Character) -> CharacterOut:
    return CharacterOut.model_validate(c.to_dict())


def _clip_out(clip: ch.PhotoEffectClip) -> PhotoEffectClipOut:
    return PhotoEffectClipOut.model_validate(clip.to_dict())


def _consent_in(raw: ConsentAttestationIn | None) -> ch.ConsentAttestation | None:
    if raw is None:
        return None
    return ch.ConsentAttestation(
        who=raw.who,
        when=raw.when,
        scope=raw.scope,
        confirmed=raw.confirmed,
        attested_by=raw.attested_by,
    )


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    header_len = request.headers.get("content-length")
    if header_len is not None:
        try:
            if int(header_len) > max_bytes:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE,
                    f"upload exceeds maximum size of {max_bytes} bytes",
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"upload exceeds maximum size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


# ---------- Character routes ----------


@router.get("/v1/characters/rigs", response_model=list[RigSummaryOut])
def list_character_rigs(tenant_id: TenantId) -> list[RigSummaryOut]:
    """List the built-in commercial-safe VS-14 SVG character rigs."""
    _ = tenant_id
    return [RigSummaryOut.model_validate(r) for r in ch.available_rigs()]


@router.post("/v1/characters", status_code=status.HTTP_201_CREATED, response_model=CharacterOut)
def create_character_route(body: CharacterCreate, tenant_id: TenantId) -> CharacterOut:
    """Create a tenant-owned character definition (rig, doodle, or photo_reference)."""
    try:
        created = ch.create_character(
            _root(),
            tenant_id,
            name=body.name,
            kind=body.kind,
            slug=body.slug,
            description=body.description,
            appearance_notes=body.appearance_notes,
            rig_id=body.rig_id,
            doodle_sheet=body.doodle_sheet,
            default_voice=body.default_voice,
            depicts_real_person=body.depicts_real_person,
            consent_attestation=_consent_in(body.consent_attestation),
            rights_basis=body.rights_basis,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("character.created", character_id=str(created.character_id), kind=created.kind)
    return _char_out(created)


@router.get("/v1/characters", response_model=list[CharacterOut])
def list_characters_route(tenant_id: TenantId) -> list[CharacterOut]:
    """List this tenant's active characters."""
    return [_char_out(c) for c in ch.list_characters(_root(), tenant_id)]


@router.get("/v1/characters/{character_id}", response_model=CharacterOut)
def get_character_route(character_id: str, tenant_id: TenantId) -> CharacterOut:
    """Fetch one tenant-owned character (404 for missing or another tenant's)."""
    try:
        return _char_out(ch.get_character(_root(), tenant_id, character_id))
    except ch.CharacterError as exc:
        _raise_for_error(exc)


@router.patch("/v1/characters/{character_id}", response_model=CharacterOut)
def update_character_route(character_id: str, body: CharacterPatch, tenant_id: TenantId) -> CharacterOut:
    """Update metadata or consent attestation on a tenant-owned character."""
    try:
        updated = ch.update_character(
            _root(),
            tenant_id,
            character_id,
            name=body.name,
            description=body.description,
            appearance_notes=body.appearance_notes,
            default_voice=body.default_voice,
            consent_attestation=_consent_in(body.consent_attestation),
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("character.updated", character_id=str(updated.character_id))
    return _char_out(updated)


@router.delete("/v1/characters/{character_id}", response_model=CharacterDeleteOut)
def delete_character_route(character_id: str, tenant_id: TenantId) -> CharacterDeleteOut:
    """Soft-delete a tenant-owned character and unlink its reference/pose files."""
    try:
        cid = ch._parse_uuid(character_id, "character_id")
        ch.delete_character(_root(), tenant_id, cid)
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("character.deleted", character_id=str(cid))
    return CharacterDeleteOut(deleted=True, id=cid)


@router.put("/v1/characters/{character_id}/references", response_model=CharacterOut)
async def upload_character_reference_route(
    character_id: str,
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(max_length=120)] = "reference.png",
    label: Annotated[str | None, Query(max_length=80)] = None,
) -> CharacterOut:
    """Upload a verified PNG/JPEG/WebP reference photo for a tenant-owned character."""
    raw = await _read_bounded_body(request, ch.MAX_IMAGE_BYTES)
    try:
        updated = await run_in_threadpool(
            ch.add_character_reference,
            _root(),
            tenant_id,
            character_id,
            raw,
            filename=filename,
            label=label,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("character.reference_added", character_id=str(updated.character_id), count=len(updated.references))
    return _char_out(updated)


@router.put("/v1/characters/{character_id}/rig", response_model=CharacterOut)
def upload_character_rig_route(
    character_id: str,
    body: CharacterRigUpload,
    tenant_id: TenantId,
) -> CharacterOut:
    """Attach a custom VS-14 SVG rig + RigManifest validated via `check_rig`."""
    try:
        updated = ch.upload_custom_rig(
            _root(),
            tenant_id,
            character_id,
            svg_text=body.svg_text,
            manifest_data=body.manifest,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("character.rig_uploaded", character_id=str(updated.character_id))
    return _char_out(updated)


@router.post("/v1/characters/{character_id}/train", response_model=CharacterTrainOut)
async def train_character_route(
    character_id: str,
    tenant_id: TenantId,
    body: CharacterTrainIn | None = None,
) -> CharacterTrainOut:
    """Train/compile a character once into a reusable SHA-256 identity pack + pose sheet."""
    force = bool(body.force) if body is not None else False
    try:
        trained, retrained = await run_in_threadpool(
            ch.train_character,
            _root(),
            tenant_id,
            character_id,
            force=force,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit(
        "character.trained",
        character_id=str(trained.character_id),
        version=trained.training_version,
        retrained=retrained,
    )
    return CharacterTrainOut(character=_char_out(trained), retrained=retrained)


@router.get("/v1/characters/{character_id}/pose-sheet")
def download_character_pose_sheet_route(character_id: str, tenant_id: TenantId) -> FileResponse:
    """Download the trained character's verified pose/reference sheet PNG."""
    try:
        path = ch.get_character_pose_sheet_path(_root(), tenant_id, character_id)
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    return FileResponse(path, media_type="image/png", filename="pose_sheet.png")


# ---------- Photo-to-effect clip routes ----------


@router.get("/v1/photo-effects/presets", response_model=list[PhotoEffectPresetOut])
def list_photo_effect_presets_route(tenant_id: TenantId) -> list[PhotoEffectPresetOut]:
    """List supported photo-to-effect presets and their underlying canonical motion moves."""
    _ = tenant_id
    return [PhotoEffectPresetOut.model_validate(p) for p in ch.list_photo_effect_presets()]


@router.post("/v1/photo-effects", status_code=status.HTTP_201_CREATED, response_model=PhotoEffectClipOut)
async def create_photo_effect_route(body: PhotoEffectCreate, tenant_id: TenantId) -> PhotoEffectClipOut:
    """Render a photo-to-effect MP4 clip from one image (character_id, source_media_id, or image_base64)."""
    image_bytes: bytes | None = None
    if body.image_base64 is not None:
        raw_b64 = body.image_base64.strip()
        if raw_b64.startswith("data:") and "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            image_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"invalid image_base64: {exc}") from exc
    try:
        clip = await run_in_threadpool(
            ch.create_photo_effect_clip,
            _root(),
            tenant_id,
            image_bytes=image_bytes,
            filename=body.filename,
            character_id=body.character_id,
            source_media_id=str(body.source_media_id) if body.source_media_id else None,
            effect=body.effect,
            duration_s=body.duration_s,
            aspect=body.aspect,
            fps=body.fps,
            caption_text=body.caption_text,
            depicts_real_person=body.depicts_real_person,
            consent_attestation=_consent_in(body.consent_attestation),
            rights_basis=body.rights_basis,
            model_hint=body.model_hint,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("photo_effect.created", clip_id=str(clip.clip_id), effect=clip.effect)
    return _clip_out(clip)


@router.post("/v1/photo-effects/upload", status_code=status.HTTP_201_CREATED, response_model=PhotoEffectClipOut)
async def upload_photo_effect_route(
    tenant_id: TenantId,
    file: Annotated[UploadFile, File(...)],
    effect: Annotated[ch.PhotoEffectPreset, Form()] = "ken_burns_zoom_in",
    duration_s: Annotated[float, Form()] = 4.0,
    aspect: Annotated[ch.AspectPreset, Form()] = "vertical",
    fps: Annotated[int, Form()] = 30,
    caption_text: Annotated[str | None, Form()] = None,
    depicts_real_person: Annotated[bool, Form()] = True,
    consent_who: Annotated[str | None, Form()] = None,
    consent_when: Annotated[str | None, Form()] = None,
    consent_scope: Annotated[str | None, Form()] = None,
    consent_attested_by: Annotated[str | None, Form()] = None,
    rights_basis: Annotated[ch.RightsBasis, Form()] = "customer-owned",
) -> PhotoEffectClipOut:
    """Render a photo-to-effect MP4 clip directly from a multipart uploaded image file."""
    data = await file.read(ch.MAX_IMAGE_BYTES + 1)
    if len(data) > ch.MAX_IMAGE_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"image exceeds maximum size of {ch.MAX_IMAGE_BYTES} bytes",
        )
    consent: ch.ConsentAttestation | None = None
    if any(v is not None for v in (consent_who, consent_when, consent_scope)):
        consent = ch.ConsentAttestation(
            who=consent_who or "",
            when=consent_when or "",
            scope=consent_scope or "",
            confirmed=True,
            attested_by=consent_attested_by,
        )
    try:
        clip = await run_in_threadpool(
            ch.create_photo_effect_clip,
            _root(),
            tenant_id,
            image_bytes=data,
            filename=file.filename or "photo.png",
            effect=effect,
            duration_s=duration_s,
            aspect=aspect,
            fps=fps,
            caption_text=caption_text,
            depicts_real_person=depicts_real_person,
            consent_attestation=consent,
            rights_basis=rights_basis,
        )
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("photo_effect.uploaded", clip_id=str(clip.clip_id), effect=clip.effect)
    return _clip_out(clip)


@router.get("/v1/photo-effects", response_model=list[PhotoEffectClipOut])
def list_photo_effects_route(tenant_id: TenantId) -> list[PhotoEffectClipOut]:
    """List this tenant's rendered photo-to-effect clips."""
    return [_clip_out(c) for c in ch.list_photo_effect_clips(_root(), tenant_id)]


@router.get("/v1/photo-effects/{clip_id}", response_model=PhotoEffectClipOut)
def get_photo_effect_route(clip_id: str, tenant_id: TenantId) -> PhotoEffectClipOut:
    """Fetch one tenant-owned photo-to-effect clip (404 for missing or another tenant's)."""
    try:
        return _clip_out(ch.get_photo_effect_clip(_root(), tenant_id, clip_id))
    except ch.CharacterError as exc:
        _raise_for_error(exc)


@router.get("/v1/photo-effects/{clip_id}/files/{filename}")
def download_photo_effect_file_route(clip_id: str, filename: str, tenant_id: TenantId) -> FileResponse:
    """Download `output.mp4` or `verify.json` for a tenant-owned photo-to-effect clip."""
    try:
        path = ch.get_photo_effect_file_path(_root(), tenant_id, clip_id, filename)
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    media_type = "video/mp4" if filename.endswith(".mp4") else "application/json"
    return FileResponse(path, media_type=media_type, filename=filename)


@router.delete("/v1/photo-effects/{clip_id}", response_model=PhotoEffectDeleteOut)
def delete_photo_effect_route(clip_id: str, tenant_id: TenantId) -> PhotoEffectDeleteOut:
    """Soft-delete a tenant-owned photo-to-effect clip and unlink its stored files."""
    try:
        cid = ch._parse_uuid(clip_id, "clip_id")
        ch.delete_photo_effect_clip(_root(), tenant_id, cid)
    except ch.CharacterError as exc:
        _raise_for_error(exc)
    audit("photo_effect.deleted", clip_id=str(cid))
    return PhotoEffectDeleteOut(deleted=True, id=cid)
