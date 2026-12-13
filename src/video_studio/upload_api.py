"""Upload endpoints for resumable source video, voiceover and still image uploads.

Protocol (similar to tus, without its headers):
  POST   /v1/uploads                  {filename, size_bytes}  -> upload id + chunk_size
  PATCH  /v1/uploads/{id}             raw bytes, header Upload-Offset: <bytes already received>
  GET    /v1/uploads/{id}             received_bytes tells a client where to resume after a dropped connection
  POST   /v1/uploads/{id}/complete    sniff + sandboxed ffprobe + plan caps; status becomes ready or rejected
  DELETE /v1/uploads/{id}             delete the file (refused while a job is using it)
Then POST /v1/jobs {"source_upload_id": id} makes a captioning job. An audio upload (.wav/.mp3/.m4a/.flac) is a
voiceover instead: POST /v1/jobs {"topic": ..., "voiceover_upload_id": id} narrates a video with it.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, Tenant, Upload, UploadStatus, session_scope, utcnow
from video_studio.ingest import (
    CHUNK_SIZE,
    MAX_AUDIO_BYTES,
    MAX_PDF_BYTES,
    UploadRejected,
    append_chunk,
    check_extension,
    clean_filename,
    delete_upload_files,
    expire_uploads,
    finalize,
    is_audio,
    is_pdf,
    part_path,
    restore_part,
    source_path,
    upload_kind,
    uses_upload,
)
from video_studio.observability import audit
from video_studio.raster_asset import MAX_IMAGE_SOURCE_BYTES

router = APIRouter()
# Statuses whose files count toward the plan's upload storage cap.
HOLDING = (UploadStatus.PENDING, UploadStatus.COMPLETING, UploadStatus.READY)
MAX_PENDING = 5  # unfinished uploads per tenant; each one may hold disk until finished or deleted


class UploadCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0, description="exact size of the whole file in bytes")
    content_type: str | None = Field(default=None, max_length=100)


class UploadOut(BaseModel):
    id: uuid.UUID
    kind: Literal["video", "audio", "image", "pdf"]
    sha256: str | None = None
    filename: str
    content_type: str | None
    size_bytes: int
    received_bytes: int
    status: UploadStatus
    error: str | None
    duration_ms: int | None
    width: int | None
    height: int | None
    created_at: datetime
    completed_at: datetime | None
    chunk_size: int
    max_bytes: int
    max_duration_s: int


def _plan(db: Session, tenant_id: uuid.UUID):
    from video_studio.usage import plan_for

    return plan_for(db.get(Tenant, tenant_id))


def max_bytes(plan, filename: str) -> int:
    kind = upload_kind(filename)
    if kind == "pdf":
        return min(plan.max_upload_bytes, MAX_PDF_BYTES)
    if kind == "image":
        return min(plan.max_upload_bytes, MAX_IMAGE_SOURCE_BYTES)
    return min(plan.max_upload_bytes, MAX_AUDIO_BYTES) if is_audio(filename) else plan.max_upload_bytes


def max_seconds(plan, filename: str) -> int:
    """A voiceover sets the video's length, so it is capped by the plan's video length as well as its upload cap."""
    if upload_kind(filename) in ("image", "pdf"):
        return 0
    if is_audio(filename):
        return min(plan.max_upload_seconds, plan.max_video_seconds)
    return plan.max_upload_seconds


def _out(upload: Upload, plan) -> UploadOut:
    return UploadOut(
        id=upload.id,
        kind=upload_kind(upload.filename),
        sha256=upload.sha256,
        filename=upload.filename,
        content_type=upload.content_type,
        size_bytes=upload.size_bytes,
        received_bytes=upload.received_bytes,
        status=upload.status,
        error=upload.error,
        duration_ms=upload.duration_ms,
        width=upload.width,
        height=upload.height,
        created_at=upload.created_at,
        completed_at=upload.completed_at,
        chunk_size=CHUNK_SIZE,
        max_bytes=max_bytes(plan, upload.filename),
        max_duration_s=max_seconds(plan, upload.filename),
    )


def _owned(db: Session, tenant_id: uuid.UUID, upload_id: uuid.UUID, lock: bool = False) -> Upload:
    q = select(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id)
    upload = db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
    if upload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    return upload


@router.post("/v1/uploads", status_code=status.HTTP_201_CREATED, response_model=UploadOut)
def create_upload(body: UploadCreate, tenant_id: TenantId, db: DbSession) -> UploadOut:
    """Start an upload. The size is checked against the plan before a single byte is accepted."""
    upload = reserve_upload(body, tenant_id, db)
    db.commit()
    audit("upload.created", upload_id=str(upload.id), size_bytes=body.size_bytes)
    return _out(upload, _plan(db, tenant_id))


def reserve_upload(body: UploadCreate, tenant_id: uuid.UUID, db: Session) -> Upload:
    """Reserve plan storage and one pending-upload slot in the caller's transaction."""
    from video_studio.quotas import check_upload, check_upload_storage

    tenant = db.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    plan = _plan(db, tenant.id)
    try:
        check_extension(body.filename, allow_images=True, allow_pdfs=True)
    except UploadRejected as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
    decision = check_upload(plan, body.size_bytes)
    if not decision.allowed:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, decision.reason)
    if is_pdf(body.filename) and body.size_bytes > MAX_PDF_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"PDF files are at most {MAX_PDF_BYTES // (1024 * 1024)} MB"
        )
    if upload_kind(body.filename) == "image" and body.size_bytes > MAX_IMAGE_SOURCE_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"images are at most {MAX_IMAGE_SOURCE_BYTES} bytes")
    if is_audio(body.filename) and body.size_bytes > MAX_AUDIO_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"voiceover files are at most {MAX_AUDIO_BYTES // (1024 * 1024)} MB"
        )
    expire_uploads(db, get_settings(), tenant_id)
    held = db.execute(
        select(func.count(), func.coalesce(func.sum(Upload.size_bytes), 0)).where(
            Upload.tenant_id == tenant_id, Upload.status.in_(HOLDING)
        )
    ).one()
    pending = db.scalar(
        select(func.count())
        .select_from(Upload)
        .where(Upload.tenant_id == tenant_id, Upload.status == UploadStatus.PENDING)
    )
    if (pending or 0) >= MAX_PENDING:
        db.commit()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, f"{MAX_PENDING} uploads are already in progress; finish or delete one"
        )
    storage = check_upload_storage(plan, int(held[1]), body.size_bytes)
    if not storage.allowed:
        db.commit()
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, storage.reason)
    upload = Upload(
        tenant_id=tenant_id,
        filename=clean_filename(body.filename),
        content_type=body.content_type,
        size_bytes=body.size_bytes,
    )
    db.add(upload)
    db.flush()
    return upload


@router.get("/v1/uploads", response_model=list[UploadOut])
def list_uploads(
    tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[UploadOut]:
    """This tenant's uploads, newest first, without the deleted ones."""
    plan = _plan(db, tenant_id)
    rows = db.execute(
        select(Upload)
        .where(Upload.tenant_id == tenant_id, Upload.status != UploadStatus.DELETED)
        .order_by(Upload.created_at.desc())
        .limit(limit)
    ).scalars()
    return [_out(u, plan) for u in rows]


@router.get("/v1/uploads/{upload_id}", response_model=UploadOut)
def get_upload(upload_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> UploadOut:
    return _out(_owned(db, tenant_id, upload_id), _plan(db, tenant_id))


def _apply_chunk(tenant_id: uuid.UUID, upload_id: uuid.UUID, offset: int, data: bytes) -> UploadOut:
    s = get_settings()
    with session_scope() as db:
        upload = _owned(db, tenant_id, upload_id, lock=True)
        if upload.status == UploadStatus.PENDING:
            from video_studio.direct_upload import require_native_upload

            require_native_upload(db, upload)
        if upload.status != UploadStatus.PENDING:
            raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status.value}")
        if offset != upload.received_bytes:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Upload-Offset must be {upload.received_bytes}",
                headers={"Upload-Offset": str(upload.received_bytes)},
            )
        if offset + len(data) > upload.size_bytes:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "chunk goes past the declared file size")
        upload.received_bytes = append_chunk(part_path(s.data_dir, tenant_id, upload_id), offset, data)
        db.flush()
        return _out(upload, _plan(db, tenant_id))


@router.patch("/v1/uploads/{upload_id}", response_model=UploadOut)
async def upload_chunk(
    upload_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    upload_offset: Annotated[int, Header(ge=0)],
) -> UploadOut:
    """Append one chunk (raw bytes, at most `chunk_size`) at `Upload-Offset`. A wrong offset answers 409 with the
    offset the server expects, so a client can resume after a dropped connection."""
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > CHUNK_SIZE:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"chunks are at most {CHUNK_SIZE} bytes")
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty chunk")
    return await run_in_threadpool(_apply_chunk, tenant_id, upload_id, upload_offset, bytes(data))


@router.post("/v1/uploads/{upload_id}/complete", response_model=UploadOut)
def complete_upload(upload_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> UploadOut:
    """Check the received file (magic bytes, sandboxed ffprobe, codecs, audio track, plan length cap).

    Three steps so no row lock or transaction is held while ffprobe, hashing (up to 3 GB) and the S3 copy run:
    claim (pending -> completing, committed), check, then finalize under a fresh lock. A second complete while
    the first is checking answers 409; one after it finished returns the ready upload."""
    s = get_settings()
    upload = _owned(db, tenant_id, upload_id, lock=True)
    plan = _plan(db, tenant_id)
    if upload.status == UploadStatus.PENDING:
        from video_studio.direct_upload import require_native_upload

        require_native_upload(db, upload)
    if upload.status == UploadStatus.READY:
        return _out(upload, plan)
    if upload.status == UploadStatus.COMPLETING:
        raise HTTPException(status.HTTP_409_CONFLICT, "the upload is being checked; fetch it again in a few seconds")
    if upload.status != UploadStatus.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status.value}")
    if upload.received_bytes != upload.size_bytes:
        raise HTTPException(status.HTTP_409_CONFLICT, f"received {upload.received_bytes} of {upload.size_bytes} bytes")
    upload.status, upload.check_started_at = UploadStatus.COMPLETING, utcnow()
    db.commit()

    dest = source_path(s.data_dir, tenant_id, upload_id)
    try:
        kind = upload_kind(upload.filename)
        options: dict[str, object] = {"audio": True, "audio_filename": upload.filename} if kind == "audio" else {}
        if kind == "image":
            options = {"image_filename": upload.filename}
        elif kind == "pdf":
            options = {"pdf": True}
        media, sha = finalize(
            part_path(s.data_dir, tenant_id, upload_id), dest, max_seconds(plan, upload.filename), **options
        )
        if s.storage_backend == "s3":
            from video_studio.objectstore import from_settings, upload_key

            from_settings(s).put_file(upload_key(tenant_id, upload_id), dest, "application/octet-stream")
    except UploadRejected as exc:
        upload = _owned(db, tenant_id, upload_id, lock=True)
        upload.status, upload.error, upload.check_started_at = UploadStatus.REJECTED, str(exc), None
        db.commit()
        audit("upload.rejected", upload_id=str(upload.id), reason=str(exc))
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except BaseException:
        # Not the file's fault (ffprobe missing, object store down): put it back so the client can retry.
        db.rollback()
        restore_part(s.data_dir, tenant_id, upload_id)
        upload = _owned(db, tenant_id, upload_id, lock=True)
        upload.status, upload.check_started_at = UploadStatus.PENDING, None
        db.commit()
        raise

    upload = _owned(db, tenant_id, upload_id, lock=True)
    upload.status, upload.completed_at, upload.sha256 = UploadStatus.READY, utcnow(), sha
    upload.container, upload.duration_ms, upload.has_audio = (
        media.container,
        media.duration_ms,
        kind not in ("image", "pdf"),
    )
    if media.container == "flac":
        upload.content_type = "audio/flac"
    elif media.container == "pdf":
        upload.content_type = "application/pdf"
    upload.width, upload.height = getattr(media, "width", None), getattr(media, "height", None)
    upload.check_started_at = None
    db.commit()
    audit("upload.ready", upload_id=str(upload.id), duration_ms=media.duration_ms)
    return _out(upload, plan)


@router.delete("/v1/uploads/{upload_id}", response_model=UploadOut)
def delete_upload(upload_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> UploadOut:
    """Delete the uploaded file. Refused while a queued or running job still needs it."""
    upload = _owned(db, tenant_id, upload_id, lock=True)
    from video_studio.ingest import mixed_import_holds_upload

    if upload.status == UploadStatus.PENDING and db.scalar(select(mixed_import_holds_upload(tenant_id, upload.id))):
        raise HTTPException(409, "This composition source is reserved by its import.")
    busy = db.scalar(
        select(func.count())
        .select_from(Job)
        .where(uses_upload(upload.id), Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
    )
    if busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "a job is still using this upload; cancel it first")
    if upload.status == UploadStatus.COMPLETING:
        raise HTTPException(status.HTTP_409_CONFLICT, "the upload is being checked; delete it when the check ends")
    if upload.status != UploadStatus.DELETED:
        delete_upload_files(get_settings(), tenant_id, upload.id)
        upload.status, upload.deleted_at = UploadStatus.DELETED, utcnow()
        db.commit()
        audit("upload.deleted", upload_id=str(upload.id))
    return _out(upload, _plan(db, tenant_id))
