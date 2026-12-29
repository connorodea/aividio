"""Agentic Director HTTP API (`/v1/director/runs`).

Routes (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  POST /v1/director/runs                       Start an Agentic Director production run
  GET  /v1/director/runs                       List this tenant's director runs
  GET  /v1/director/runs/{run_id}              Inspect run status, task list, budget & artifacts
  GET  /v1/director/runs/{run_id}/events       Live event log (?after=0) or SSE stream (?stream=true)
  GET  /v1/director/runs/{run_id}/log          Full production log (factcheck, critiques, costs, not_verified)
  POST /v1/director/runs/{run_id}/approve      Record human approval / rejection / revision request
  GET  /v1/director/runs/{run_id}/files/{name} Download verified publish-kit artifact
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from video_studio import spend
from video_studio.agentic_director.engine import (
    AgenticDirectorEngine,
    RealPersonVisualPolicyError,
    TopicGateError,
)
from video_studio.agentic_director.models import (
    LONGFORM_MAX_S,
    SHORTS_MAX_S,
    DirectorFormat,
    DirectorRunSpec,
)
from video_studio.agentic_director.motion_sandbox import MotionSandboxError
from video_studio.agentic_director.providers import (
    ColabAccessError,
    CommercialLicenseError,
    VoicePolicyError,
)
from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import ChannelProfile, DirectorRun, DirectorRunEvent, Tenant, utcnow
from video_studio.observability import audit
from video_studio.providers.budget import CostBudget

router = APIRouter()

ALLOWED_DOWNLOAD_FILES: frozenset[str] = frozenset(
    {
        "output.mp4",
        "thumbnail.jpg",
        "captions_en.srt",
        "metadata.json",
        "youtube_metadata.md",
        "SOURCES.md",
        "overview.jpg",
        "production_log.json",
    }
)


class DirectorRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief: str = Field(min_length=8, max_length=4000)
    format: DirectorFormat = "16:9"
    duration_s: int = Field(default=300, ge=6, le=LONGFORM_MAX_S)
    channel_id: uuid.UUID | None = None
    style: str | None = Field(default=None, max_length=120)
    style_profile: dict[str, Any] = Field(default_factory=dict)
    benchmark_profile: dict[str, Any] = Field(default_factory=dict)
    budget_usd: float | None = Field(default=None, gt=0, le=500.0)
    model: str | None = Field(default=None, max_length=160)
    providers: list[str] = Field(default_factory=lambda: ["fal", "higgsfield", "gemini"])
    voice_model: str = Field(default="fal-ai/gemini-tts:gemini-2.5-pro-tts", max_length=160)
    voice_id: str = Field(default="Charon", max_length=80)
    music_mode: Literal["auto", "fal", "cc0", "off"] = "auto"
    knowledge_cutoff: str = Field(default="2026-06-01", max_length=20)
    research_confirmed: bool = False
    max_review_passes: int = Field(default=3, ge=1, le=5)
    allow_colab: bool = False
    offline_fixture: bool = False


class DirectorRunOut(BaseModel):
    id: uuid.UUID
    brief: str
    format: DirectorFormat
    target_duration_s: int
    channel_id: uuid.UUID | None
    model: str
    budget_usd: float
    spent_usd: float
    status: str
    stage: str | None
    progress: float
    task_list: list[dict[str, Any]]
    style_frame: dict[str, Any]
    artifact_manifest: dict[str, Any]
    approval_note: str | None
    approved_at: datetime | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime


class DirectorEventOut(BaseModel):
    id: int
    run_id: uuid.UUID
    event_type: str
    stage: str | None
    payload: dict[str, Any]
    created_at: datetime


class DirectorApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject", "revise"] = "approve"
    note: str = Field(default="", max_length=2000)
    revision_instructions: str | None = Field(default=None, max_length=4000)


def _plan_director_cap(settings: Settings, plan_name: str) -> float:
    caps = {
        "free": settings.agentic_director_max_usd_free,
        "creator": settings.agentic_director_max_usd_creator,
        "pro": settings.agentic_director_max_usd_pro,
        "business": settings.agentic_director_max_usd_business,
        "self_hosted": settings.agentic_director_max_usd_business,
    }
    return float(caps.get(plan_name, settings.agentic_director_max_usd_free))


def _serialize_run(row: DirectorRun) -> DirectorRunOut:
    # Return basename-only artifact keys (never leak internal server paths)
    public_manifest = {
        name: f"/v1/director/runs/{row.id}/files/{name}" for name in sorted((row.artifact_manifest or {}).keys())
    }
    return DirectorRunOut(
        id=row.id,
        brief=row.brief,
        format=row.format,  # type: ignore[arg-type]
        target_duration_s=row.target_duration_s,
        channel_id=row.channel_id,
        model=row.model,
        budget_usd=row.budget_usd,
        spent_usd=row.spent_usd,
        status=row.status,
        stage=row.stage,
        progress=row.progress,
        task_list=list(row.task_list or []),
        style_frame=dict(row.style_frame or {}),
        artifact_manifest=public_manifest,
        approval_note=row.approval_note,
        approved_at=row.approved_at,
        error=row.error,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        updated_at=row.updated_at,
    )


def _get_owned_run(db: DbSession, tenant_id: uuid.UUID, run_id: uuid.UUID) -> DirectorRun:
    row = db.execute(
        select(DirectorRun).where(DirectorRun.id == run_id, DirectorRun.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "director run not found")
    return row


def _build_engine(settings: Settings) -> AgenticDirectorEngine:
    return AgenticDirectorEngine(settings=settings)


@router.post("/v1/director/runs", response_model=DirectorRunOut, status_code=status.HTTP_201_CREATED)
async def create_director_run(
    body: DirectorRunCreate,
    tenant_id: TenantId,
    db: DbSession,
) -> DirectorRunOut:
    """Create and execute an Agentic Director production run, pausing at the human approval gate."""
    settings = get_settings()
    if body.voice_model.strip().lower().partition(":")[0] in ("fish", "fish_audio"):
        from video_studio.providers.base import ProviderError
        from video_studio.providers.fish_audio_tts import approved_fish_voice

        try:
            approved_fish_voice(settings, None if body.voice_id == "fish-default" else body.voice_id, tenant_id)
        except ProviderError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    tenant = db.get(Tenant, tenant_id)
    plan_name = tenant.plan if tenant is not None else "free"

    # Format duration limits (VS-15-003 long-form 16:9 up to 12 min; 9:16 shorts up to 90 s)
    if body.format == "9:16" and body.duration_s > SHORTS_MAX_S:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"9:16 shorts duration_s must be <= {SHORTS_MAX_S}s (got {body.duration_s}s)",
        )
    if body.format == "16:9" and body.duration_s > LONGFORM_MAX_S:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"16:9 long-form duration_s must be <= {LONGFORM_MAX_S}s (got {body.duration_s}s)",
        )

    # Owner-only Colab GPU check at admission
    if body.allow_colab or any(p.strip().lower() == "colab" for p in body.providers):
        allowed_owners = {str(x) for x in settings.colab_owner_tenant_ids}
        if not settings.colab_enabled or (allowed_owners and str(tenant_id) not in allowed_owners):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Colab GPU compute is restricted to owner/internal tenants with VS_COLAB_ENABLED=true.",
            )

    # Plan entitlements & quotas enforcement (VS-10-002): 402 with upgrade link
    from video_studio.billing import (
        active_credit_balance,
        check_ai_credit_entitlement,
        raise_upgrade_required,
        recommended_upgrade_plan,
    )
    from video_studio.usage import admit, current_usage, plan_for

    plan_obj = plan_for(tenant, settings)
    if body.duration_s > plan_obj.max_video_seconds:
        needed_plan = recommended_upgrade_plan(plan_obj.name, required_video_seconds=body.duration_s)
        raise_upgrade_required(
            settings,
            code="plan_upgrade_required",
            message=(
                f"requested duration {body.duration_s}s exceeds plan '{plan_obj.name}' limit of "
                f"{plan_obj.max_video_seconds}s; upgrade to '{needed_plan}'"
            ),
            plan=plan_obj.name,
            required_plan=needed_plan,
            details={
                "requested_seconds": body.duration_s,
                "max_video_seconds": plan_obj.max_video_seconds,
            },
        )

    now_ts = utcnow()
    admission = admit(db, tenant_id, now_ts, requested_ms=body.duration_s * 1000)
    if not admission.allowed:
        db.rollback()
        if admission.reason == "concurrency limit reached":
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                admission.reason,
                headers={"Retry-After": str(admission.retry_after_s or 30)},
            )
        usage_now = current_usage(db, tenant, now_ts, include_reserved=True)
        topup_now = active_credit_balance(db, tenant_id, now=now_ts)
        next_plan = recommended_upgrade_plan(plan_obj.name)
        raise_upgrade_required(
            settings,
            code="render_quota_exceeded",
            message=(
                f"monthly render quota exceeded on plan '{plan_obj.name}'; "
                f"upgrade to '{next_plan}' or purchase a top-up pack"
            ),
            plan=plan_obj.name,
            required_plan=next_plan,
            details={
                "render_seconds_used": usage_now.render_seconds_used,
                "render_seconds_limit": plan_obj.monthly_render_seconds + topup_now["bonus_render_seconds"],
                "topup_bonus_seconds": topup_now["bonus_render_seconds"],
                "requested_seconds": body.duration_s,
            },
        )

    # Plan spend cap enforcement
    plan_cap = _plan_director_cap(settings, plan_name)
    requested_budget = float(body.budget_usd) if body.budget_usd is not None else plan_cap
    if requested_budget > plan_cap:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"requested budget ${requested_budget:.2f} exceeds plan '{plan_name}' director cap of ${plan_cap:.2f}",
        )
    if not body.offline_fixture:
        check_ai_credit_entitlement(
            db,
            settings,
            tenant_id,
            operation="director_run",
            requested_usd=requested_budget,
            now=now_ts,
            rollback_on_deny=True,
        )
    spend.require_spend_capacity(
        db,
        settings,
        tenant_id,
        requested_usd=requested_budget,
        operation="director_run",
    )

    # Optional channel profile ownership check (404 for another tenant's channel)
    style_profile = dict(body.style_profile or {})
    if body.style:
        style_profile.setdefault("name", body.style)
    if body.channel_id is not None:
        channel = db.execute(
            select(ChannelProfile).where(ChannelProfile.id == body.channel_id, ChannelProfile.tenant_id == tenant_id)
        ).scalar_one_or_none()
        if channel is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
        style_profile.setdefault("channel_slug", channel.slug)

    chosen_model = (body.model or settings.agentic_director_model or "anthropic/claude-opus-5.5").strip()
    run_id = uuid.uuid4()
    out_dir = Path(settings.data_dir) / "director_runs" / str(tenant_id) / str(run_id)

    row = DirectorRun(
        id=run_id,
        tenant_id=tenant_id,
        brief=body.brief,
        format=body.format,
        target_duration_s=body.duration_s,
        channel_id=body.channel_id,
        style_profile=style_profile,
        benchmark_profile=dict(body.benchmark_profile or {}),
        model=chosen_model,
        budget_usd=requested_budget,
        spent_usd=0.0,
        status="running",
        stage="plan",
        progress=0.05,
        task_list=[],
        style_frame={},
        production_log={},
        output_dir=str(out_dir),
        artifact_manifest={},
        started_at=utcnow(),
    )
    db.add(row)
    db.commit()

    recorded_events: list[tuple[str, str | None, dict[str, Any]]] = []

    def _collect_event(event_type: str, stage: str | None, payload: dict[str, Any]) -> None:
        recorded_events.append((event_type, stage, payload))

    spec = DirectorRunSpec(
        brief=body.brief,
        format=body.format,
        target_duration_s=body.duration_s,
        channel_id=str(body.channel_id) if body.channel_id else None,
        style_profile=style_profile,
        benchmark_profile=dict(body.benchmark_profile or {}),
        budget_usd=requested_budget,
        model=chosen_model,
        repair_model=settings.agentic_director_repair_model or "anthropic/claude-sonnet-5.5",
        vision_model=settings.agentic_director_vision_model or chosen_model,
        provider_preferences=list(body.providers),
        voice_model=body.voice_model,
        voice_id=body.voice_id,
        music_mode=body.music_mode,
        knowledge_cutoff=body.knowledge_cutoff,
        max_review_passes=min(body.max_review_passes, settings.agentic_director_max_review_passes),
        offline_fixture=body.offline_fixture or (not settings.openrouter_api_key.strip()),
        allow_colab=body.allow_colab,
        tenant_id=str(tenant_id),
    )

    engine = _build_engine(settings)
    budget_ledger = CostBudget(
        max_usd=requested_budget,
        tenant_id=tenant_id,
        tenant_max_usd=settings.provider_tenant_monthly_budget_usd,
        deployment_max_usd=settings.provider_monthly_budget_usd,
        provider="director",
    )

    try:
        result = await run_in_threadpool(
            engine.run,
            spec,
            output_dir=out_dir,
            run_id=str(run_id),
            budget=budget_ledger,
            emit_event=_collect_event,
            research_confirmed=body.research_confirmed,
        )
    except TopicGateError as exc:
        row.status = "failed"
        row.stage = "topic_gate"
        row.error = str(exc)
        row.production_log = {"topic_gate": exc.result.to_dict()}
        row.finished_at = utcnow()
        row.updated_at = utcnow()
        for etype, stg, pl in recorded_events:
            db.add(DirectorRunEvent(run_id=run_id, tenant_id=tenant_id, event_type=etype, stage=stg, payload=pl))
        db.commit()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except (VoicePolicyError, RealPersonVisualPolicyError, MotionSandboxError, CommercialLicenseError) as exc:
        row.status = "failed"
        row.error = str(exc)
        row.finished_at = utcnow()
        row.updated_at = utcnow()
        db.commit()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ColabAccessError as exc:
        row.status = "failed"
        row.error = str(exc)
        row.finished_at = utcnow()
        row.updated_at = utcnow()
        db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except Exception as exc:
        row.status = "failed"
        row.error = str(exc)[:500]
        row.finished_at = utcnow()
        row.updated_at = utcnow()
        for etype, stg, pl in recorded_events:
            db.add(DirectorRunEvent(run_id=run_id, tenant_id=tenant_id, event_type=etype, stage=stg, payload=pl))
        db.commit()
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "director run failed") from exc

    row.status = result.status
    row.stage = result.stage
    row.progress = result.progress
    row.task_list = result.task_list
    row.style_frame = result.style_frame
    row.production_log = result.production_log
    row.artifact_manifest = result.artifact_manifest
    row.spent_usd = result.spent_usd
    row.updated_at = utcnow()
    for etype, stg, pl in recorded_events:
        db.add(DirectorRunEvent(run_id=run_id, tenant_id=tenant_id, event_type=etype, stage=stg, payload=pl))
    db.commit()
    db.refresh(row)
    audit(
        "director.run.created", tenant_id=str(tenant_id), run_id=str(run_id), status=row.status, spent_usd=row.spent_usd
    )
    return _serialize_run(row)


@router.get("/v1/director/runs", response_model=list[DirectorRunOut])
def list_director_runs(
    tenant_id: TenantId,
    db: DbSession,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[DirectorRunOut]:
    stmt = select(DirectorRun).where(DirectorRun.tenant_id == tenant_id)
    if status_filter:
        stmt = stmt.where(DirectorRun.status == status_filter)
    stmt = stmt.order_by(DirectorRun.created_at.desc()).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return [_serialize_run(r) for r in rows]


@router.get("/v1/director/runs/{run_id}", response_model=DirectorRunOut)
def get_director_run(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DirectorRunOut:
    return _serialize_run(_get_owned_run(db, tenant_id, run_id))


@router.get("/v1/director/runs/{run_id}/events")
def get_director_run_events(
    run_id: uuid.UUID,
    request: Request,
    tenant_id: TenantId,
    db: DbSession,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    stream: bool = False,
) -> Any:
    """Return live events as JSON array (default) or SSE (`?stream=true` or Accept: text/event-stream)."""
    _get_owned_run(db, tenant_id, run_id)
    rows = (
        db.execute(
            select(DirectorRunEvent)
            .where(
                DirectorRunEvent.run_id == run_id, DirectorRunEvent.tenant_id == tenant_id, DirectorRunEvent.id > after
            )
            .order_by(DirectorRunEvent.id.asc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    items = [
        DirectorEventOut(
            id=r.id,
            run_id=r.run_id,
            event_type=r.event_type,
            stage=r.stage,
            payload=dict(r.payload or {}),
            created_at=r.created_at,
        ).model_dump(mode="json")
        for r in rows
    ]
    accept = (request.headers.get("accept") or "").lower()
    if stream or "text/event-stream" in accept:

        def _sse() -> Any:
            for item in items:
                yield f"id: {item['id']}\nevent: {item['event_type']}\ndata: {json.dumps(item)}\n\n"

        return StreamingResponse(_sse(), media_type="text/event-stream")
    return items


@router.get("/v1/director/runs/{run_id}/log")
def get_director_run_log(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    """Return the complete structured production log (factcheck, critiques, decisions, cost log, not_verified)."""
    row = _get_owned_run(db, tenant_id, run_id)
    log_data = dict(row.production_log or {})
    log_data.setdefault("run_id", str(row.id))
    log_data.setdefault("status", row.status)
    log_data.setdefault("budget_usd", row.budget_usd)
    log_data.setdefault("spent_usd", row.spent_usd)
    return log_data


@router.post("/v1/director/runs/{run_id}/approve", response_model=DirectorRunOut)
def approve_director_run(
    run_id: uuid.UUID,
    body: DirectorApproveIn,
    tenant_id: TenantId,
    db: DbSession,
) -> DirectorRunOut:
    """Record a human approval, rejection, or revision decision. Never publishes automatically."""
    row = _get_owned_run(db, tenant_id, run_id)
    if row.status != "awaiting_approval":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"director run is in status {row.status!r}; approval requires status 'awaiting_approval'",
        )

    now = utcnow()
    if body.decision == "approve":
        row.status = "approved"
        row.stage = "approved"
        row.progress = 1.0
        row.approved_at = now
        row.finished_at = now
    elif body.decision == "reject":
        row.status = "rejected"
        row.stage = "rejected"
        row.finished_at = now
    else:
        row.status = "queued"
        row.stage = "revision_requested"

    row.approval_note = body.note or body.revision_instructions or ""
    row.updated_at = now

    # Mark approval task done and record decision in production_log
    tasks = list(row.task_list or [])
    for task in tasks:
        if task.get("phase") == "approval":
            task["status"] = "done" if body.decision == "approve" else "failed"
            task["notes"] = f"{body.decision}: {row.approval_note}"
            task["finished_at"] = now.isoformat()
    row.task_list = tasks

    prod_log = dict(row.production_log or {})
    decisions = list(prod_log.get("decisions") or [])
    decisions.append(
        {
            "stage": "approval",
            "decision": body.decision,
            "note": row.approval_note,
            "revision_instructions": body.revision_instructions,
            "at": now.isoformat(),
        }
    )
    prod_log["decisions"] = decisions
    row.production_log = prod_log

    db.add(
        DirectorRunEvent(
            run_id=row.id,
            tenant_id=tenant_id,
            event_type=f"director.{body.decision}",
            stage=row.stage,
            payload={"decision": body.decision, "note": row.approval_note},
        )
    )
    db.commit()
    db.refresh(row)
    audit("director.run.decision", tenant_id=str(tenant_id), run_id=str(row.id), decision=body.decision)
    return _serialize_run(row)


@router.get("/v1/director/runs/{run_id}/files/{filename}")
def download_director_run_file(
    run_id: uuid.UUID,
    filename: str,
    tenant_id: TenantId,
    db: DbSession,
) -> FileResponse:
    """Download one allowlisted artifact from a tenant-owned director run."""
    if filename not in ALLOWED_DOWNLOAD_FILES or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    row = _get_owned_run(db, tenant_id, run_id)
    manifest = dict(row.artifact_manifest or {})
    raw_path = manifest.get(filename)
    if not raw_path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    base = Path(row.output_dir or "").resolve()
    target = Path(raw_path).resolve()
    if not str(target).startswith(str(base)) or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
    return FileResponse(target, filename=filename)
