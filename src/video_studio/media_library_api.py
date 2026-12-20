"""Tenant media library HTTP API (`/v1/media`).

Routes (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  POST   /v1/media                        Upload image, clip, logo, or music with mandatory rights attestation
  GET    /v1/media                        List ready items in the authenticated tenant's library
  GET    /v1/media/items/{media_id}       Inspect one owned media item (including attestation & provenance)
  GET    /v1/media/items/{media_id}/content  Download verified bytes (recovering from ObjectStore on cold cache)
  DELETE /v1/media/items/{media_id}       Delete item from local cache, catalog, and ObjectStore prefix

Note: `GET /v1/media/{token}` remains the unauthenticated signed job-artifact download route in `api.py`.
"""

from __future__ import annotations

import logging
import os
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from video_studio import media_library as ml
from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import Tenant
from video_studio.objectstore import ObjectStore, from_settings
from video_studio.observability import audit

router = APIRouter()
log = logging.getLogger(__name__)

_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming read chunks


class RightsAttestationOut(BaseModel):
    rights_attested: bool
    attested_by: str
    attested_at: str
    license_basis: str
    attribution: str | None = None


class MediaItemOut(BaseModel):
    media_id: str
    tenant_id: str
    category: ml.MediaCategory
    filename: str
    object_key: str
    content_type: str
    canonical_ext: str
    container: str
    size_bytes: int
    sha256: str
    width: int | None
    height: int | None
    duration_ms: int | None
    has_alpha: bool
    video_codec: str | None
    audio_codec: str | None
    sample_rate: int | None
    channels: int | None
    tags: list[str]
    attestation: RightsAttestationOut
    provenance: dict[str, Any]
    created_at: str


class MediaDeleteOut(BaseModel):
    deleted: bool
    media_id: str


def _object_store(settings: Settings) -> ObjectStore | None:
    """Return the configured S3-compatible ObjectStore when enabled, else None."""
    if settings.storage_backend == "s3":
        return from_settings(settings)
    return None


def _item_out(item: ml.MediaItem) -> MediaItemOut:
    return MediaItemOut.model_validate(item.to_dict())


def _raise_for_library_error(exc: ml.MediaLibraryError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _parse_tags(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def _resolve_attested_by(request: Request, tenant_id: uuid.UUID, raw: str | None) -> str:
    if raw is not None:
        return raw
    api_key_id = getattr(getattr(request, "state", None), "api_key_id", None)
    if api_key_id is not None:
        return f"api-key:{api_key_id}"
    user_id = getattr(getattr(request, "state", None), "user_id", None)
    if user_id is not None:
        return f"user:{user_id}"
    return f"tenant:{tenant_id}"


def _parse_attested_at(raw: str | None) -> datetime:
    if raw is None or not raw.strip():
        return datetime.now(UTC)
    text = raw.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "attested_at must be a valid ISO-8601 timezone-aware datetime",
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "attested_at must be a timezone-aware datetime",
        )
    return dt


def _tenant_plan_name(db: DbSession, tenant_id: uuid.UUID) -> str:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None or not getattr(tenant, "plan", None):
        return "free"
    plan = str(tenant.plan).lower()
    return plan if plan in ml.MEDIA_PLAN_LIMITS else "free"


def validate_job_library_media(
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    scene_media_ids: list[uuid.UUID] | None = None,
    music_media_id: uuid.UUID | None = None,
    logo_media_id: uuid.UUID | None = None,
) -> None:
    """Validate that every media library reference belongs to `tenant_id` (404) and matches its role (422)."""
    if scene_media_ids:
        for mid in scene_media_ids:
            try:
                item = ml.get_media_item(settings.data_dir, tenant_id, mid)
            except ml.MediaLibraryError as exc:
                _raise_for_library_error(exc)
            if item.category not in ("image", "clip", "logo"):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"media item {mid} has category '{item.category}'; scene media must be image, clip, or logo",
                )
    if music_media_id is not None:
        try:
            item = ml.get_media_item(settings.data_dir, tenant_id, music_media_id)
        except ml.MediaLibraryError as exc:
            _raise_for_library_error(exc)
        if item.category != "music":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"media item {music_media_id} has category '{item.category}'; music_media_id must be category 'music'",
            )
    if logo_media_id is not None:
        try:
            item = ml.get_media_item(settings.data_dir, tenant_id, logo_media_id)
        except ml.MediaLibraryError as exc:
            _raise_for_library_error(exc)
        if item.category not in ("logo", "image"):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"media item {logo_media_id} has category '{item.category}'; logo_media_id must be logo or image",
            )


@router.post("/v1/media", status_code=status.HTTP_201_CREATED, response_model=MediaItemOut)
async def upload_media(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    file: Annotated[UploadFile, File(description="Image, video clip, RGBA logo, or music audio file")],
    category: Annotated[
        str,
        Form(
            description=("One of: image, clip, logo, music, transition, overlay, sound_effect, intro, outro, watermark")
        ),
    ],
    rights_attested: Annotated[
        bool,
        Form(description="Must be true: caller attests rights to upload and reuse this media"),
    ] = False,
    license_basis: Annotated[
        str,
        Form(description="One of: customer-owned, cleared-commercial-license, public-domain"),
    ] = "customer-owned",
    attested_by: Annotated[
        str | None,
        Form(description="Human or principal attesting rights (defaults to authenticated key/user)"),
    ] = None,
    attested_at: Annotated[
        str | None,
        Form(description="Optional ISO-8601 timezone-aware attestation timestamp (defaults to UTC now)"),
    ] = None,
    attribution: Annotated[str | None, Form(description="Optional credit/author attribution")] = None,
    tags: Annotated[str | None, Form(description="Optional comma-separated tags for reuse lookup")] = None,
    filename: Annotated[str | None, Form(description="Optional display filename override")] = None,
) -> MediaItemOut:
    """Upload a reusable image, clip, RGBA logo, or music asset to the tenant's media library."""
    if category not in ml.MEDIA_CATEGORIES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"unsupported media category; choose one of {', '.join(ml.MEDIA_CATEGORIES)}",
        )
    attestation = ml.RightsAttestation(
        rights_attested=rights_attested,
        attested_by=_resolve_attested_by(request, tenant_id, attested_by),
        attested_at=_parse_attested_at(attested_at),
        license_basis=license_basis,  # type: ignore[arg-type]
        attribution=attribution,
    )
    try:
        attestation = ml.validate_rights_attestation(attestation)
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)

    settings = get_settings()
    plan_name = _tenant_plan_name(db, tenant_id)
    plan_limit = ml.MEDIA_PLAN_LIMITS[plan_name]
    max_file_bytes = plan_limit.max_bytes_for(category)  # type: ignore[arg-type]
    display_name = filename or file.filename or f"{category}.bin"

    tmp_dir = Path(settings.data_dir) / "_tmp_media_uploads"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".media-upload-", suffix=".part", dir=tmp_dir)
    tmp_path = Path(tmp_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_file_bytes:
                    raise HTTPException(
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        f"file exceeds plan limit of {max_file_bytes} bytes for category '{category}'",
                    )
                out.write(chunk)
        if total == 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "media upload is empty")

        store = _object_store(settings)
        try:
            item = await run_in_threadpool(
                ml.upload_library_media,
                settings.data_dir,
                tenant_id=tenant_id,
                category=category,  # type: ignore[arg-type]
                filename=display_name,
                data=tmp_path,
                attestation=attestation,
                plan_name=plan_name,
                tags=_parse_tags(tags),
                object_store=store,
            )
        except ml.MediaLibraryError as exc:
            _raise_for_library_error(exc)
    finally:
        await file.close()
        tmp_path.unlink(missing_ok=True)

    audit(
        "media_library.uploaded",
        media_id=str(item.media_id),
        category=item.category,
        size_bytes=item.size_bytes,
        license_basis=item.attestation.license_basis,
    )
    return _item_out(item)


@router.get("/v1/media", response_model=list[MediaItemOut])
def list_media(
    tenant_id: TenantId,
    category: Annotated[ml.MediaCategory | None, Query(description="Filter by category")] = None,
    tag: Annotated[str | None, Query(max_length=64, description="Filter by tag")] = None,
    q: Annotated[str | None, Query(max_length=200, description="Filter by filename substring")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[MediaItemOut]:
    """List ready assets in the authenticated tenant's media library, newest first."""
    settings = get_settings()
    try:
        items = ml.list_media_items(
            settings.data_dir,
            tenant_id,
            category=category,
            tag=tag,
            filename_contains=q,
        )
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)
    return [_item_out(item) for item in items[offset : offset + limit]]


@router.get("/v1/media/resolve", response_model=MediaItemOut)
def resolve_media(
    tenant_id: TenantId,
    category: Annotated[ml.MediaCategory, Query(description="Asset category to resolve")],
    name: Annotated[str | None, Query(max_length=200, description="Exact or partial asset name/stem")] = None,
    tag: Annotated[str | None, Query(max_length=64, description="Optional tag filter")] = None,
) -> MediaItemOut:
    """Resolve a single tenant-owned typed asset (transition, overlay, sound_effect, intro, outro, watermark, etc.)."""
    settings = get_settings()
    store = _object_store(settings)
    try:
        found = ml.find_media_by_name(
            settings.data_dir,
            tenant_id,
            category=category,
            name=name,
            tag=tag,
            object_store=store,
        )
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "media item not found")
    return _item_out(found[0])


@router.get("/v1/media/items/{media_id}", response_model=MediaItemOut)
def get_media(media_id: uuid.UUID, tenant_id: TenantId) -> MediaItemOut:
    """Inspect one owned tenant media library asset; cross-tenant or missing IDs return 404."""
    settings = get_settings()
    try:
        item = ml.get_media_item(settings.data_dir, tenant_id, media_id)
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)
    return _item_out(item)


@router.get("/v1/media/items/{media_id}/content")
def download_media_content(media_id: uuid.UUID, tenant_id: TenantId) -> FileResponse:
    """Download the verified original bytes of one owned media library asset."""
    settings = get_settings()
    store = _object_store(settings)
    try:
        item = ml.get_media_item(settings.data_dir, tenant_id, media_id)
        path = ml._ensure_verified_local_source(settings.data_dir, item, object_store=store)
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)
    return FileResponse(path, media_type=item.content_type, filename=item.filename)


@router.delete("/v1/media/items/{media_id}", response_model=MediaDeleteOut)
def delete_media(media_id: uuid.UUID, tenant_id: TenantId) -> MediaDeleteOut:
    """Soft-delete an owned media library asset and remove its local cache and ObjectStore objects."""
    settings = get_settings()
    store = _object_store(settings)
    try:
        ml.delete_media_item(settings.data_dir, tenant_id, media_id, object_store=store)
    except ml.MediaLibraryError as exc:
        _raise_for_library_error(exc)
    audit("media_library.deleted", media_id=str(media_id))
    return MediaDeleteOut(deleted=True, media_id=str(media_id))
