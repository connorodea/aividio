"""The agent video-editing API (docs/AGENT_API.md): projects made of media, transcripts, text-based edits, and the jobs
that render them. Everything is tenant-scoped through the API key, long work is a job (GET /v1/jobs/{id}, with
`wait_s` to hold the request, and POST /v1/jobs/{id}/cancel), and the agent's tools call the functions below.

  media     POST /v1/studio/media (multipart)  POST /v1/studio/media/import (from a URL)   + /v1/uploads (resumable)
  projects  GET/POST /v1/studio/projects  GET/PATCH/DELETE /v1/studio/projects/{id}  GET /v1/studio/folders
  words     POST .../transcribe  GET .../transcript?format=json|txt|srt|vtt&edited=
  edits     POST .../edits  GET .../edits  POST .../edits/undo  POST .../instructions (the agent edits for you)
  output    POST .../render  POST .../clips  POST .../cleanup  POST .../revoice  GET .../timeline?format=otio|fcpxml|edl
  video     POST /v1/studio/animations (a topic made into an animated video)
  account   GET /v1/studio/usage  GET /v1/studio/capabilities
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import String, cast, delete, func, or_, select
from sqlalchemy.orm import Session

from video_studio import edit_ops as eo
from video_studio.align import reference_words
from video_studio.api import DbSession, JobOut, TenantId, _out
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    StudioEdit,
    StudioEditingWorkflow,
    StudioNamedComposition,
    StudioProject,
    Tenant,
    Upload,
    UploadStatus,
    utcnow,
)
from video_studio.ingest import upload_kind
from video_studio.observability import audit
from video_studio.studio import markers, textedit
from video_studio.studio import transcript as tr
from video_studio.studio import usage as meter
from video_studio.studio.jobs import WHISPER_MODELS, project_edl
from video_studio.studio.project_folders import FolderPage, folder_page
from video_studio.studio.project_media import ProjectSourceFile, project_uploads, source_file
from video_studio.studio.soundtrack import Soundtrack
from video_studio.studio.source_composition import CompositionPlan
from video_studio.studio.visuals import BrollPlacement
from video_studio.usage import CREATIVE_RENDER_KIND, RESERVED_RENDER_MS, TIMELINE_RENDER_KIND

router = APIRouter()
FOLDER_RE = re.compile(r"^/([A-Za-z0-9 _.\-]{1,60}(/[A-Za-z0-9 _.\-]{1,60}){0,5})?$")
MULTIPART_MAX_BYTES = 512 * 1024 * 1024
EXPORT_TYPES = {"otio": "application/json", "fcpxml": "application/xml", "edl": "text/plain; charset=utf-8"}


def clean_folder(value: str) -> str:
    folder = "/" + "/".join(p for p in value.strip().split("/") if p)
    if not FOLDER_RE.fullmatch(folder) or ".." in folder.split("/"):
        raise ValueError("a folder looks like /interviews/2026: up to 6 levels of letters, digits, spaces, _ . -")
    return folder


Folder = Annotated[str, Field(max_length=200)]


class ProjectOut(BaseModel):
    id: uuid.UUID
    name: str
    folder: str
    kind: Literal["media", "animated"]
    status: Literal["needs_transcript", "ready"]
    duration_ms: int | None
    edited_duration_ms: int | None
    words: int
    active_edits: int
    upload_id: uuid.UUID | None
    source_job_id: uuid.UUID | None
    tts_voice: str | None
    created_at: datetime
    updated_at: datetime


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    upload_id: uuid.UUID | None = Field(default=None, description="a ready upload (POST /v1/uploads)")
    job_id: uuid.UUID | None = Field(default=None, description="a succeeded video job to edit further")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    folder: Folder = "/"

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        return clean_folder(v)


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    folder: Folder | None = None

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str | None) -> str | None:
        return clean_folder(v) if v is not None else None


def _out_project(db: Session, p: StudioProject) -> ProjectOut:
    words = len((p.transcript or {}).get("words", []))
    active = db.scalar(
        select(func.count())
        .select_from(StudioEdit)
        .where(StudioEdit.project_id == p.id, StudioEdit.undone_at.is_(None))
    )
    return ProjectOut(
        id=p.id,
        name=p.name,
        folder=p.folder,
        kind=p.kind,
        status="ready" if p.transcript else "needs_transcript",
        duration_ms=p.duration_ms,
        edited_duration_ms=(p.edl or {}).get("duration_ms", p.duration_ms),
        words=words,
        active_edits=active or 0,
        upload_id=p.upload_id,
        source_job_id=p.source_job_id,
        tts_voice=p.tts_voice,
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


def owned_project(db: Session, tenant_id: uuid.UUID, project_id: uuid.UUID, lock: bool = False) -> StudioProject:
    q = select(StudioProject).where(
        StudioProject.id == project_id, StudioProject.tenant_id == tenant_id, StudioProject.deleted_at.is_(None)
    )
    project = db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "project not found")
    return project


def _unique_name(db: Session, tenant_id: uuid.UUID, base: str) -> str:
    from video_studio.studio.sources import new_name

    taken = set(
        db.scalars(
            select(StudioProject.name).where(StudioProject.tenant_id == tenant_id, StudioProject.deleted_at.is_(None))
        )
    )
    return new_name(base[:200], taken)


def make_project(db: Session, tenant_id: uuid.UUID, body: ProjectCreate) -> StudioProject:
    if (body.upload_id is None) == (body.job_id is None):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "give an upload_id or a job_id, not both and not neither"
        )
    if body.upload_id is not None:
        upload = db.scalar(
            select(Upload)
            .where(
                Upload.id == body.upload_id,
                Upload.tenant_id == tenant_id,
                Upload.status == UploadStatus.READY,
                Upload.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if upload is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found, or not ready")
        if upload_kind(upload.filename) == "image":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "studio projects require video or audio")
        project = StudioProject(
            tenant_id=tenant_id,
            name=_unique_name(db, tenant_id, body.name or upload.filename.rsplit(".", 1)[0] or "Untitled"),
            folder=body.folder,
            upload_id=upload.id,
            duration_ms=upload.duration_ms,
        )
    else:
        job = db.get(Job, body.job_id)
        if job is None or job.tenant_id != tenant_id or job.status.value != "succeeded" or job.purged_at is not None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found, not finished, or its files were deleted")
        if job.kind not in ("video", "studio_render", "studio_animate", "studio_cleanup", "studio_revoice"):
            raise HTTPException(status.HTTP_409_CONFLICT, "this job did not make a video")
        project = StudioProject(
            tenant_id=tenant_id,
            name=_unique_name(db, tenant_id, body.name or job.topic),
            folder=body.folder,
            kind="media",
            source_job_id=job.id,
            duration_ms=(job.result or {}).get("duration_ms"),
            tts_voice=(job.options or {}).get("voice"),
        )
    db.add(project)
    db.flush()
    return project


# ---------- jobs ----------


def _replay(
    db: Session, tenant_id: uuid.UUID, kind: str, options: dict, key: str | None, callback_url: str | None = None
) -> JobOut | None:
    from video_studio.descript_callbacks import check_callback_replay
    from video_studio.studio.import_reservation import RESERVATION
    from video_studio.studio.import_source import SEALED_SOURCE, source_url
    from video_studio.tenant_secrets import SecretError

    if not key:
        return None
    existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key))
    if existing is None:
        return None
    original = dict(existing.options or {})
    if existing.kind == "studio_render" and "named_composition_id" in original:
        original.pop("_source_pins", None)
        original.pop(RESERVED_RENDER_MS, None)
    if existing.kind in (CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND):
        original.pop(RESERVED_RENDER_MS, None)
    if existing.kind == kind == "studio_import":
        original.pop(RESERVATION, None)
        if SEALED_SOURCE in original:
            try:
                original["url"] = source_url(tenant_id, original)
            except (SecretError, ValueError):
                raise HTTPException(409, "The original import can no longer be replayed.") from None
            original.pop(SEALED_SOURCE)
    if existing.kind != kind or original != options:
        raise HTTPException(409, "idempotency key reused with a different request")
    if callback_url is not None or kind in {"studio_import", "studio_publish"}:
        check_callback_replay(db, existing.id, tenant_id, callback_url)
    return _out(existing)


def queue(
    db: Session,
    tenant_id: uuid.UUID,
    kind: str,
    topic: str,
    options: dict,
    idempotency_key: str | None = None,
    *,
    callback_url: str | None = None,
    reserved_render_ms: int = 0,
    lock_inputs: Callable[[], None] | None = None,
    on_admitted: Callable[[uuid.UUID], None] | None = None,
) -> JobOut:
    """Queue a studio job after the plan's quota says yes. A repeated idempotency key answers with the first job."""
    from video_studio.descript_callbacks import attach_callback
    from video_studio.studio.import_reservation import RESERVATION, reserve
    from video_studio.studio.import_source import sealed_options
    from video_studio.usage import admit, edit_export_limit_ms

    # Admission takes the tenant row lock. Check for an existing request under that same lock.
    now = utcnow()
    if reserved_render_ms:
        decision = admit(db, tenant_id, now, requested_ms=reserved_render_ms)
    else:
        decision = admit(db, tenant_id, now)
    previous = _replay(db, tenant_id, kind, options, idempotency_key, callback_url)
    if previous is not None:
        return previous
    if not decision.allowed:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 60)},
        )
    from video_studio.spend import require_spend_capacity

    require_spend_capacity(db, get_settings(), tenant_id, operation=f"studio.{kind}", now=now, rollback_on_deny=True)
    if kind == "studio_import":
        project = reserve(db, tenant_id, options)
        options = {**sealed_options(tenant_id, options), RESERVATION: str(project.id)}
    if kind in {"studio_render", "studio_publish"}:
        project = owned_project(db, tenant_id, uuid.UUID(options["project_id"]))
        max_ms = edit_export_limit_ms(db.get_one(Tenant, tenant_id), get_settings())
        duration_ms = (
            reserved_render_ms
            if "named_composition_id" in options
            else (project_edl(project, project.duration_ms).duration_ms if project.duration_ms else 0)
        )
        if duration_ms > max_ms:
            raise HTTPException(
                422, f"The complete cut exceeds the workspace edit export limit of {max_ms // 1000} seconds."
            )
    if lock_inputs is not None:
        lock_inputs()
    if kind in (CREATIVE_RENDER_KIND, TIMELINE_RENDER_KIND) or (
        kind == "studio_render" and "named_composition_id" in options
    ):
        options = {**options, RESERVED_RENDER_MS: reserved_render_ms}
    job = Job(
        tenant_id=tenant_id, topic=topic[:500] or kind, kind=kind, options=options, idempotency_key=idempotency_key
    )
    db.add(job)
    attach_callback(db, job, callback_url)
    if on_admitted is not None:
        db.flush()
        on_admitted(job.id)
    db.commit()
    dispatch_job(job)
    db.refresh(job)
    return _out(job)


def dispatch_job(job: Job) -> bool:
    """Dispatch a committed Studio job and keep the queue receipt if delivery is uncertain."""
    from kombu.exceptions import OperationalError as BrokerUnavailable
    from redis.exceptions import RedisError

    from video_studio.worker import enqueue

    kind = job.kind
    audit("studio.job_queued", job_id=str(job.id), kind=kind)
    try:
        enqueue(job.id)
    except (BrokerUnavailable, RedisError, OSError):
        if kind not in {
            "studio_import",
            "studio_publish",
            "owned_composition",
            CREATIVE_RENDER_KIND,
            TIMELINE_RENDER_KIND,
        }:
            raise
        # The queued-job sweep recovers a lost dispatch without making a second job.
        audit(f"{kind.replace('studio_', 'studio.')}_dispatch_uncertain", job_id=str(job.id))
        return False
    return True


IdempotencyKey = Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"\S")]


def _style(value: str | None) -> str | None:
    from video_studio.caption_styles import STYLES, is_known_style

    if value is not None and not is_known_style(value):
        raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
    return value


# ---------- media ----------


@router.post("/v1/studio/media", status_code=status.HTTP_201_CREATED, response_model=ProjectOut)
def upload_media(
    tenant_id: TenantId,
    db: DbSession,
    file: Annotated[UploadFile, File(description="a video (mp4, mov, mkv, webm) or audio (wav, mp3, m4a, flac) file")],
    name: Annotated[str | None, Form(max_length=200)] = None,
    folder: Annotated[str, Form(max_length=200)] = "/",
) -> ProjectOut:
    """Upload a whole file in one request and get its project. Files over 512 MB, or on a bad connection, use the
    resumable POST /v1/uploads protocol, then POST /v1/studio/projects."""
    from video_studio import upload_api

    try:
        folder = clean_folder(folder)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    file.file.seek(0, 2)
    size = file.file.tell()
    file.file.seek(0)
    if size == 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "the file is empty")
    if size > MULTIPART_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, "too big for one request; use POST /v1/uploads in chunks"
        )
    if upload_kind(file.filename or "") == "image":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "studio projects require video or audio")
    created = upload_api.create_upload(
        upload_api.UploadCreate(filename=file.filename or "media", size_bytes=size, content_type=file.content_type),
        tenant_id,
        db,
    )
    offset = 0
    try:
        while chunk := file.file.read(upload_api.CHUNK_SIZE):
            upload_api._apply_chunk(tenant_id, created.id, offset, chunk)
            offset += len(chunk)
        upload_api.complete_upload(created.id, tenant_id, db)
    except HTTPException:
        db.rollback()
        upload_api.delete_upload(created.id, tenant_id, db)
        raise
    project = make_project(db, tenant_id, ProjectCreate(upload_id=created.id, name=name, folder=folder))
    db.commit()
    audit("studio.project_created", project_id=str(project.id), via="multipart")
    return _out_project(db, project)


class ImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=12, max_length=2048, description="an https link to a media file")
    filename: str | None = Field(default=None, max_length=200, description="needed when the link has no file extension")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    folder: Folder = "/"

    @field_validator("url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("only https links can be imported")
        try:
            parts = urlsplit(v)
            parts.port  # noqa: B018  (raises ValueError on a bad port)
        except ValueError as exc:
            raise ValueError("link is not a valid https URL") from exc
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("link is not a valid https URL")
        if parts.username or parts.password:
            raise ValueError("link must not contain a username or password")
        return v

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        return clean_folder(v)


@router.post("/v1/studio/media/import", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def import_media(
    body: ImportBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> JobOut:
    """Fetch a media file from a public https link, check it like an upload, and make its project (the job's result
    has project_id). Links to private networks are refused."""
    return submit_import(body, tenant_id, db, idempotency_key)


def submit_import(
    body: ImportBody,
    tenant_id: uuid.UUID,
    db: Session,
    idempotency_key: str | None,
    *,
    transcribe: bool = False,
    language: str | None = None,
    partner_id: uuid.UUID | None = None,
    callback_url: str | None = None,
) -> JobOut:
    from video_studio.providers import netguard
    from video_studio.providers.base import ProviderError

    options = body.model_dump()
    if partner_id is not None:
        options["_partner_drive"] = str(partner_id)
    if transcribe:
        options.update(_transcribe_import=True, language=language)
    # A retry of an accepted import must still work after its original host becomes unreachable.
    previous = _replay(db, tenant_id, "studio_import", options, idempotency_key, callback_url)
    if previous is not None:
        return previous
    try:
        netguard.require_public_https(body.url)
    except ProviderError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"cannot import that link: {exc}") from exc
    return queue(db, tenant_id, "studio_import", "Media import", options, idempotency_key, callback_url=callback_url)


# ---------- projects ----------


@router.post("/v1/studio/projects", status_code=status.HTTP_201_CREATED, response_model=ProjectOut)
def create_project(body: ProjectCreate, tenant_id: TenantId, db: DbSession) -> ProjectOut:
    project = make_project(db, tenant_id, body)
    db.commit()
    audit("studio.project_created", project_id=str(project.id), via="api")
    return _out_project(db, project)


@router.get("/v1/studio/projects", response_model=list[ProjectOut])
def list_projects(
    tenant_id: TenantId,
    db: DbSession,
    folder: Annotated[str | None, Query(max_length=200)] = None,
    recursive: bool = False,
    q: Annotated[str | None, Query(max_length=200, description="words in the name or the transcript")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: datetime | None = None,
) -> list[ProjectOut]:
    query = select(StudioProject).where(StudioProject.tenant_id == tenant_id, StudioProject.deleted_at.is_(None))
    if folder is not None:
        try:
            folder = clean_folder(folder)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        prefix = folder.rstrip("/") + "/"
        query = query.where(
            or_(StudioProject.folder == folder, StudioProject.folder.startswith(prefix, autoescape=True))
            if recursive
            else StudioProject.folder == folder
        )
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(
            or_(
                StudioProject.name.ilike(like, escape="\\"),
                cast(StudioProject.transcript, String).ilike(like, escape="\\"),
            )
        )
    if before:
        query = query.where(StudioProject.created_at < before)
    rows = db.execute(query.order_by(StudioProject.created_at.desc()).limit(limit)).scalars()
    return [_out_project(db, p) for p in rows]


class FolderOut(BaseModel):
    folder: str
    projects: int


@router.get("/v1/studio/project-folders/{folder_id}", response_model=FolderPage)
def get_project_folder(
    folder_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    response: Response,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> FolderPage:
    response.headers["Cache-Control"] = "private, no-store"
    return folder_page(db, tenant_id, folder_id, cursor, limit)


@router.get("/v1/studio/folders", response_model=list[FolderOut])
def list_folders(tenant_id: TenantId, db: DbSession) -> list[FolderOut]:
    rows = db.execute(
        select(StudioProject.folder, func.count())
        .where(StudioProject.tenant_id == tenant_id, StudioProject.deleted_at.is_(None))
        .group_by(StudioProject.folder)
        .order_by(StudioProject.folder)
    ).all()
    return [FolderOut(folder=f, projects=n) for f, n in rows]


@router.get("/v1/studio/projects/{project_id}", response_model=ProjectOut)
def get_project(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ProjectOut:
    return _out_project(db, owned_project(db, tenant_id, project_id))


class ProjectCompositionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    graph: CompositionPlan


class CompositionReceipt(BaseModel):
    job_id: uuid.UUID
    project_id: uuid.UUID


@router.post("/v1/studio/projects/{project_id}/compositions", status_code=202, response_model=CompositionReceipt)
def compose_project_sources(
    project_id: uuid.UUID,
    body: ProjectCompositionBody,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: IdempotencyKey = None,
) -> CompositionReceipt:
    """Create a separate editable cut from verified source assets belonging to this project."""
    from sqlalchemy.orm import sessionmaker

    from video_studio.studio.owned_composition import (
        CompositionConflict,
        CompositionError,
        CompositionQuota,
        CompositionUnavailable,
        OwnedCompositions,
    )

    settings = get_settings()
    if settings.storage_backend != "local":
        raise HTTPException(400, "Compositions require local media storage.")
    service = OwnedCompositions(sessionmaker(db.get_bind()), settings.data_dir)
    try:
        receipt = service.admit(
            tenant_id, body.name, body.graph, idempotency_key, source_project_id=project_id, session=db
        )
    except CompositionUnavailable as exc:
        raise HTTPException(404, str(exc)) from None
    except CompositionConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except CompositionQuota as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after_s)}) from None
    except CompositionError as exc:
        raise HTTPException(400, str(exc)) from None
    if not receipt.replayed:
        job = db.get_one(Job, receipt.job_id)
        db.commit()
        dispatch_job(job)
    return CompositionReceipt(job_id=receipt.job_id, project_id=receipt.project_id)


@router.get("/v1/studio/projects/{project_id}/markers")
def get_project_markers(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> markers.MarkerSet:
    return markers.read(db, owned_project(db, tenant_id, project_id))


@router.put("/v1/studio/projects/{project_id}/markers")
def put_project_markers(
    project_id: uuid.UUID, body: markers.ReplaceMarkers, tenant_id: TenantId, db: DbSession
) -> markers.MarkerSet:
    result = markers.replace(db, owned_project(db, tenant_id, project_id, lock=True), body)
    db.commit()
    return result


@router.get("/v1/studio/projects/{project_id}/sources/{asset_id}", response_model=ProjectSourceFile)
def get_project_source(
    project_id: uuid.UUID, asset_id: uuid.UUID, tenant_id: TenantId, db: DbSession
) -> ProjectSourceFile:
    stmt = project_uploads(tenant_id).where(StudioProject.id == project_id, Upload.id == asset_id)
    row = db.execute(stmt).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    return source_file(row)


@router.patch("/v1/studio/projects/{project_id}", response_model=ProjectOut)
def update_project(project_id: uuid.UUID, body: ProjectUpdate, tenant_id: TenantId, db: DbSession) -> ProjectOut:
    project = owned_project(db, tenant_id, project_id, lock=True)
    if body.name is not None and body.name != project.name:
        project.name = _unique_name(db, tenant_id, body.name)
    if body.folder is not None:
        project.folder = body.folder
    db.commit()
    return _out_project(db, project)


@router.delete("/v1/studio/projects/{project_id}", response_model=ProjectOut)
def delete_project(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ProjectOut:
    """Remove the project, its transcript and its edit history. The media (an upload or a job's video) stays."""
    project = owned_project(db, tenant_id, project_id, lock=True)
    out = _out_project(db, project)
    project.deleted_at = utcnow()
    project.transcript = project.edl = project.editorial_markers = None
    db.execute(delete(StudioNamedComposition).where(StudioNamedComposition.project_id == project.id))
    workflow = db.scalar(select(StudioEditingWorkflow).where(StudioEditingWorkflow.project_id == project_id))
    if workflow is not None:
        db.delete(workflow)
    db.commit()
    audit("studio.project_deleted", project_id=str(project_id))
    return out


# ---------- words ----------


class TranscribeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal[*WHISPER_MODELS] | None = Field(
        default=None, description="speech model size; the server default if left out"
    )
    language: str | None = Field(
        default=None, pattern=r"^[a-z]{2,3}$", description="ISO 639-1 code; detected if left out"
    )

    reference_text: str | None = Field(
        default=None,
        max_length=50_000,
        description="Optional script. Matching words use its spelling and keep their measured speech timestamps.",
    )

    @field_validator("reference_text")
    @classmethod
    def validate_reference_text(cls, value: str | None) -> str | None:
        if value is not None and not 0 < len(reference_words(value)) <= 6_000:
            raise ValueError("reference_text must contain 1 to 6000 words")
        return value


@router.post("/v1/studio/projects/{project_id}/transcribe", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def transcribe(
    project_id: uuid.UUID,
    body: TranscribeBody,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: IdempotencyKey = None,
) -> JobOut:
    """Transcribe with word timings. Run again to redo it (the cut is cleared, as word numbers change)."""
    project = owned_project(db, tenant_id, project_id)
    opts = {"project_id": str(project.id), **body.model_dump(exclude_none=True)}
    return queue(db, tenant_id, "studio_transcribe", project.name, opts, idempotency_key)


@router.get("/v1/studio/projects/{project_id}/transcript")
def get_transcript(
    project_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    format: Annotated[Literal["json", "txt", "srt", "vtt"], Query()] = "json",
    edited: Annotated[bool, Query(description="the transcript of the current cut, retimed")] = False,
) -> Response:
    project = owned_project(db, tenant_id, project_id)
    if not project.transcript:
        raise HTTPException(status.HTTP_409_CONFLICT, "the project has no transcript yet; POST .../transcribe")
    transcript = tr.Transcript.from_json(project.transcript)
    edl = eo.Edl.from_json(project.edl) if (edited and project.edl) else None
    body, content_type = tr.render(transcript, format, edl)
    return Response(body, media_type=content_type)


# ---------- edits ----------


class EditOut(BaseModel):
    id: uuid.UUID
    seq: int
    label: str
    actor: str
    ops: list[dict]
    diff: dict
    undone: bool
    created_at: datetime


class EditApplied(BaseModel):
    edit: EditOut
    project: ProjectOut


def _edit_out(e: StudioEdit) -> EditOut:
    return EditOut(
        id=e.id,
        seq=e.seq,
        label=e.label,
        actor=e.actor,
        ops=e.ops,
        diff=e.diff,
        undone=e.undone_at is not None,
        created_at=e.created_at,
    )


def apply_edit(
    db: Session,
    tenant_id: uuid.UUID,
    project_id: uuid.UUID,
    body: textedit.TextEditRequest,
    actor: str,
    *,
    agent_run_id: uuid.UUID | None = None,
) -> EditApplied:
    from video_studio.studio.jobs import record_edit

    project = owned_project(db, tenant_id, project_id, lock=True)
    if not project.transcript or not project.duration_ms:
        raise HTTPException(status.HTTP_409_CONFLICT, "the project has no transcript yet; POST .../transcribe")
    words = tr.Transcript.from_json(project.transcript).words
    before = eo.Edl.from_json(project.edl) if project.edl else textedit.whole(project.duration_ms)
    try:
        after = textedit.apply_ops(body.ops, words, before, project.duration_ms)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    diff = textedit.describe(words, before, after)
    label = body.label or ", ".join(op.op for op in body.ops)[:200]
    row = record_edit(
        db,
        project,
        label,
        actor,
        [op.model_dump(mode="json") for op in body.ops],
        before if project.edl else None,
        after,
        diff,
    )
    row.agent_run_id = agent_run_id
    db.commit()
    audit("studio.edit", project_id=str(project_id), actor=actor, ops=len(body.ops))
    return EditApplied(edit=_edit_out(row), project=_out_project(db, project))


@router.post("/v1/studio/projects/{project_id}/edits", response_model=EditApplied)
def post_edit(project_id: uuid.UUID, body: textedit.TextEditRequest, tenant_id: TenantId, db: DbSession) -> EditApplied:
    """Edit the media by editing its words. Operations name words by their number in the source transcript, so
    several can be sent together and none shifts another. Returns what changed. Nothing is rendered: POST .../render."""
    return apply_edit(db, tenant_id, project_id, body, "api")


@router.get("/v1/studio/projects/{project_id}/edits", response_model=list[EditOut])
def list_edits(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> list[EditOut]:
    owned_project(db, tenant_id, project_id)
    rows = db.execute(select(StudioEdit).where(StudioEdit.project_id == project_id).order_by(StudioEdit.seq)).scalars()
    return [_edit_out(e) for e in rows]


@router.post("/v1/studio/projects/{project_id}/edits/undo", response_model=EditApplied)
def undo_edit(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> EditApplied:
    """Take back the latest active edit and restore the previous cut."""
    return undo_project_edit(db, tenant_id, project_id)


def undo_project_edit(
    db: Session, tenant_id: uuid.UUID, project_id: uuid.UUID, *, agent_run_id: uuid.UUID | None = None
) -> EditApplied:
    """Take back the latest edit that is still in force, and put the cut it replaced back."""
    project = owned_project(db, tenant_id, project_id, lock=True)
    row = db.execute(
        select(StudioEdit)
        .where(StudioEdit.project_id == project_id, StudioEdit.undone_at.is_(None))
        .order_by(StudioEdit.seq.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "there is no edit to undo")
    row.undone_at = utcnow()
    if agent_run_id is not None:
        row.undone_by_agent_run_id = agent_run_id
        row.agent_undo_before = project.edl
    project.edl = row.edl_before
    db.commit()
    audit("studio.edit_undone", project_id=str(project_id), seq=row.seq)
    return EditApplied(edit=_edit_out(row), project=_out_project(db, project))


# ---------- output ----------


class RenderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    aspect: Literal["source", "9:16"] = "source"
    caption_style: str | None = Field(
        default=None, description="burn captions from the edited words (GET /v1/caption-styles)"
    )
    normalize: bool = True
    soundtrack: Soundtrack | None = None
    broll: list[BrollPlacement] = Field(default_factory=list, max_length=8)
    editing_look_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    editing_workflow_project_id: uuid.UUID | None = None

    @field_validator("caption_style")
    @classmethod
    def _known_style(cls, v: str | None) -> str | None:
        return _style(v)

    @model_validator(mode="after")
    def _workflow_look(self):
        if self.editing_workflow_project_id is not None and self.editing_look_sha256 is None:
            raise ValueError("editing_workflow_project_id requires editing_look_sha256")
        return self


@router.post("/v1/studio/projects/{project_id}/render", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def render(
    project_id: uuid.UUID, body: RenderBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> JobOut:
    """Render the current cut. The finished job's files (GET /v1/jobs/{id}/files, signed links) are the video, the
    edited transcript and captions, and the cut as edit.otio, edit.fcpxml and edit.edl for a desktop editor."""
    from video_studio.usage import lock_tenant

    lock_tenant(db, tenant_id)
    workflow_project_id = body.editing_workflow_project_id or project_id
    if body.editing_look_sha256:
        parent = owned_project(db, tenant_id, workflow_project_id, lock=True)
        project = parent if workflow_project_id == project_id else owned_project(db, tenant_id, project_id)
    else:
        project = owned_project(db, tenant_id, project_id)
    options = {
        "project_id": str(project.id),
        **body.model_dump(exclude={"editing_look_sha256", "editing_workflow_project_id", "soundtrack", "broll"}),
    }
    if body.soundtrack:
        options["soundtrack"] = body.soundtrack.model_dump(mode="json")
    if body.broll:
        options["broll"] = [item.model_dump(mode="json") for item in body.broll]
    if body.editing_look_sha256:
        from video_studio import studio_workflow_api

        # Serialize retries with look changes before deciding whether to enqueue a new render.
        public_request = {"project_id": str(project.id), **body.model_dump(mode="json", exclude={"broll"})}
        if body.broll:
            public_request["broll"] = [item.model_dump(mode="json") for item in body.broll]
        if idempotency_key:
            existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
            if existing is not None:
                if (
                    existing.kind != "studio_render"
                    or (existing.options or {}).get("editing_render_request") != public_request
                ):
                    raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different request")
                return _out(existing)
        approved = studio_workflow_api.approved_caption_spec(
            db, tenant_id, project, workflow_project_id, body.editing_look_sha256
        )
        studio_workflow_api.validate_broll_plan(
            [item.model_dump(mode="json") for item in body.broll], approved["beats"]
        )
        spec = approved["spec"]
        if body.caption_style and body.caption_style != spec["id"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "caption style does not match the approved look")
        options["caption_style"] = spec["id"]
        options["editing_look_sha256"] = body.editing_look_sha256
        options["editing_workflow_project_id"] = str(workflow_project_id)
        options["editing_render_request"] = public_request
        options["caption_style_spec"] = spec
    return queue(
        db,
        tenant_id,
        "studio_render",
        project.name,
        options,
        idempotency_key,
    )


@router.post(
    "/v1/studio/projects/{project_id}/compositions/{composition_id}/render", status_code=202, response_model=JobOut
)
def render_named_composition(
    project_id: uuid.UUID,
    composition_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: IdempotencyKey = None,
) -> JobOut:
    """Render the saved named cut as a private output.mp4 using its original canvas and scene order."""
    from video_studio.studio.named_render import retained_pins
    from video_studio.studio.owned_composition import CompositionError
    from video_studio.usage import lock_tenant

    lock_tenant(db, tenant_id)
    owned_project(db, tenant_id, project_id, lock=True)
    cut = db.scalar(
        select(StudioNamedComposition).where(
            StudioNamedComposition.id == composition_id, StudioNamedComposition.project_id == project_id
        )
    )
    if cut is None:
        raise HTTPException(404, "Named composition not found.")
    if get_settings().storage_backend != "local":
        raise HTTPException(400, "Named composition renders require local media storage.")
    options = {"project_id": str(project_id), "named_composition_id": str(composition_id), "_graph": cut.graph}

    def pin_inputs():
        try:
            options["_source_pins"] = retained_pins(
                db, tenant_id, project_id, CompositionPlan.model_validate(cut.graph)
            )
        except CompositionError as exc:
            raise HTTPException(409, str(exc)) from None

    return queue(
        db,
        tenant_id,
        "studio_render",
        cut.name,
        options,
        idempotency_key,
        reserved_render_ms=cut.duration_ms,
        lock_inputs=pin_inputs,
    )


@router.get("/v1/studio/audio-effects")
def audio_effects(
    _tenant_id: TenantId,
    kind: Literal["music", "sfx"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> list[dict]:
    """List configured music and sound-effect IDs without exposing local file paths."""
    from video_studio.studio.soundtrack import catalog

    return catalog(get_settings(), kind, limit)


class ClipsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(default=3, ge=1, le=10)
    min_seconds: int = Field(default=20, ge=5, le=120)
    max_seconds: int = Field(default=60, ge=10, le=180)
    caption_style: str | None = "pop"

    @field_validator("caption_style")
    @classmethod
    def _known_style(cls, v: str | None) -> str | None:
        return _style(v)


@router.post("/v1/studio/projects/{project_id}/clips", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def make_clips(
    project_id: uuid.UUID, body: ClipsBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> JobOut:
    """Pick the strongest 9:16 highlights of a video's current cut and render each with captions (clip-1.mp4 ...)."""
    if body.max_seconds <= body.min_seconds:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "max_seconds must be more than min_seconds")
    project = owned_project(db, tenant_id, project_id)
    return queue(
        db,
        tenant_id,
        "studio_clips",
        project.name,
        {"project_id": str(project.id), **body.model_dump()},
        idempotency_key,
    )


class CleanupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    denoise: bool = True
    eq: bool = True
    target_lufs: float = Field(default=-16.0, ge=-30, le=-10, allow_inf_nan=False)


@router.post("/v1/studio/projects/{project_id}/cleanup", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def cleanup(
    project_id: uuid.UUID, body: CleanupBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> JobOut:
    """Denoise, equalise and level the sound. Makes a new project with the same words and cut; the original stays."""
    project = owned_project(db, tenant_id, project_id)
    return queue(
        db,
        tenant_id,
        "studio_cleanup",
        project.name,
        {"project_id": str(project.id), **body.model_dump()},
        idempotency_key,
    )


class RevoiceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_word: int = Field(ge=0)
    to_word: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=500, description="what to say instead")
    voice: str | None = Field(
        default=None,
        min_length=4,
        max_length=80,
        pattern=r"^([a-z][fm]_[a-z0-9]+|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63})$",
    )
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)

    @field_validator("text")
    @classmethod
    def _tidy(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("text is empty")
        return v


@router.post("/v1/studio/projects/{project_id}/revoice", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def revoice(
    project_id: uuid.UUID, body: RevoiceBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None
) -> JobOut:
    """Say a phrase again: words from_word to to_word are replaced by `text`, spoken in a text-to-speech voice and
    spliced in. Needs a voice: the project's own when it was made from a generated video, else `voice`. Makes a new
    project; the original stays."""
    if body.to_word < body.from_word:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "to_word must not be before from_word")
    project = owned_project(db, tenant_id, project_id)
    if not project.transcript:
        raise HTTPException(status.HTTP_409_CONFLICT, "the project has no transcript yet; POST .../transcribe")
    n = len(project.transcript["words"])
    if body.to_word >= n:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"the project has words 0 to {n - 1}")
    if not (body.voice or project.tts_voice):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give a voice: this project has no voice of its own")
    from video_studio.api import _check_voice

    voice = body.voice
    if voice is None and get_settings().tts_provider == "fish_audio":
        voice = project.tts_voice
        if voice and ":" not in voice:
            voice = f"fish:{voice}"
    _check_voice(db, tenant_id, voice)
    return queue(
        db,
        tenant_id,
        "studio_revoice",
        project.name,
        {"project_id": str(project.id), **body.model_dump(exclude_none=True)},
        idempotency_key,
    )


@router.get("/v1/studio/projects/{project_id}/timeline")
def export_timeline(
    project_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    format: Annotated[Literal["otio", "fcpxml", "edl"], Query()] = "otio",
) -> Response:
    """The current cut as a timeline for a desktop editor: OpenTimelineIO, FCPXML 1.10 or a CMX3600 EDL."""
    from video_studio.render import RenderError
    from video_studio.studio import timeline_export as te
    from video_studio.studio.jobs import project_edl
    from video_studio.studio.sources import locate

    project = owned_project(db, tenant_id, project_id)
    db.commit()  # probing the media can take a while
    try:
        source = locate(get_settings(), project)
    except RenderError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    edl = project_edl(project, source.duration_ms)
    words = []
    if project.transcript:
        words = [w for _, w in tr.edited_words(edl, tr.Transcript.from_json(project.transcript).words)]
    src = te.ExportSource(
        project.name,
        project.name,
        source.duration_ms,
        source.width or 1920,
        source.height or 1080,
        source.fps,
        source.has_audio,
    )
    fn, content_type, ext = te.EXPORTERS[format]
    if format == "edl":
        text = fn(edl, src, project.name)
    else:
        text = fn(edl, src, [te.ExportCaption(t, a, b) for a, b, t in tr.cues(words)], project.name)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", project.name)[:80] or "edit"
    return Response(
        text, media_type=content_type, headers={"Content-Disposition": f'attachment; filename="{safe}{ext}"'}
    )


# ---------- natural-language editing (the agent) ----------


class InstructionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instruction: str = Field(
        min_length=3, max_length=2000, description='e.g. "tighten the intro" or "cut the first minute"'
    )
    render: bool = Field(default=False, description="also render the result (counts against the quota)")


class InstructionOut(BaseModel):
    conversation_id: uuid.UUID
    run_id: uuid.UUID
    status: str
    reply: str | None
    edits: list[EditOut]
    diff: dict | None
    jobs: list[uuid.UUID]


@router.post("/v1/studio/projects/{project_id}/instructions", response_model=InstructionOut)
def instruct(project_id: uuid.UUID, body: InstructionBody, tenant_id: TenantId, db: DbSession) -> InstructionOut:
    """Tell the editing agent what you want in plain words. It reads the transcript and edits the cut with the same
    tools as POST .../edits, inside the agent's usual budget, permissions and history (see GET /v1/agent/conversations).
    The answer lists the edits it made and their combined diff; undo them with POST .../edits/undo."""
    from video_studio import agent_api
    from video_studio.db import AgentAction, AgentRun

    owned_project(db, tenant_id, project_id)
    conversation = agent_api.create_conversation(
        agent_api.ConversationCreate(title=f"Edit: {body.instruction[:80]}"), tenant_id, db
    )
    text = (
        f"Edit the studio project {project_id}. Read its transcript, then make the edit with edit_transcript. "
        f"Do not render unless asked. Instruction: {body.instruction}"
    )
    if body.render:
        text += " Then render the project with render_project."
    turn = agent_api.send_message(conversation.id, agent_api.MessageCreate(text=text), tenant_id, db, Response(), True)
    run = db.get_one(AgentRun, turn.run.id)
    from video_studio.studio.run_edits import run_edit_effects

    project = owned_project(db, tenant_id, project_id)
    edits, diff = run_edit_effects(db, tenant_id, project, run.id)
    jobs = (
        db.execute(
            select(Job.id)
            .where(
                Job.tenant_id == tenant_id,
                Job.kind.like("studio_%"),
                Job.options["project_id"].as_string() == str(project_id),
                Job.id.in_(
                    select(AgentAction.job_id).where(
                        AgentAction.run_id == run.id, AgentAction.tenant_id == tenant_id, AgentAction.outcome == "ok"
                    )
                ),
            )
            .order_by(Job.created_at, Job.id)
        )
        .scalars()
        .all()
    )
    audit("studio.instruction", project_id=str(project_id), edits=len(edits))
    return InstructionOut(
        conversation_id=conversation.id,
        run_id=run.id,
        status=run.status,
        reply=turn.reply,
        edits=[_edit_out(e) for e in edits],
        diff=diff,
        jobs=list(jobs),
    )


# ---------- animated video ----------


class AnimateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(min_length=3, max_length=500)
    format: Literal["short_reflection", "short_reflection_vertical", "long_listicle"] = "short_reflection"
    aspect: Literal["16:9", "9:16"] = "16:9"
    name: str | None = Field(default=None, min_length=1, max_length=200)
    folder: Folder = "/"

    @field_validator("topic")
    @classmethod
    def _topic(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) < 3:
            raise ValueError("topic must have at least 3 visible characters")
        return v

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        return clean_folder(v)


@router.post("/v1/studio/animations", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def animate(body: AnimateBody, tenant_id: TenantId, db: DbSession, idempotency_key: IdempotencyKey = None) -> JobOut:
    """Make a whole animated video from a topic: script, voice, pictures and animation. The result's project_id is the
    new project, already transcribed, so it can be edited like any other. Costs the operator provider fees."""
    if get_settings().studio_animation == "off":
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "animated videos are not switched on for this server")
    return queue(db, tenant_id, "studio_animate", body.topic, body.model_dump(), idempotency_key)


# ---------- account ----------


class UsageOut(BaseModel):
    days: int
    since: datetime
    totals: dict[str, dict]
    daily: dict[str, dict[str, float]]


@router.get("/v1/studio/usage", response_model=UsageOut)
def usage(tenant_id: TenantId, db: DbSession, days: Annotated[int, Query(ge=1, le=366)] = 30) -> UsageOut:
    """What this account used of the studio: minutes processed, files rendered, images, animated minutes and spoken
    characters, in total and by day."""
    return UsageOut(**meter.summary(db, tenant_id, days))


@router.get("/v1/studio/capabilities")
def capabilities(tenant_id: TenantId, db: DbSession) -> dict:
    from video_studio.caption_styles import STYLES
    from video_studio.studio import animation
    from video_studio.voiceover import asr_available

    s = get_settings()
    ok, reason = (True, "") if s.studio_animation == "off" else animation.get_backend(s.studio_animation).available()
    return {
        "transcription": {
            "available": asr_available(),
            "models": list(WHISPER_MODELS),
            "default": s.studio_whisper_model or s.upload_whisper_model,
        },
        "edit_operations": list(textedit.OPS),
        "caption_styles": list(STYLES),
        "timeline_formats": list(EXPORT_TYPES),
        "transcript_formats": list(tr.FORMATS),
        "clips": {"max_count": s.studio_max_clips},
        "animation": {
            "enabled": s.studio_animation != "off",
            "backend": s.studio_animation,
            "ready": ok,
            "note": reason,
        },
        "limits": {"multipart_max_bytes": MULTIPART_MAX_BYTES, "wait_s_max": 30},
    }
