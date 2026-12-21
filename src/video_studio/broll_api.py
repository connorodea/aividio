"""Auto B-roll planning, compositing job creation, and timeline provenance inspection (VS-08-003).

GET  /v1/broll/layouts                supported layouts and user-facing aliases (cover, split-50, pip, ...)
POST /v1/broll/plan                   dry-run B-roll planner (0-100% frequency + manual inserts)
POST /v1/broll/jobs                   enqueue an uploaded-footage B-roll compositing job (202 JobOut)
GET  /v1/broll/jobs/{job_id}/manifest inspect inserted B-roll assets, layouts, hashes, and provenance
"""

import logging
import uuid
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio import broll
from video_studio.broll_compositor import (
    BrollInsertSpec,
    BrollResourceNotFoundError,
    BrollValidationError,
    check_upload_for_tenant,
    layout_catalog,
    load_broll_manifest,
    normalize_broll_layout,
    plan_broll_inserts,
)
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, Upload, UploadStatus, utcnow
from video_studio.edit_ops import Word
from video_studio.ingest import is_audio, upload_kind
from video_studio.observability import audit
from video_studio.timeline import Caption

log = logging.getLogger(__name__)


class BrollLayoutOut(BaseModel):
    id: str
    aliases: list[str]
    description: str


class BrollWordIn(BaseModel):
    text: str = Field(min_length=1, max_length=100)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _bounds(self) -> "BrollWordIn":
        if self.end_ms <= self.start_ms:
            raise ValueError("word end_ms must be greater than start_ms")
        return self


class BrollManualInsertIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    query: str = Field(min_length=1, max_length=80)
    layout: str | None = Field(
        default=None,
        description="cover/full, split/split_50_50/split-50, pip/pip-br, pip-tr, split-35, rounded",
    )
    asset_upload_id: uuid.UUID | None = Field(
        default=None, description="optional tenant-owned ready video upload UUID to composite directly"
    )

    @field_validator("query")
    @classmethod
    def _clean_query(cls, v: str) -> str:
        cleaned = " ".join(v.split())
        if not cleaned:
            raise ValueError("query must not be blank")
        return cleaned

    @field_validator("layout")
    @classmethod
    def _valid_layout(cls, v: str | None) -> str | None:
        if v is None:
            return None
        # Validate without echoing caller input; preserve original alias for requested_layout reporting.
        normalize_broll_layout(v)
        return v.strip()

    @model_validator(mode="after")
    def _window(self) -> "BrollManualInsertIn":
        if self.end_ms - self.start_ms < broll.MANUAL_MIN_MS:
            raise ValueError(f"B-roll must last at least {broll.MANUAL_MIN_MS} ms")
        return self


class BrollPlanRequest(BaseModel):
    upload_id: uuid.UUID
    frequency: int = Field(default=40, ge=0, le=100, description="target B-roll coverage percentage (0-100)")
    default_layout: str = Field(default="cover", description="default layout for auto-planned slots")
    layout_cycle: list[str] | None = Field(
        default=None,
        max_length=20,
        description="optional per-insert layout cycle (e.g. ['cover', 'split_50_50', 'pip'])",
    )
    slot_ms: int = Field(default=2400, ge=broll.MIN_SLOT_MS, le=broll.MAX_SLOT_MS)
    manual_inserts: list[BrollManualInsertIn] = Field(default_factory=list, max_length=50)
    words: list[BrollWordIn] = Field(default_factory=list, max_length=10000)

    @field_validator("default_layout")
    @classmethod
    def _valid_default_layout(cls, v: str) -> str:
        normalize_broll_layout(v)
        return v.strip()

    @field_validator("layout_cycle")
    @classmethod
    def _valid_layout_cycle(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("layout_cycle must contain at least one layout when provided")
        for item in v:
            normalize_broll_layout(item)
        return [item.strip() for item in v]


class BrollJobCreate(BrollPlanRequest):
    captions: list[Caption] | None = Field(default=None, max_length=2000)
    burn_captions: bool = Field(
        default=True, description="burn word-timed captions when words or captions are provided"
    )
    enable_procedural_fallback: bool = Field(
        default=True, description="synthesize offline procedural B-roll when library and stock have no match"
    )
    width: int = Field(default=1080, ge=240, le=4096, multiple_of=2)
    height: int = Field(default=1920, ge=240, le=4096, multiple_of=2)
    fps: int = Field(default=30, ge=12, le=60)


class PlannedBrollInsertOut(BaseModel):
    start_ms: int
    end_ms: int
    duration_ms: int
    query: str
    layout: str
    requested_layout: str
    source_mode: str
    asset_upload_id: str | None = None


class BrollPlanOut(BaseModel):
    upload_id: uuid.UUID
    duration_ms: int
    frequency: int
    default_layout: str
    insert_count: int
    coverage_ms: int
    coverage_pct: float
    planned: list[PlannedBrollInsertOut]


class BrollProvenanceOut(BaseModel):
    source: str
    license: str
    author: str | None = None
    url: str | None = None
    upload_id: str | None = None


class BrollInsertRecordOut(BaseModel):
    index: int
    start_ms: int
    end_ms: int
    duration_ms: int
    query: str
    layout: str
    requested_layout: str
    source_mode: str
    asset_id: str
    path: str
    container: str | None = None
    sha256: str
    provenance: BrollProvenanceOut


class BrollManifestOut(BaseModel):
    job_id: uuid.UUID
    source_upload_id: uuid.UUID | None = None
    frequency: int
    duration_ms: int
    insert_count: int
    inserts: list[BrollInsertRecordOut]


def _check_video_upload(db: Session, tenant_id: uuid.UUID, upload_id: uuid.UUID, *, field_name: str) -> Upload:
    """Validate upload ownership (404), readiness (409), and video kind (422)."""
    row = db.execute(select(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id)).scalar_one_or_none()
    if row is None or row.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if row.status != UploadStatus.READY:
        raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {row.status.value}, not ready")
    if upload_kind(row.filename) != "video" or is_audio(row.filename):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"loc": ["body", field_name], "msg": "B-roll compositing requires a video upload", "type": "value_error"}],
        )
    if not row.duration_ms or row.duration_ms <= 0:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"loc": ["body", field_name], "msg": "uploaded video has no readable duration", "type": "value_error"}],
        )
    return row


def _validate_manual_asset_uploads(db: Session, tenant_id: uuid.UUID, inserts: list[BrollManualInsertIn]) -> None:
    seen: set[uuid.UUID] = set()
    for idx, item in enumerate(inserts):
        if item.asset_upload_id is None or item.asset_upload_id in seen:
            continue
        seen.add(item.asset_upload_id)
        try:
            check_upload_for_tenant(db, tenant_id, item.asset_upload_id, require_video=True)
        except BrollResourceNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found") from exc
        except BrollValidationError as exc:
            msg = str(exc)
            if "not ready" in msg:
                raise HTTPException(status.HTTP_409_CONFLICT, msg) from exc
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                [{"loc": ["body", "manual_inserts", idx, "asset_upload_id"], "msg": msg, "type": "value_error"}],
            ) from exc


def _plan_for_request(body: BrollPlanRequest, duration_ms: int) -> BrollPlanOut:
    words = [Word(w.text, w.start_ms, w.end_ms) for w in body.words]
    manual = [
        BrollInsertSpec(
            start_ms=m.start_ms,
            end_ms=m.end_ms,
            query=m.query,
            layout=m.layout or body.default_layout,
            asset_upload_id=str(m.asset_upload_id) if m.asset_upload_id else None,
        )
        for m in body.manual_inserts
    ]
    try:
        planned = plan_broll_inserts(
            words,
            total_ms=duration_ms,
            frequency=body.frequency,
            default_layout=body.default_layout,
            layout_cycle=body.layout_cycle,
            slot_ms=body.slot_ms,
            manual_inserts=manual,
        )
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"loc": ["body", "manual_inserts"], "msg": str(exc), "type": "value_error"}],
        ) from exc

    coverage_ms = sum(p.end_ms - p.start_ms for p in planned)
    coverage_pct = round((coverage_ms / duration_ms) * 100.0, 2) if duration_ms > 0 else 0.0
    return BrollPlanOut(
        upload_id=body.upload_id,
        duration_ms=duration_ms,
        frequency=body.frequency,
        default_layout=normalize_broll_layout(body.default_layout),
        insert_count=len(planned),
        coverage_ms=coverage_ms,
        coverage_pct=coverage_pct,
        planned=[
            PlannedBrollInsertOut(
                start_ms=p.start_ms,
                end_ms=p.end_ms,
                duration_ms=p.end_ms - p.start_ms,
                query=p.query,
                layout=p.layout,
                requested_layout=p.requested_layout,
                source_mode=p.source_mode,
                asset_upload_id=p.asset_upload_id,
            )
            for p in planned
        ],
    )


def _job_options_payload(body: BrollJobCreate) -> dict:
    return {
        "frequency": body.frequency,
        "default_layout": body.default_layout,
        "layout_cycle": body.layout_cycle,
        "slot_ms": body.slot_ms,
        "manual_inserts": [m.model_dump(mode="json") for m in body.manual_inserts],
        "words": [w.model_dump(mode="json") for w in body.words],
        "captions": [c.model_dump(mode="json") for c in body.captions] if body.captions is not None else None,
        "burn_captions": body.burn_captions,
        "enable_procedural_fallback": body.enable_procedural_fallback,
        "width": body.width,
        "height": body.height,
        "fps": body.fps,
    }


def list_broll_layouts(_tenant_id: uuid.UUID) -> list[BrollLayoutOut]:
    """Return the supported B-roll layouts and aliases."""
    return [BrollLayoutOut.model_validate(item) for item in layout_catalog()]


def get_broll_manifest(job_id: uuid.UUID, tenant_id: uuid.UUID, db: Session) -> BrollManifestOut:
    """Inspect a succeeded tenant-owned job's B-roll manifest and per-insert provenance."""
    job = db.execute(select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.status.value}, not succeeded")
    try:
        raw = load_broll_manifest(get_settings().data_dir, tenant_id, job.id)
    except BrollResourceNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "B-roll manifest not found") from exc

    raw_src_upload = raw.get("source_upload_id")
    src_upload_id = uuid.UUID(str(raw_src_upload)) if raw_src_upload else job.source_upload_id
    return BrollManifestOut(
        job_id=job.id,
        source_upload_id=src_upload_id,
        frequency=int(raw.get("frequency", 0)),
        duration_ms=int(raw.get("duration_ms", 0)),
        insert_count=int(raw.get("insert_count", len(raw.get("inserts") or []))),
        inserts=[BrollInsertRecordOut.model_validate(item) for item in (raw.get("inserts") or [])],
    )


def build_router() -> APIRouter:
    """Create the `/v1/broll/*` router without creating an import cycle with `api.py`."""
    from video_studio.api import DbSession, JobOut, TenantId, _out, _require_storage

    router = APIRouter()

    @router.get("/v1/broll/layouts", response_model=list[BrollLayoutOut])
    def get_layouts(tenant_id: TenantId) -> list[BrollLayoutOut]:
        """List supported B-roll layouts and accepted user-facing aliases."""
        return list_broll_layouts(tenant_id)

    @router.post("/v1/broll/plan", response_model=BrollPlanOut)
    def plan_broll_route(body: BrollPlanRequest, tenant_id: TenantId, db: DbSession) -> BrollPlanOut:
        """Dry-run B-roll planning (frequency 0-100% + per-insert layouts) without queuing a job."""
        upload = _check_video_upload(db, tenant_id, body.upload_id, field_name="upload_id")
        _validate_manual_asset_uploads(db, tenant_id, body.manual_inserts)
        return _plan_for_request(body, int(upload.duration_ms or 0))

    @router.post("/v1/broll/jobs", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
    def create_broll_job(
        body: BrollJobCreate,
        tenant_id: TenantId,
        db: DbSession,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
    ) -> JobOut:
        """Queue an uploaded-footage auto/manual B-roll compositing job."""
        from video_studio.spend import require_spend_capacity
        from video_studio.usage import admit
        from video_studio.worker import enqueue

        _require_storage()
        options_payload = _job_options_payload(body)

        if idempotency_key:
            existing = db.execute(
                select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if existing is not None:
                if (
                    existing.kind != "broll_compose"
                    or existing.source_upload_id != body.upload_id
                    or (existing.options or {}) != options_payload
                ):
                    raise HTTPException(
                        status.HTTP_409_CONFLICT, "idempotency key reused with different B-roll job options"
                    )
                return _out(existing)

        upload = _check_video_upload(db, tenant_id, body.upload_id, field_name="upload_id")
        _validate_manual_asset_uploads(db, tenant_id, body.manual_inserts)
        # Validate slot windows against the upload duration before charging quota or queuing.
        _plan_for_request(body, int(upload.duration_ms or 0))

        decision = admit(db, tenant_id, utcnow())
        if not decision.allowed:
            db.rollback()
            audit("job.rejected_quota", reason=decision.reason)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                decision.reason,
                headers={"Retry-After": str(decision.retry_after_s or 60)},
            )
        require_spend_capacity(db, get_settings(), tenant_id, operation="broll.jobs.create", rollback_on_deny=True)

        title = " ".join(PurePath(upload.filename).stem.replace("_", " ").split())[:500]
        job = Job(
            tenant_id=tenant_id,
            topic=title if len(title) >= 3 else "B-roll composite",
            template=normalize_broll_layout(body.default_layout),
            kind="broll_compose",
            source_upload_id=upload.id,
            options=options_payload,
            idempotency_key=idempotency_key,
        )
        db.add(job)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "concurrent request with the same idempotency key") from exc

        try:
            enqueue(job.id)
        except Exception as exc:
            log.exception("enqueue failed for broll job %s", job.id)
            job.status, job.error, job.finished_at = JobStatus.FAILED, "could not enqueue job", utcnow()
            db.commit()
            from video_studio.job_events import publish_job_event

            publish_job_event(job.id, "job.failed", status="failed", error=job.error)
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc

        db.refresh(job)
        audit("broll.job_created", job_id=str(job.id), upload_id=str(upload.id), frequency=body.frequency)
        return _out(job)

    @router.get("/v1/broll/jobs/{job_id}/manifest", response_model=BrollManifestOut)
    def get_broll_manifest_route(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> BrollManifestOut:
        """Inspect every B-roll clip inserted into a finished job, with SHA-256 and provenance."""
        return get_broll_manifest(job_id, tenant_id, db)

    return router
