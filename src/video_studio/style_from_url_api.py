"""Style-from-URL HTTP API: extract a reusable custom template from any video URL.

POST   /v1/templates/from-url                     Queue a Style-from-URL job (202; Idempotency-Key supported)
GET    /v1/templates/from-url                     List this tenant's Style-from-URL jobs
GET    /v1/templates/from-url/{style_job_id}      Inspect status, stages, draft template & preview URLs (?wait_s=0..30)
GET    /v1/templates/from-url/{style_job_id}/events  Fetch ordered stage progress events (JSON)
GET    /v1/templates/from-url/{style_job_id}/report  Fetch measured profile, citations, storyboard & markdown report
PATCH  /v1/templates/from-url/{style_job_id}      Edit/rename any field on the template draft or storyboard skeleton
POST   /v1/templates/from-url/{style_job_id}/save Save the reviewed/edited draft as a VS-08-008 custom template (201)
POST   /v1/templates/from-url/{style_job_id}/rerun Re-run from a resumable stage (fetch|analyze|synthesize|preview)
GET    /v1/templates/from-url/{style_job_id}/preview.png  Download deterministic PNG preview frame (404 cross-tenant)
GET    /v1/templates/from-url/{style_job_id}/sample.mp4   Download 10-15s placeholder sample MP4 (404 cross-tenant)
DELETE /v1/templates/from-url/{style_job_id}      Delete Style-from-URL job & purge any cached scratch artifacts
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError

from video_studio import style_from_url_service
from video_studio.api import DbSession, TenantId, _enqueue_all, _require_storage
from video_studio.config import get_settings
from video_studio.db import session_scope, utcnow
from video_studio.observability import audit
from video_studio.style_from_url import StyleFromUrlError
from video_studio.usage import admit

router = APIRouter()


@contextmanager
def _style_errors() -> Iterator[None]:
    try:
        yield
    except style_from_url_service.StyleFromUrlQuotaError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            str(exc),
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None
    except style_from_url_service.StyleFromUrlNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    except style_from_url_service.StyleFromUrlConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except StyleFromUrlError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None


@router.post("/v1/templates/from-url", status_code=status.HTTP_202_ACCEPTED)
def create_template_from_url(
    body: style_from_url_service.StyleFromUrlCreateRequest,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict[str, Any]:
    """Queue a staged, resumable Style-from-URL analysis job."""
    _require_storage()
    decision = admit(db, tenant_id, utcnow(), renders=False)
    with _style_errors():
        style_row, job, replayed = style_from_url_service.create_style_job(
            db, get_settings(), tenant_id, body, idempotency_key=idempotency_key
        )
    if replayed:
        return style_from_url_service.serialize_style_job(style_row)
    if not decision.allowed:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 30)},
        )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused by another job") from None
    _enqueue_all(db, [job])
    db.refresh(style_row)
    audit("style_from_url.create", style_job_id=str(style_row.id), job_id=str(job.id), platform=style_row.platform)
    return style_from_url_service.serialize_style_job(style_row)


@router.get("/v1/templates/from-url")
def list_templates_from_url(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[dict[str, Any]]:
    """List this tenant's Style-from-URL jobs, newest first."""
    return style_from_url_service.list_style_jobs(db, tenant_id, limit=limit)


@router.get("/v1/templates/from-url/{style_job_id}")
def get_template_from_url(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    wait_s: Annotated[int, Query(ge=0, le=30)] = 0,
) -> dict[str, Any]:
    """Inspect a Style-from-URL job's stage status, progress, draft template, and preview links."""
    with _style_errors():
        payload = style_from_url_service.get_style_job(db, tenant_id, style_job_id)
    if wait_s <= 0 or payload["status"] in {"succeeded", "failed", "cancelled"}:
        return payload

    # Release the request's DB connection before long-polling
    db.rollback()
    deadline = time.monotonic() + float(wait_s)
    while time.monotonic() < deadline:
        time.sleep(0.5)
        with session_scope() as poll_db:
            with _style_errors():
                payload = style_from_url_service.get_style_job(poll_db, tenant_id, style_job_id)
        if payload["status"] in {"succeeded", "failed", "cancelled"}:
            return payload
    return payload


@router.get("/v1/templates/from-url/{style_job_id}/events")
def get_template_from_url_events(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Return ordered stage and agent progress events for a Style-from-URL job."""
    with _style_errors():
        return style_from_url_service.get_style_events(db, tenant_id, style_job_id)


@router.get("/v1/templates/from-url/{style_job_id}/report")
def get_template_from_url_report(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Return the measured profile, field citations, storyboard skeleton, and human-readable style report."""
    with _style_errors():
        return style_from_url_service.get_style_report(db, tenant_id, style_job_id)


@router.patch("/v1/templates/from-url/{style_job_id}")
def update_template_from_url(
    style_job_id: uuid.UUID,
    body: style_from_url_service.StyleFromUrlUpdateRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Edit or rename any field on the synthesized template draft or storyboard skeleton."""
    with _style_errors():
        out = style_from_url_service.update_style_job(db, get_settings(), tenant_id, style_job_id, body)
    db.commit()
    return out


@router.post("/v1/templates/from-url/{style_job_id}/save", status_code=status.HTTP_201_CREATED)
def save_template_from_url(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: style_from_url_service.StyleFromUrlSaveRequest | None = None,
) -> dict[str, Any]:
    """Save the reviewed/edited draft as a tenant-owned VS-08-008 custom template."""
    with _style_errors():
        out = style_from_url_service.save_as_custom_template(db, get_settings(), tenant_id, style_job_id, body)
    db.commit()
    return out


@router.post("/v1/templates/from-url/{style_job_id}/rerun", status_code=status.HTTP_202_ACCEPTED)
def rerun_template_from_url(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    body: style_from_url_service.StyleFromUrlRerunRequest | None = None,
) -> dict[str, Any]:
    """Re-run analysis from any resumable stage (`fetch`, `analyze`, `synthesize`, or `preview`)."""
    _require_storage()
    decision = admit(db, tenant_id, utcnow(), renders=False)
    req = body or style_from_url_service.StyleFromUrlRerunRequest()
    with _style_errors():
        style_row, job = style_from_url_service.rerun_style_job(db, get_settings(), tenant_id, style_job_id, req)
    if not decision.allowed:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 30)},
        )
    db.commit()
    _enqueue_all(db, [job])
    db.refresh(style_row)
    audit("style_from_url.rerun", style_job_id=str(style_row.id), job_id=str(job.id), from_stage=req.from_stage)
    return style_from_url_service.serialize_style_job(style_row)


@router.get("/v1/templates/from-url/{style_job_id}/preview.png")
def get_template_from_url_preview_png(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Serve the deterministic PNG preview frame for a Style-from-URL draft."""
    with _style_errors():
        path = style_from_url_service.get_preview_path(db, get_settings(), tenant_id, style_job_id, kind="png")
    return FileResponse(path, media_type="image/png", filename=f"style-{style_job_id}.png")


@router.get("/v1/templates/from-url/{style_job_id}/sample.mp4")
def get_template_from_url_sample_mp4(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Serve the 10-15s placeholder sample MP4 rendered from the synthesized template."""
    with _style_errors():
        path = style_from_url_service.get_preview_path(db, get_settings(), tenant_id, style_job_id, kind="mp4")
    return FileResponse(path, media_type="video/mp4", filename=f"style-{style_job_id}-sample.mp4")


@router.delete("/v1/templates/from-url/{style_job_id}")
def delete_template_from_url(
    style_job_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Delete a Style-from-URL job and purge its cached scratch/preview artifacts (404 cross-tenant)."""
    with _style_errors():
        out = style_from_url_service.delete_style_job(db, get_settings(), tenant_id, style_job_id)
    db.commit()
    return out
