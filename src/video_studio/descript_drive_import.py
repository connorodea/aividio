"""Drive media import and retrieval. X-Studio-Media-Rights explicitly attests rights for the whole batch."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select

from video_studio.api import DbSession, TenantId
from video_studio.db import Job, JobStatus, Tenant, utcnow
from video_studio.descript_callbacks import CallbackUrl, attach_callback, check_callback_replay
from video_studio.descript_drive_model import DriveFolder, DriveImportItem
from video_studio.descript_folder_contents import folder_contents
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses
from video_studio.direct_upload import MAX_DIRECT_BYTES
from video_studio.media_library import (
    MEDIA_PLAN_LIMITS,
    MediaLibraryNotFoundError,
    RightsAttestation,
    _ensure_verified_local_source,
)
from video_studio.studio.drive_import import KIND, TYPES, WAIT, library, manifest
from video_studio.studio.drive_put import deliver, expire_waiting, upload_link
from video_studio.studio.import_source import SEALED_SOURCE, sealed_options
from video_studio.studio_api import IdempotencyKey, ImportBody
from video_studio.usage import admit

router = APIRouter(route_class=DescriptRoute)


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def supported(cls, value):
        if isinstance(value, dict) and "language" in value:
            raise HTTPException(400, "Workspace media transcription is unavailable.")
        return value


class URLSource(Source):
    url: str = Field(min_length=12, max_length=2048)


class PutSource(Source):
    file_size: int = Field(strict=True, gt=0, le=MAX_DIRECT_BYTES)
    content_type: str = Field(min_length=1, max_length=100)


class DriveImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: OptionalField[UUID | Literal["root"]] = "root"
    add_media: dict[str, URLSource | PutSource] = Field(min_length=1, max_length=100)

    callback_url: CallbackUrl = Field(default_factory=lambda: None)


class UploadLink(BaseModel):
    upload_url: str
    asset_id: UUID
    artifact_id: UUID


class DriveReceipt(BaseModel):
    job_id: UUID
    drive_id: UUID
    drive_name: str
    folder_id: str
    upload_urls: dict[str, UploadLink] | None = None


def _prepare(body):
    for ref, source in body.add_media.items():
        parts = ref.split("/")
        if (
            len(ref) > 512
            or len(parts) > 32
            or any(
                not part
                or part != part.strip()
                or part in {".", ".."}
                or len(part) > 200
                or not part.isprintable()
                or any(ch in part for ch in "\\?:=&")
                for part in parts
            )
        ):
            raise HTTPException(400, "Invalid workspace media name or folder path.")
        media_type = TYPES.get(Path(ref).suffix.lower())
        if not media_type:
            raise HTTPException(400, "Unsupported workspace media file extension.")
        if isinstance(source, URLSource):
            try:
                ImportBody(url=source.url)
            except ValidationError:
                raise HTTPException(400, "The media source must be a valid HTTPS URL.") from None
        elif source.content_type not in media_type[2]:
            raise HTTPException(400, "The declared content type does not match the media filename.")


def _folder(db, tenant, base, ref):
    current = base
    for name in ref.split("/")[:-1]:
        path = f"{current.path}/{name}" if current else name
        if len(path) > 1024:
            raise HTTPException(400, "The full workspace folder path is too long.")
        parent = current
        current = db.scalar(select(DriveFolder).where(DriveFolder.tenant_id == tenant, DriveFolder.path == path))
        if current is None:
            now = utcnow()
            current = DriveFolder(tenant_id=tenant, path=path, updated_at=now)
            if parent is not None:
                parent.updated_at = max(parent.updated_at, now)
            db.add(current)
            db.flush()
    return current.id if current else None


def _receipt(db, job, name):
    urls = {item.reference: upload_link(job, item) for item in manifest(db, job.id) if item.artifact_id}
    return DriveReceipt(
        job_id=job.id,
        drive_id=job.tenant_id,
        drive_name=name,
        folder_id=job.options["folder_id"],
        upload_urls=urls or None,
    )


def _check_reservations(db, tenant, body):
    direct = [(ref, source) for ref, source in body.add_media.items() if isinstance(source, PutSource)]
    if not direct:
        return False
    lib, limit = library(), MEDIA_PLAN_LIMITS[tenant.plan]
    reserved, count = db.execute(
        select(func.coalesce(func.sum(DriveImportItem.expected_bytes), 0), func.count(DriveImportItem.id))
        .join(Job, Job.id == DriveImportItem.job_id)
        .where(
            Job.tenant_id == tenant.id,
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
            DriveImportItem.state == "pending",
            DriveImportItem.artifact_id.is_not(None),
        )
    ).one()
    if (
        any(source.file_size > limit.max_bytes_for(TYPES[Path(ref).suffix.lower()][0]) for ref, source in direct)
        or lib.held_bytes(tenant.id) + reserved + sum(source.file_size for _, source in direct)
        > limit.max_library_bytes
        or len(lib.list(tenant.id)) + count + len(direct) > limit.max_items
    ):
        raise HTTPException(429, "The requested workspace uploads exceed the plan limit.")
    return True


@router.post(
    "/v1/descript/jobs/import/drive_media",
    status_code=201,
    response_model_exclude_none=True,
    operation_id="importDriveMedia",
    responses=error_responses(400, 403, 404, 409),
)
def import_drive_media(
    body: DriveImport,
    request: Request,
    response: Response,
    tenant_id: TenantId,
    db: DbSession,
    rights: Annotated[
        str | None,
        Header(
            alias="X-Studio-Media-Rights",
            description="Attest batch rights with customer-owned, cleared-commercial-license or public-domain.",
        ),
    ] = None,
    idempotency_key: IdempotencyKey = None,
) -> DriveReceipt:
    if rights not in {"customer-owned", "cleared-commercial-license", "public-domain"}:
        raise HTTPException(403, "Attest rights to every submitted file with X-Studio-Media-Rights.")
    _prepare(body)
    digest = hashlib.sha256(
        json.dumps([rights, body.model_dump(mode="json", exclude={"callback_url"})], sort_keys=True).encode()
    ).hexdigest()
    now = utcnow()
    decision = admit(db, tenant_id, now)
    expire_waiting(db, tenant_id)
    tenant = db.get_one(Tenant, tenant_id)
    response.headers["Cache-Control"] = "private, no-store"
    if idempotency_key:
        prior = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
        if prior:
            if prior.kind != KIND or prior.options["request_digest"] != digest:
                raise HTTPException(409, "Idempotency key reused with a different request.")
            check_callback_replay(db, prior.id, tenant_id, body.callback_url)
            return _receipt(db, prior, tenant.name)
    if not decision.allowed:
        raise HTTPException(429, decision.reason, headers={"Retry-After": str(decision.retry_after_s or 60)})
    base = None
    if body.folder_id != "root":
        base = db.scalar(
            select(DriveFolder).where(DriveFolder.id == body.folder_id, DriveFolder.tenant_id == tenant_id)
        )
        if base is None:
            raise HTTPException(404, "Workspace folder not found.")
    waiting = _check_reservations(db, tenant, body)
    attested = RightsAttestation(True, f"api-key:{request.state.api_key_id}", now, rights).validate()
    job = Job(
        id=uuid4(),
        tenant_id=tenant_id,
        kind=KIND,
        topic="Workspace media import",
        idempotency_key=idempotency_key,
        created_at=now,
        stage=WAIT if waiting else None,
        options={"request_digest": digest, "folder_id": str(body.folder_id), "rights": attested.to_dict()},
    )
    db.add(job)
    db.flush()
    attach_callback(db, job, body.callback_url)
    for ref, source in body.add_media.items():
        item = DriveImportItem(
            job_id=job.id,
            reference=ref,
            category=TYPES[Path(ref).suffix.lower()][0],
            folder_id=_folder(db, tenant_id, base, ref),
        )
        if isinstance(source, URLSource):
            item.sealed_url = sealed_options(tenant_id, {"url": source.url})[SEALED_SOURCE]
        else:
            item.artifact_id, item.expected_bytes = uuid4(), source.file_size
        db.add(item)
    db.flush()
    result = _receipt(db, job, tenant.name)
    db.commit()
    if not waiting:
        deliver(job.id)
    return result


@router.get("/v1/studio/drive-media/folders/{folder_id}")
def drive_folder(folder_id: UUID, tenant_id: TenantId, db: DbSession, response: Response):
    folder = db.scalar(select(DriveFolder).where(DriveFolder.id == folder_id, DriveFolder.tenant_id == tenant_id))
    if folder is None:
        raise HTTPException(404, "Workspace folder not found.")
    response.headers["Cache-Control"] = "private, no-store"
    return folder_contents(db, folder)


@router.get("/v1/studio/drive-media/imports/{job_id}/assets")
def import_assets(job_id: UUID, tenant_id: TenantId, db: DbSession):
    job = db.scalar(select(Job).where(Job.id == job_id, Job.kind == KIND, Job.tenant_id == tenant_id))
    if job is None:
        raise HTTPException(404, "Import not found.")
    return [
        {
            "reference": item.reference,
            "folder_id": str(item.folder_id or "root"),
            "state": item.state,
            **({"asset_id": item.id} if item.state == "success" else {}),
        }
        for item in manifest(db, job.id)
    ]


@router.get("/v1/studio/drive-media/assets/{asset_id}")
def drive_asset(asset_id: UUID, tenant_id: TenantId):
    try:
        asset = library().get(tenant_id, asset_id)
    except MediaLibraryNotFoundError:
        raise HTTPException(404, "Workspace asset not found.") from None
    return {
        "asset_id": asset.media_id,
        "filename": asset.filename,
        "content_type": asset.content_type,
        "size_bytes": asset.size_bytes,
        "duration_ms": asset.duration_ms,
        "sha256": asset.sha256,
    }


@router.get("/v1/studio/drive-media/assets/{asset_id}/content", response_class=FileResponse)
def drive_asset_file(asset_id: UUID, tenant_id: TenantId):
    lib = library()
    try:
        asset = lib.get(tenant_id, asset_id)
        source = _ensure_verified_local_source(lib.storage_root, asset, object_store=lib.object_store)
    except MediaLibraryNotFoundError:
        raise HTTPException(404, "Workspace asset not found.") from None
    return FileResponse(
        source, filename=asset.filename, media_type=asset.content_type, headers={"Cache-Control": "private, no-store"}
    )
