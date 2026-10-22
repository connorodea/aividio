import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import __version__
from video_studio.config import get_settings
from video_studio.db import TERMINAL, ApiKey, Job, JobStatus, get_session, hash_key, utcnow
from video_studio.observability import RequestContextMiddleware, audit, bind, configure_logging, render_prometheus
from video_studio.storage import DOWNLOADABLE, SigningError, job_dir, sign, verify

log = logging.getLogger(__name__)
configure_logging(get_settings().log_level)
app = FastAPI(title="Video Studio API", version=__version__)
app.add_middleware(RequestContextMiddleware)

DbSession = Annotated[Session, Depends(get_session)]


def current_tenant(db: DbSession, authorization: Annotated[str | None, Header()] = None) -> uuid.UUID:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})
    key = db.execute(select(ApiKey).where(ApiKey.key_hash == hash_key(authorization[7:].strip()),
                                          ApiKey.revoked_at.is_(None))).scalar_one_or_none()
    if key is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid API key",
                            headers={"WWW-Authenticate": "Bearer"})
    bind(tenant_id=str(key.tenant_id))
    return key.tenant_id


TenantId = Annotated[uuid.UUID, Depends(current_tenant)]


class JobCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    template: str = "bold"

    @field_validator("template")
    @classmethod
    def _known_template(cls, v: str) -> str:
        from video_studio.templates import TEMPLATES

        if v not in TEMPLATES:
            raise ValueError(f"unknown template; choose one of {', '.join(TEMPLATES)}")
        return v

    @field_validator("topic")
    @classmethod
    def _clean(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) < 3:
            raise ValueError("topic must have at least 3 visible characters")
        return v


class JobOut(BaseModel):
    id: uuid.UUID
    topic: str
    template: str
    status: JobStatus
    stage: str | None
    progress: float
    detail: str | None
    attempts: int
    error: str | None
    result: dict | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _out(job: Job) -> JobOut:
    return JobOut.model_validate(job, from_attributes=True)


def _owned_job(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    job = db.execute(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(db: DbSession, authorization: Annotated[str | None, Header()] = None) -> PlainTextResponse:
    """Prometheus text format. Job counts come from the database so they include every worker process."""
    import hmac

    token = get_settings().metrics_token
    if token and not hmac.compare_digest(authorization or "", f"Bearer {token}"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "metrics token required")
    from sqlalchemy import func

    counts = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    lines = ["# HELP video_studio_jobs Jobs currently in each status (all tenants).",
             "# TYPE video_studio_jobs gauge"]
    lines += [f'video_studio_jobs{{status="{s.value}"}} {counts.get(s, 0)}' for s in JobStatus]
    return PlainTextResponse(render_prometheus() + "\n".join(lines) + "\n",
                             media_type="text/plain; version=0.0.4")


@app.post("/v1/jobs", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def create_job(body: JobCreate, tenant_id: TenantId, db: DbSession,
               idempotency_key: Annotated[str | None, Header(max_length=128)] = None) -> JobOut:
    from video_studio.worker import enqueue

    if idempotency_key:
        existing = db.execute(select(Job).where(Job.tenant_id == tenant_id,
                                                Job.idempotency_key == idempotency_key)).scalar_one_or_none()
        if existing:
            if existing.topic != body.topic:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different topic")
            return _out(existing)
    from video_studio.usage import admit

    decision = admit(db, tenant_id, utcnow())
    if not decision.allowed:
        db.rollback()
        audit("job.rejected_quota", reason=decision.reason)
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, decision.reason,
                            headers={"Retry-After": str(decision.retry_after_s or 60)})
    job = Job(tenant_id=tenant_id, topic=body.topic, template=body.template, idempotency_key=idempotency_key)
    db.add(job)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "concurrent request with the same idempotency key") from exc
    try:
        enqueue(job.id)
    except Exception as exc:
        log.exception("enqueue failed for job %s", job.id)
        job.status, job.error, job.finished_at = JobStatus.FAILED, "could not enqueue job", utcnow()
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc
    db.refresh(job)
    audit("job.created", job_id=str(job.id))
    return _out(job)


@app.get("/v1/templates")
def templates(_tenant_id: TenantId) -> list[dict]:
    from video_studio.templates import catalog

    return catalog()


@app.get("/v1/jobs", response_model=list[JobOut])
def list_jobs(tenant_id: TenantId, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 20,
              before: datetime | None = None) -> list[JobOut]:
    q = select(Job).where(Job.tenant_id == tenant_id)
    if before:
        q = q.where(Job.created_at < before)
    jobs = db.execute(q.order_by(Job.created_at.desc()).limit(limit)).scalars()
    return [_out(j) for j in jobs]


@app.get("/v1/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobOut:
    return _out(_owned_job(db, tenant_id, job_id))


@app.post("/v1/jobs/{job_id}/cancel", response_model=JobOut)
def cancel_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobOut:
    job = db.execute(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id)
                     .with_for_update()).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is already {job.status.value}")
    job.cancel_requested = True
    if job.status == JobStatus.QUEUED:
        job.status, job.finished_at = JobStatus.CANCELLED, utcnow()
    db.commit()
    audit("job.cancel_requested", job_id=str(job.id), status=job.status.value)
    return _out(job)


class DownloadLinks(BaseModel):
    expires_in: int
    files: dict[str, str]


@app.get("/v1/jobs/{job_id}/files", response_model=DownloadLinks)
def job_files(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DownloadLinks:
    job = _owned_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "job has not succeeded")
    s = get_settings()
    if s.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        store = from_settings(s)
        return DownloadLinks(expires_in=s.signed_url_ttl_s, files={
            name: store.presigned_get(object_key(tenant_id, job_id, name), s.signed_url_ttl_s, name)
            for name in DOWNLOADABLE})
    try:
        links = {
            name: f"{s.public_base_url}/v1/media/"
            + sign(s.signing_secret, tenant_id, job_id, name, s.signed_url_ttl_s)
            for name in DOWNLOADABLE
        }
    except SigningError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "downloads are not configured") from exc
    return DownloadLinks(expires_in=s.signed_url_ttl_s, files=links)


@app.get("/v1/media/{token}")
def media(token: str) -> FileResponse:
    s = get_settings()
    try:
        tenant_id, job_id, name = verify(s.signing_secret, token)
    except SigningError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    path = job_dir(s.data_dir, tenant_id, job_id) / name
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    return FileResponse(path, media_type=DOWNLOADABLE[name], filename=name)
