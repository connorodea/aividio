"""Queue data-bound designs on the existing Studio jobs and webhook delivery service."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticSerializationError
from sqlalchemy import Select, select

from video_studio import webhooks
from video_studio.api import DbSession, JobOut, TenantId, _out, _require_storage
from video_studio.creative_element_api import ElementManifest, ResolveRequest, _get_revision, _read_json, bind_element
from video_studio.creative_render_api import RenderKey
from video_studio.creative_render_job import MAX_RENDER_REQUEST_BYTES, RenderRequest, validate_audio, validate_input
from video_studio.db import TERMINAL, Batch, Job, JobStatus, WebhookDelivery, utcnow
from video_studio.graphics.creative_batch import MAX_DATA_BYTES, _bindings, _rows, _values
from video_studio.graphics.creative_design import MAX_VARIABLES, DesignValues
from video_studio.observability import audit
from video_studio.studio_api import dispatch_job
from video_studio.usage import (
    CREATIVE_RENDER_KIND,
    RESERVED_RENDER_MS,
    bulk_rejection,
    current_usage,
    lock_tenant,
    plan_for,
)

router = APIRouter(prefix="/v1/creative/batches")
MAX_BATCH_BYTES = 2 * MAX_DATA_BYTES + MAX_RENDER_REQUEST_BYTES
REJECTED_ROW = "row does not match the design text bindings"


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    render: RenderRequest
    data_format: Literal["csv", "json"]
    data: str = Field(min_length=1)
    bindings: tuple[Annotated[str, Field(min_length=1, max_length=256)], ...] = Field(
        default=(), max_length=MAX_VARIABLES
    )

    @field_validator("name")
    @classmethod
    def name_has_text(cls, name: str) -> str:
        if not name.strip():
            raise ValueError("name must not be blank")
        return name


class BatchRequest(BatchInput):
    webhook_url: str | None = Field(default=None, max_length=2048)

    @field_validator("webhook_url")
    @classmethod
    def public_https_shape(cls, url: str | None) -> str | None:
        if url is not None and (problem := webhooks.url_shape_problem(url)):
            raise ValueError(problem)
        return url


class BatchSummary(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    row_count: int


class BatchRow(BaseModel):
    row: int
    status: JobStatus | Literal["rejected"]
    error: str | None = None
    job: JobOut | None = None


class BatchOut(BatchSummary):
    status: Literal["queued", "running", "completed"]
    counts: dict[str, int]
    rows: list[BatchRow]


async def _read_batch(request: Request, _tenant: TenantId) -> BatchRequest:
    data = await _read_json(request, MAX_BATCH_BYTES)
    try:
        return BatchRequest.model_validate(data)
    except ValueError:
        raise HTTPException(422, "invalid creative batch request") from None


def _owned(tenant_id: UUID) -> Select[tuple[Batch]]:
    return select(Batch).where(Batch.tenant_id == tenant_id, Batch.creative_key.is_not(None))


def _get(db: DbSession, tenant_id: UUID, batch_id: UUID) -> Batch:
    batch = db.scalar(_owned(tenant_id).where(Batch.id == batch_id))
    if batch is None:
        raise HTTPException(404, "creative batch not found")
    return batch


def _jobs(batch: Batch) -> Select[tuple[Job]]:
    return select(Job).where(
        Job.tenant_id == batch.tenant_id, Job.batch_id == batch.id, Job.kind == CREATIVE_RENDER_KIND
    )


def _summary(batch: Batch) -> BatchSummary:
    return BatchSummary(
        id=batch.id, name=batch.name, created_at=batch.created_at, row_count=len(batch.creative_request["jobs"])
    )


def _batch_out(batch: Batch, jobs: list[Job]) -> BatchOut:
    by_id = {str(job.id): job for job in jobs}
    rows = []
    counts = dict.fromkeys([*(state.value for state in JobStatus), "rejected"], 0)
    for row, job_id in enumerate(batch.creative_request["jobs"], 1):
        job = by_id[job_id] if job_id is not None else None
        entry = (
            BatchRow(row=row, status=job.status, job=_out(job))
            if job is not None
            else BatchRow(row=row, status="rejected", error=REJECTED_ROW)
        )
        counts[entry.status] += 1
        rows.append(entry)
    state = "completed"
    if counts["queued"] or counts["running"]:
        state = "queued" if not counts["running"] and all(j.status == JobStatus.QUEUED for j in jobs) else "running"
    return BatchOut(**_summary(batch).model_dump(), status=state, counts=counts, rows=rows)


def _replay(db: DbSession, tenant_id: UUID, key: str, digest: str) -> BatchOut | None:
    batch = db.scalar(_owned(tenant_id).where(Batch.creative_key == key))
    if batch is None:
        return None
    if batch.creative_request["sha256"] != digest:
        raise HTTPException(409, "idempotency key reused with a different creative batch")
    return _batch_out(batch, list(db.scalars(_jobs(batch))))


def batch_rows(request: BatchInput) -> list[dict]:
    data = request.data.encode()
    if len(data) > MAX_DATA_BYTES:
        raise HTTPException(413, "creative batch data is too large")
    try:
        return _rows(data, "." + request.data_format)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def _row_values(request: BatchRequest, element: ElementManifest) -> list[DesignValues | None]:
    rows = batch_rows(request)
    try:
        bindings = _bindings(element.design, list(request.bindings))
    except ValueError:
        raise HTTPException(422, "bind each declared text slot to a column with SLOT=COLUMN") from None
    common = request.render.values
    values = []
    for row in rows:
        try:
            bound = _values(row, bindings).overrides
            if any("\0" in value.value for value in bound):
                raise ValueError("row text contains a null character")
            overrides = {value.name: value for value in common.overrides}
            overrides.update({value.name: value for value in bound})
            resolved = DesignValues(canvas=common.canvas, overrides=tuple(overrides.values()))
            bind_element(element, ResolveRequest(sha256=element.reference.sha256, values=resolved))
            values.append(resolved)
        except (ValueError, HTTPException):
            values.append(None)
    return values


@router.post(
    "",
    status_code=202,
    responses={
        404: {"description": "The render revision or a shared input does not exist in this workspace."},
        409: {"description": "The pinned digest or idempotency key does not match."},
        413: {"description": "The request body or decoded dataset exceeds the byte limit."},
        422: {"description": "The batch is malformed or no data row matches the design."},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/CreativeBatchRequest"}}},
        }
    },
)
def submit_batch(
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderKey,
    request: Annotated[BatchRequest, Depends(_read_batch)],
) -> BatchOut:
    return queue_batch(tenant_id, db, idempotency_key, request)


def queue_batch(
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: str,
    request: BatchRequest,
    *,
    on_admitted: Callable[[UUID], None] | None = None,
) -> BatchOut:
    try:
        digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
        render = request.render
        ref = render.reference
        previous = _replay(db, tenant_id, idempotency_key, digest)
        if previous is not None:
            return previous
        _require_storage()
        inputs = validate_input(db, tenant_id, render)
        element = _get_revision(db, tenant_id, render.library_id, ref.design_id, ref.revision)
        values = _row_values(request, element)
    except (UnicodeEncodeError, PydanticSerializationError):
        raise HTTPException(422, "creative batch text must be UTF-8") from None
    valid = sum(value is not None for value in values)
    if valid == 0:
        raise HTTPException(422, "no row matches the design text bindings")
    if request.webhook_url:
        if problem := webhooks.target_problem(db, tenant_id, request.webhook_url):
            raise HTTPException(422, problem)

    tenant = lock_tenant(db, tenant_id)
    previous = _replay(db, tenant_id, idempotency_key, digest)
    if previous is not None:
        return previous
    now = utcnow()
    plan = plan_for(tenant)
    if inputs.duration_ms > plan.max_video_seconds * 1000:
        raise HTTPException(422, "render exceeds the workspace duration limit")
    usage = current_usage(db, tenant, now, include_reserved=True)
    reserved = (inputs.reservation_ms,) * valid
    if reason := bulk_rejection(plan, usage, valid, reserved_ms=reserved):
        raise HTTPException(429, reason, headers={"Retry-After": "60"})
    if render.audio:
        validate_audio(db, tenant_id, render.audio, inputs.composition, lock=True)
    batch = Batch(id=uuid4(), tenant_id=tenant_id, name=request.name, template="creative", creative_key=idempotency_key)
    jobs, row_ids = [], []
    for value in values:
        if value is None:
            row_ids.append(None)
            continue
        options = render.model_copy(update={"values": value}).model_dump(mode="json")
        job = Job(
            id=uuid4(),
            tenant_id=tenant_id,
            batch_id=batch.id,
            topic=f"Render {ref.design_id}",
            kind=CREATIVE_RENDER_KIND,
            options={**options, RESERVED_RENDER_MS: inputs.reservation_ms},
        )
        jobs.append(job)
        row_ids.append(str(job.id))
    batch.creative_request = {"sha256": digest, "jobs": row_ids}
    db.add(batch)
    db.flush()
    db.add_all(jobs)
    if request.webhook_url:
        db.flush()
        db.add_all(WebhookDelivery(job_id=job.id, tenant_id=tenant_id, url=request.webhook_url) for job in jobs)
    if on_admitted is not None:
        on_admitted(batch.id)
    db.commit()
    audit("creative.batch_queued", batch_id=str(batch.id), jobs=valid, rejected=len(values) - valid)
    for job in jobs:
        if not dispatch_job(job):
            break  # The existing queued-job sweep recovers this and the remaining rows.
    return _batch_out(batch, list(db.scalars(_jobs(batch).execution_options(populate_existing=True))))


@router.get("")
def list_batches(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: datetime | None = None,
) -> list[BatchSummary]:
    query = _owned(tenant_id)
    if before is not None:
        query = query.where(Batch.created_at < before)
    return [_summary(batch) for batch in db.scalars(query.order_by(Batch.created_at.desc(), Batch.id).limit(limit))]


@router.get("/{batch_id}")
def get_batch(batch_id: UUID, tenant_id: TenantId, db: DbSession) -> BatchOut:
    batch = _get(db, tenant_id, batch_id)
    return _batch_out(batch, list(db.scalars(_jobs(batch))))


@router.post("/{batch_id}/cancel")
def cancel_batch(batch_id: UUID, tenant_id: TenantId, db: DbSession) -> BatchOut:
    batch = _get(db, tenant_id, batch_id)
    jobs = list(db.scalars(_jobs(batch).order_by(Job.id).with_for_update()))
    now = utcnow()
    for job in jobs:
        if job.status not in TERMINAL:
            job.cancel_requested = True
            if job.status == JobStatus.QUEUED:
                job.status, job.finished_at = JobStatus.CANCELLED, now
    db.commit()
    audit("creative.batch_cancel_requested", batch_id=str(batch.id))
    return _batch_out(batch, jobs)
