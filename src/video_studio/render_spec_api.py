"""Public declarative render API for agents (v1).

Routes:
  GET  /v1/schemas/render-spec/1   Published JSON Schema for RenderSpec v1
  POST /v1/renders/validate        Validate a spec and return all errors with RFC 6901 JSON pointers
  POST /v1/renders/estimate        Estimate duration, quota impact, and provider cost
  POST /v1/renders                 Validate and enqueue a deterministic render job (Idempotency-Key)
  GET  /v1/renders/{render_id}     Poll render status, output summary, and signed download links
  GET  /v1/renders/{render_id}/frame?t=  Single-frame preview PNG at timestamp t (seconds)
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import TERMINAL, Job, JobStatus
from video_studio.objectstore import from_settings, object_key
from video_studio.observability import _REQUEST_ID_RE, request_id_var
from video_studio.render import RenderError
from video_studio.render_spec import (
    MAX_RENDER_SPEC_BYTES,
    SCHEMA_VERSION,
    RenderEstimateOut,
    RenderSpec,
    ValidationIssue,
    ValidationResult,
    estimate_render_spec,
    json_pointer,
    render_spec_json_schema,
    validate_spec_payload,
)
from video_studio.render_spec_job import OUTPUT_FILES, extract_frame_png, render_preview_frame_png
from video_studio.storage import SigningError, available_downloads, check_writable, job_dir, sign
from video_studio.studio_api import _replay, queue
from video_studio.usage import TIMELINE_RENDER_KIND

router = APIRouter()
log = logging.getLogger(__name__)


def _resolve_request_id(request: Request) -> str:
    rid = request_id_var.get()
    if rid:
        return rid
    candidate = request.headers.get("x-request-id")
    if candidate and _REQUEST_ID_RE.fullmatch(candidate):
        return candidate
    return uuid.uuid4().hex


RenderIdempotencyKey = Annotated[
    str | None,
    Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"),
]


class RenderJobOut(BaseModel):
    id: uuid.UUID
    kind: str
    schema_version: str
    name: str | None
    status: str
    stage: str | None
    progress: float
    detail: str | None
    attempts: int
    error: str | None
    result: dict | None
    output: dict | None
    files: dict[str, str] | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


async def _read_render_json(request: Request) -> Any:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_RENDER_SPEC_BYTES:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"render spec exceeds {MAX_RENDER_SPEC_BYTES} bytes",
            )
        payload.extend(chunk)
    try:
        return json.loads(bytes(payload).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [{"pointer": "", "code": "invalid_json", "message": "request body must be valid UTF-8 JSON"}],
        ) from None


def _signed_files(job: Job) -> dict[str, str] | None:
    if job.status != JobStatus.SUCCEEDED or job.purged_at is not None:
        return None
    s = get_settings()
    names = available_downloads(job_dir(s.data_dir, job.tenant_id, job.id), only_existing=True)
    if not names:
        return {}
    if s.storage_backend == "s3":
        store = from_settings(s)
        return {
            name: store.presigned_get(object_key(job.tenant_id, job.id, name), s.signed_url_ttl_s, name)
            for name in names
        }
    try:
        return {
            name: (
                f"{s.public_base_url}/v1/media/"
                f"{sign(s.signing_secret, job.tenant_id, job.id, name, s.signed_url_ttl_s)}"
            )
            for name in names
        }
    except SigningError:
        return None


def _render_job_out(job: Job) -> RenderJobOut:
    opts = job.options or {}
    raw_spec = opts.get("spec") if isinstance(opts.get("spec"), dict) else {}
    output_summary = raw_spec.get("output") if isinstance(raw_spec.get("output"), dict) else None
    schema_ver = str(raw_spec.get("schema_version") or SCHEMA_VERSION)
    name = raw_spec.get("name") if isinstance(raw_spec.get("name"), str) else job.topic
    return RenderJobOut(
        id=job.id,
        kind=job.kind,
        schema_version=schema_ver,
        name=name,
        status=job.status.value,
        stage=job.stage,
        progress=job.progress,
        detail=job.detail,
        attempts=job.attempts,
        error=job.error,
        result=job.result,
        output=output_summary,
        files=_signed_files(job),
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


def _owned_render_job(db: Session, tenant_id: uuid.UUID, render_id: uuid.UUID) -> Job:
    job = db.scalar(
        select(Job).where(
            Job.id == render_id,
            Job.tenant_id == tenant_id,
            Job.kind == TIMELINE_RENDER_KIND,
        )
    )
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "render job not found")
    return job


def _provider_render_errors(spec: RenderSpec, tenant_id: uuid.UUID | None = None) -> list[ValidationIssue]:
    from video_studio.provider_materialize import validate_provider_ref

    issues: list[ValidationIssue] = []
    for ti, track in enumerate(spec.tracks):
        for ci, clip in enumerate(track.clips):
            provider = getattr(clip, "provider", None)
            if provider is not None:
                problem = validate_provider_ref(clip.kind, provider, settings=get_settings(), tenant_id=tenant_id)
                if problem is not None:
                    issues.append(
                        ValidationIssue(
                            pointer=json_pointer("tracks", ti, "clips", ci, "provider"),
                            code="provider_render_unsupported",
                            message=problem,
                        )
                    )
    return issues


@router.get("/v1/schemas/render-spec/1")
def get_render_spec_schema(_tenant_id: TenantId) -> dict[str, Any]:
    """Return the published JSON Schema (Draft 2020-12) for declarative render spec v1."""
    return render_spec_json_schema()


@router.post("/v1/renders/validate", response_model=ValidationResult)
async def validate_render(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
) -> ValidationResult:
    """Validate a declarative render spec and return every error with its RFC 6901 JSON pointer."""
    raw = await _read_render_json(request)
    _, result = validate_spec_payload(raw, db=db, tenant_id=tenant_id, data_dir=get_settings().data_dir)
    return result


@router.post("/v1/renders/estimate", response_model=RenderEstimateOut)
async def estimate_render(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
) -> RenderEstimateOut:
    """Estimate duration, quota impact, and provider cost dynamically from a render spec."""
    raw = await _read_render_json(request)
    spec, validation = validate_spec_payload(
        raw,
        db=db,
        tenant_id=tenant_id,
        data_dir=get_settings().data_dir,
        check_plan=False,
    )
    if spec is None or not validation.valid:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [issue.model_dump() for issue in validation.errors],
        )
    return estimate_render_spec(spec, db=db, tenant_id=tenant_id, settings=get_settings())


@router.post("/v1/renders", status_code=status.HTTP_202_ACCEPTED, response_model=RenderJobOut)
async def create_render(
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: RenderIdempotencyKey = None,
) -> RenderJobOut:
    """Validate a declarative render spec and enqueue a deterministic FFmpeg render job."""
    raw = await _read_render_json(request)
    settings = get_settings()
    spec, validation = validate_spec_payload(raw, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)

    if spec is not None:
        provider_issues = _provider_render_errors(spec, tenant_id)
        if provider_issues:
            validation = validation.model_copy(
                update={"valid": False, "errors": [*validation.errors, *provider_issues]}
            )

    if spec is None or not validation.valid:
        codes = {issue.code for issue in validation.errors}
        # Tenant-isolation rule: missing or cross-tenant uploads/assets/destinations answer 404 when structure is valid.
        if spec is not None and codes <= {"upload_not_found", "asset_not_found", "destination_not_found"}:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "referenced upload, asset, or destination not found")
        if spec is not None and codes <= {"digest_mismatch"}:
            raise HTTPException(status.HTTP_409_CONFLICT, "referenced upload digest mismatch")
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [issue.model_dump() for issue in validation.errors],
        )

    options = {"spec": spec.model_dump(mode="json")}
    replay = _replay(db, tenant_id, TIMELINE_RENDER_KIND, options, idempotency_key)
    if replay is not None:
        return _render_job_out(_owned_render_job(db, tenant_id, replay.id))

    try:
        check_writable(settings.data_dir)
    except OSError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage unavailable",
            headers={"Retry-After": "30"},
        ) from None

    reservation_ms = max(1, spec.effective_duration_ms())
    job_out = queue(
        db,
        tenant_id,
        TIMELINE_RENDER_KIND,
        spec.name or "Declarative timeline render",
        options,
        idempotency_key,
        reserved_render_ms=reservation_ms,
    )
    return _render_job_out(_owned_render_job(db, tenant_id, job_out.id))


@router.get("/v1/renders/{render_id}", response_model=RenderJobOut)
def get_render(
    render_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    wait_s: Annotated[int, Query(ge=0, le=30, description="Optional long-poll wait in seconds (0..30)")] = 0,
) -> RenderJobOut:
    """Return status, output metadata, and signed download URLs for one declarative render job."""
    job = _owned_render_job(db, tenant_id, render_id)
    if wait_s > 0 and job.status not in TERMINAL:
        deadline = time.monotonic() + wait_s
        while job.status not in TERMINAL and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            db.expire_all()
            job = _owned_render_job(db, tenant_id, render_id)
    return _render_job_out(job)


@router.get(
    "/v1/renders/{render_id}/frame",
    responses={200: {"content": {"image/png": {}}}},
)
def get_render_frame(
    render_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    t: Annotated[float, Query(ge=0.0, description="Timestamp in seconds for the preview frame")] = 0.0,
) -> Response:
    """Return a single-frame PNG preview at timestamp ``t`` (seconds) for a render job."""
    job = _owned_render_job(db, tenant_id, render_id)
    if job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
        raise HTTPException(status.HTTP_409_CONFLICT, f"render job is {job.status.value}")
    if job.purged_at is not None:
        raise HTTPException(status.HTTP_410_GONE, "render files were purged")

    raw_spec = (job.options or {}).get("spec")
    if not isinstance(raw_spec, dict):
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "render job is missing its spec")
    spec = RenderSpec.model_validate(raw_spec)
    duration_ms = (job.result or {}).get("duration_ms") or spec.effective_duration_ms()
    if t > duration_ms / 1000.0 + 1e-6:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"timestamp t={t}s exceeds render duration ({duration_ms / 1000.0:.3f}s)",
        )

    settings = get_settings()
    try:
        if job.status == JobStatus.SUCCEEDED:
            file_name = (job.result or {}).get("file") or OUTPUT_FILES[spec.output.format]
            local_file = job_dir(settings.data_dir, tenant_id, job.id) / file_name
            if local_file.is_file():
                png = extract_frame_png(local_file, t)
            elif settings.storage_backend == "s3":
                with tempfile.TemporaryDirectory(prefix="render-s3-frame-") as tmp:
                    fetched = Path(tmp) / file_name
                    from_settings(settings).get_file(object_key(tenant_id, job.id, file_name), fetched)
                    png = extract_frame_png(fetched, t)
            else:
                png = render_preview_frame_png(spec, t, db=db, tenant_id=tenant_id, data_dir=settings.data_dir)
        else:
            store = from_settings(settings) if settings.storage_backend == "s3" else None
            png = render_preview_frame_png(
                spec, t, db=db, tenant_id=tenant_id, data_dir=settings.data_dir, object_store=store
            )
    except RenderError:
        rid = _resolve_request_id(request)
        log.exception(
            "render frame preview failed (render_id=%s, t=%.3f, request_id=%s)",
            render_id,
            t,
            rid,
            extra={"render_id": str(render_id), "frame_t": t, "request_id": rid},
        )
        safe_message = "frame preview failed"
        return JSONResponse(
            {
                "detail": safe_message,
                "error": {
                    "code": "render_failed",
                    "message": safe_message,
                    "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
                    "retryable": True,
                    "request_id": rid,
                },
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            headers={"X-Request-ID": rid},
        )

    return Response(
        content=png,
        media_type="image/png",
        headers={
            "X-Frame-Timestamp": f"{t:.3f}",
            "Cache-Control": "private, max-age=60",
        },
    )
