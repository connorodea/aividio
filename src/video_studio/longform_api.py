"""Long-form 16:9 jobs HTTP API (VS-15-003).

Routes (all authenticated and tenant-isolated):
  GET  /v1/longform/policy                    Plan long-form policy & quotas (from docs/DECISIONS.md + Settings)
  GET  /v1/longform/templates                 Built-in 16:9 + tenant custom long-form templates with plan caps
  POST /v1/longform/validate                  Dry-run validate template, orientation, duration, and plan quotas
  POST /v1/longform/jobs                      Queue a 16:9 long-form job (pipeline or chaptered; Idempotency-Key)
  GET  /v1/longform/jobs                      List this tenant's long-form jobs
  GET  /v1/longform/jobs/{job_id}             Show one tenant-owned long-form job (404 cross-tenant)
  POST /v1/longform/jobs/{job_id}/cancel      Cancel a queued or running long-form job (404 cross-tenant)
  GET  /v1/longform/jobs/{job_id}/verify      Read verify.json for a succeeded long-form job (404 cross-tenant)
  GET  /v1/longform/jobs/{job_id}/files/{fn}  Download a verified output artifact (404 cross-tenant / traversal)
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from video_studio.api import DbSession, TenantId, _out, _unprocessable
from video_studio.config import get_settings
from video_studio.db import TERMINAL, Job, JobStatus, Tenant, utcnow
from video_studio.longform import (
    DECISION_DOC_REL,
    DEFAULT_LONGFORM_TEMPLATE,
    LongformNotFoundError,
    LongformPlanRestrictionError,
    LongformValidationError,
    check_longform_quota,
    list_longform_templates_for_tenant,
    plan_longform_policy,
    resolve_any_template,
    validate_template_and_plan_for_longform,
)
from video_studio.longform_pilot import ChapterBrief, LongformPilotBrief
from video_studio.observability import audit
from video_studio.pilot import BriefSource
from video_studio.script_text import (
    LONGFORM_MAX_SCRIPT_CHARS,
    LONGFORM_MAX_SENTENCES,
    validate_script,
)
from video_studio.storage import job_dir
from video_studio.usage import LONGFORM_JOB_KIND, RESERVED_RENDER_MS, admit, current_usage, plan_for
from video_studio.worker import enqueue

router = APIRouter(prefix="/v1/longform", tags=["longform"])

ALLOWED_LONGFORM_ARTIFACTS: frozenset[str] = frozenset(
    {
        "output.mp4",
        "captions.srt",
        "captions.vtt",
        "timeline.json",
        "metadata.json",
        "verify.json",
        "verification.json",
        "package.json",
    }
)
ARTIFACT_CONTENT_TYPES: dict[str, str] = {
    "output.mp4": "video/mp4",
    "captions.srt": "application/x-subrip",
    "captions.vtt": "text/vtt",
    "timeline.json": "application/json",
    "metadata.json": "application/json",
    "verify.json": "application/json",
    "verification.json": "application/json",
    "package.json": "application/json",
}


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LongformValidateIn(_StrictModel):
    template: str = Field(default=DEFAULT_LONGFORM_TEMPLATE, min_length=1, max_length=96)
    orientation: str | None = Field(default="16:9", max_length=24)
    target_duration_s: int | None = Field(default=None, ge=1, le=7200)
    chapters: list[ChapterBrief] | None = Field(default=None, min_length=3, max_length=20)
    script: str | None = Field(default=None, max_length=LONGFORM_MAX_SCRIPT_CHARS)


class LongformJobCreateIn(_StrictModel):
    topic: str = Field(min_length=3, max_length=500)
    template: str = Field(default=DEFAULT_LONGFORM_TEMPLATE, min_length=1, max_length=96)
    orientation: str | None = Field(default="16:9", max_length=24)
    target_duration_s: int | None = Field(default=None, ge=1, le=7200)
    min_duration_s: int | None = Field(default=None, ge=30, le=3600)
    fps: Literal[24, 25, 30, 60] = 30
    script: str | None = Field(default=None, max_length=LONGFORM_MAX_SCRIPT_CHARS)
    chapters: list[ChapterBrief] | None = Field(default=None, min_length=3, max_length=20)
    series: str = Field(default="longform-episode", min_length=1, max_length=64)
    sources: list[BriefSource] = Field(default_factory=list, max_length=30)
    no_sources_reason: str = Field(default="original long-form production", max_length=500)
    voice: str | None = Field(default=None, max_length=128)
    speed: float | None = Field(default=None, ge=0.7, le=1.3)
    visuals: Literal["ai", "stock"] | None = None
    transition: str = Field(default="auto", max_length=64)
    effects: bool = True

    @model_validator(mode="after")
    def _check_inputs(self) -> LongformJobCreateIn:
        if self.chapters is not None and self.script is not None:
            raise ValueError("pass either chapters or script, not both")
        if self.script is not None:
            validate_script(
                self.script,
                max_chars=LONGFORM_MAX_SCRIPT_CHARS,
                max_sentences=LONGFORM_MAX_SENTENCES,
            )
        if self.min_duration_s is not None and self.target_duration_s is not None:
            if self.min_duration_s > self.target_duration_s:
                raise ValueError("min_duration_s must be <= target_duration_s")
        return self


def _request_fingerprint(body: LongformJobCreateIn) -> str:
    payload = body.model_dump(mode="json")
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _owned_longform_job(db: DbSession, tenant_id: uuid.UUID, job_id: uuid.UUID) -> Job:
    job = db.execute(
        select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id, Job.kind == LONGFORM_JOB_KIND)
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "long-form job not found")
    return job


def _longform_job_out(job: Job) -> dict[str, Any]:
    base = _out(job).model_dump(mode="json")
    lf = (job.options or {}).get("longform") or {}
    base["orientation"] = lf.get("orientation", "landscape")
    base["aspect_ratio"] = lf.get("aspect_ratio", "16:9")
    base["canvas"] = lf.get("canvas", [1920, 1080])
    base["mode"] = lf.get("mode", "pipeline")
    base["effective_max_duration_s"] = lf.get("effective_max_duration_s")
    base["target_duration_s"] = lf.get("target_duration_s")
    base["decision_ref"] = DECISION_DOC_REL
    return base


def _safe_artifact_path(tenant_id: uuid.UUID, job_id: uuid.UUID, filename: str) -> Any:
    if filename not in ALLOWED_LONGFORM_ARTIFACTS or "/" in filename or "\\" in filename or "\x00" in filename:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    root = job_dir(get_settings().data_dir, tenant_id, job_id)
    if not root.is_dir() or root.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    resolved_root = root.resolve()
    cand = root / filename
    if cand.is_symlink():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    try:
        resolved = cand.resolve()
    except OSError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found") from exc
    if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    return resolved


@router.get("/policy")
def get_longform_policy(tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Return this tenant plan's long-form 16:9 entitlement, duration limits, and current quota usage."""
    tenant = db.get_one(Tenant, tenant_id)
    plan = plan_for(tenant, get_settings())
    usage = current_usage(db, tenant, utcnow(), include_reserved=True)
    return plan_longform_policy(plan, usage=usage)


@router.get("/templates")
def get_longform_templates(tenant_id: TenantId, db: DbSession) -> list[dict[str, Any]]:
    """List built-in 16:9 long-form templates plus this tenant's custom 16:9/long-form templates."""
    tenant = db.get_one(Tenant, tenant_id)
    settings = get_settings()
    plan = plan_for(tenant, settings)
    return list_longform_templates_for_tenant(tenant_id, plan, settings=settings)


@router.post("/validate")
def validate_longform(body: LongformValidateIn, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Dry-run validate a long-form 16:9 request against template declarations and plan limits/quotas."""
    settings = get_settings()
    tenant = db.get_one(Tenant, tenant_id)
    plan = plan_for(tenant, settings)
    now = utcnow()
    usage = current_usage(db, tenant, now, include_reserved=True)

    errors: list[str] = []
    if body.script is not None:
        try:
            validate_script(
                body.script,
                max_chars=LONGFORM_MAX_SCRIPT_CHARS,
                max_sentences=LONGFORM_MAX_SENTENCES,
            )
        except ValueError as exc:
            errors.append(str(exc))

    try:
        tpl, origin = resolve_any_template(tenant_id, body.template, settings=settings)
    except LongformNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LongformValidationError as exc:
        return {
            "valid": False,
            "allowed": False,
            "template": body.template,
            "orientation": body.orientation,
            "aspect_ratio": None,
            "canvas": None,
            "effective_max_duration_s": None,
            "estimated_duration_s": body.target_duration_s,
            "quota": check_longform_quota(
                plan, usage, now, requested_s=body.target_duration_s or 0, anchor_day=tenant.created_at.day
            ),
            "decision_ref": DECISION_DOC_REL,
            "errors": [str(exc), *errors],
        }

    req_dur = body.target_duration_s
    if req_dur is None and body.chapters:
        ch_sum = sum(int(round(ch.target_duration_s or 45.0)) for ch in body.chapters)
        req_dur = max(30, ch_sum)

    plan_restricted = False
    outcome = None
    try:
        outcome = validate_template_and_plan_for_longform(
            tpl,
            plan,
            origin=origin,
            requested_orientation=body.orientation,
            requested_duration_s=req_dur,
            require_longform_template=True,
        )
    except LongformPlanRestrictionError as exc:
        plan_restricted = True
        errors.append(str(exc))
    except LongformValidationError as exc:
        errors.append(str(exc))

    est_s = outcome.estimated_duration_s if outcome is not None else (req_dur or 0)
    quota = check_longform_quota(plan, usage, now, requested_s=est_s, anchor_day=tenant.created_at.day)
    if not quota["allowed"] and quota["reason"]:
        errors.append(str(quota["reason"]))

    return {
        "valid": not errors,
        "allowed": (not errors) and (not plan_restricted) and bool(quota["allowed"]),
        "template": tpl.id,
        "template_origin": origin,
        "orientation": outcome.orientation if outcome is not None else tpl.orientation,
        "aspect_ratio": tpl.aspect_ratio,
        "canvas": list(tpl.canvas),
        "effective_max_duration_s": outcome.effective_max_duration_s if outcome is not None else None,
        "estimated_duration_s": est_s,
        "quota": quota,
        "decision_ref": DECISION_DOC_REL,
        "errors": errors,
    }


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
def create_longform_job(
    body: LongformJobCreateIn,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=128)] = None,
) -> dict[str, Any]:
    """Queue a 16:9 long-form video job under template declarations and plan duration/quota limits."""
    settings = get_settings()
    req_fp = _request_fingerprint(body)

    if idempotency_key is not None:
        existing = db.execute(
            select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            stored_fp = (existing.options or {}).get("_longform_fingerprint")
            if existing.kind != LONGFORM_JOB_KIND or stored_fp != req_fp:
                raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different request")
            return _longform_job_out(existing)

    try:
        tpl, origin = resolve_any_template(tenant_id, body.template, settings=settings)
    except LongformNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LongformValidationError as exc:
        raise _unprocessable("template", str(exc)) from exc

    tenant = db.get_one(Tenant, tenant_id)
    plan = plan_for(tenant, settings)

    req_dur = body.target_duration_s
    if req_dur is None and body.chapters:
        ch_sum = sum(int(round(ch.target_duration_s or 45.0)) for ch in body.chapters)
        req_dur = max(30, ch_sum)

    try:
        outcome = validate_template_and_plan_for_longform(
            tpl,
            plan,
            origin=origin,
            requested_orientation=body.orientation,
            requested_duration_s=req_dur,
            require_longform_template=True,
        )
    except LongformPlanRestrictionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except LongformValidationError as exc:
        raise _unprocessable("template", str(exc)) from exc

    mode: Literal["chapters", "pipeline"] = "chapters" if body.chapters is not None else "pipeline"
    brief_dict: dict[str, Any] | None = None
    if mode == "chapters":
        assert body.chapters is not None
        max_s = min(outcome.effective_max_duration_s, req_dur or outcome.effective_max_duration_s)
        min_s = body.min_duration_s if body.min_duration_s is not None else min(180, max_s)
        if min_s > max_s:
            raise _unprocessable("min_duration_s", f"min_duration_s ({min_s}s) exceeds max duration ({max_s}s)")
        try:
            brief = LongformPilotBrief(
                series=body.series,
                title=body.topic[:100],
                chapters=body.chapters,
                sources=body.sources,
                no_sources_reason=body.no_sources_reason if not body.sources else "",
                call_to_action=0,
                aspect_ratio="16:9",
                min_duration_s=min_s,
                max_duration_s=max_s,
            )
        except Exception as exc:
            raise _unprocessable("chapters", str(exc)) from exc
        brief_dict = brief.model_dump(mode="json")

    reserved_ms = outcome.estimated_duration_s * 1000
    decision = admit(db, tenant_id, utcnow(), requested_ms=reserved_ms)
    if not decision.allowed:
        db.rollback()
        audit("longform.rejected_quota", reason=decision.reason)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            decision.reason,
            headers={"Retry-After": str(decision.retry_after_s or 60)},
        )

    options: dict[str, Any] = {
        "longform": {
            "mode": mode,
            "orientation": outcome.orientation,
            "aspect_ratio": outcome.aspect_ratio,
            "canvas": list(outcome.canvas),
            "template_origin": origin,
            "effective_max_duration_s": outcome.effective_max_duration_s,
            "target_duration_s": outcome.estimated_duration_s,
            "fps": body.fps,
            "decision_ref": DECISION_DOC_REL,
            **({"brief": brief_dict} if brief_dict is not None else {}),
        },
        "_longform_template": tpl.model_dump(mode="json"),
        "_longform_fingerprint": req_fp,
        RESERVED_RENDER_MS: reserved_ms,
    }
    if body.script is not None:
        options["script"] = body.script
    if body.voice is not None:
        options["voice"] = body.voice
    if body.speed is not None:
        options["speed"] = body.speed
    if body.visuals is not None:
        options["visuals"] = body.visuals
    if body.transition != "auto":
        options["transition"] = body.transition
    if not body.effects:
        options["effects"] = False

    job = Job(
        tenant_id=tenant_id,
        kind=LONGFORM_JOB_KIND,
        topic=body.topic,
        template=tpl.id,
        idempotency_key=idempotency_key,
        options=options,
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
        job.status, job.error, job.finished_at = JobStatus.FAILED, "could not enqueue job", utcnow()
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from exc

    db.refresh(job)
    audit("longform.job_created", job_id=str(job.id), template=tpl.id, mode=mode)
    return _longform_job_out(job)


@router.get("/jobs")
def list_longform_jobs(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    job_status: Annotated[JobStatus | None, Query(alias="status")] = None,
) -> list[dict[str, Any]]:
    """List this tenant's long-form 16:9 jobs, newest first."""
    q = select(Job).where(Job.tenant_id == tenant_id, Job.kind == LONGFORM_JOB_KIND)
    if job_status is not None:
        q = q.where(Job.status == job_status)
    rows = db.execute(q.order_by(Job.created_at.desc()).limit(limit)).scalars().all()
    return [_longform_job_out(j) for j in rows]


@router.get("/jobs/{job_id}")
def get_longform_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Fetch one tenant-owned long-form 16:9 job (404 cross-tenant)."""
    job = _owned_longform_job(db, tenant_id, job_id)
    return _longform_job_out(job)


@router.post("/jobs/{job_id}/cancel")
def cancel_longform_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Cancel a queued or running tenant-owned long-form 16:9 job (404 cross-tenant)."""
    job = db.execute(
        select(Job).where(Job.id == job_id, Job.tenant_id == tenant_id, Job.kind == LONGFORM_JOB_KIND).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "long-form job not found")
    if job.status in TERMINAL:
        return _longform_job_out(job)
    job.cancel_requested = True
    if job.status == JobStatus.QUEUED:
        job.status = JobStatus.CANCELLED
        job.finished_at = utcnow()
        job.detail = "cancelled"
    db.commit()
    db.refresh(job)
    audit("longform.job_cancelled", job_id=str(job.id))
    return _longform_job_out(job)


@router.get("/jobs/{job_id}/verify")
def get_longform_verify(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Read verify.json for a succeeded tenant-owned long-form job (404 cross-tenant/missing, 409 unfinished)."""
    job = _owned_longform_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"long-form job is {job.status.value}, not succeeded")
    verify_path = _safe_artifact_path(tenant_id, job_id, "verify.json")
    try:
        data = json.loads(verify_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "corrupt verify.json") from exc
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "corrupt verify.json")
    return data


@router.get("/jobs/{job_id}/files/{filename}")
def download_longform_artifact(
    job_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download a verified output artifact from a succeeded tenant-owned long-form job."""
    job = _owned_longform_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"long-form job is {job.status.value}, not succeeded")
    resolved = _safe_artifact_path(tenant_id, job_id, filename)
    media_type = ARTIFACT_CONTENT_TYPES.get(filename, "application/octet-stream")
    return FileResponse(resolved, media_type=media_type, filename=filename)
