"""REST API for internet clip sourcing, fair-use guardrails, takedowns, and agent storyboard plans.

Routes (all require `TenantId` and enforce strict 404 cross-tenant isolation):
  POST   /v1/clips/sources/search          Search official APIs + fallback web video pages & rank
  POST   /v1/clips/sources/fetch           Fetch bounded clip segment & register in media library
  GET    /v1/clips/sources                 List tenant's sourced clips with provenance
  GET    /v1/clips/sources/{clip_id}       Inspect one sourced clip (404 cross-tenant)
  POST   /v1/clips/sources/takedown        Record takedown, block source, flag jobs & publications
  GET    /v1/clips/takedowns               List tenant takedown records
  GET    /v1/clips/blocked-sources         List tenant blocked sources
  POST   /v1/clips/blocked-sources         Add a blocked source (url, domain, or channel)
  DELETE /v1/clips/blocked-sources/{id}    Remove a blocked source (404 cross-tenant)
  GET    /v1/clips/policy                  Read tenant fair-use guardrail policy + recent audit
  PUT    /v1/clips/policy                  Update tenant fair-use guardrail limits (audited)
  GET    /v1/clips/policy/audit            List immutable policy change audit trail
  POST   /v1/clips/validate                Validate storyboard or RenderSpec against guardrails
  POST   /v1/clips/plans                   Agent flow: brief -> research -> clip search -> draft
  POST   /v1/clips/plans/realtime          Real-time mode: trigger draft from trend research
  GET    /v1/clips/plans                   List tenant storyboard plans
  GET    /v1/clips/plans/{plan_id}         Inspect one storyboard plan (404 cross-tenant)
  POST   /v1/clips/plans/{plan_id}/approve Human approval gate (bound to content_hash) -> render
  POST   /v1/clips/plans/{plan_id}/reject  Reject storyboard draft
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from video_studio import clip_sourcing as cs
from video_studio import clip_sourcing_guardrails as csg
from video_studio.api import DbSession, TenantId
from video_studio.clip_sourcing_models import ClipBlockedSource, ClipStoryboardPlan, ClipTakedown, SourcedClip
from video_studio.config import get_settings
from video_studio.render_spec import validate_spec_payload

router = APIRouter()


def _actor(request: Request | None, tenant_id: uuid.UUID) -> str:
    if request is not None:
        state = getattr(request, "state", None)
        api_key_id = getattr(state, "api_key_id", None)
        if api_key_id is not None:
            return f"api-key:{api_key_id}"
        user_id = getattr(state, "user_id", None)
        if user_id is not None:
            return f"user:{user_id}"
    return f"tenant:{tenant_id}"


def _raise_http(exc: cs.ClipSourcingError) -> None:
    if exc.details:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"message": str(exc), **exc.details},
        ) from exc
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------- Request Models ----------


class ClipSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=2, max_length=500)
    sources: list[str] | None = Field(default=None, max_length=16)
    web_urls: list[str] = Field(default_factory=list, max_length=10)
    cc_only: bool = False
    limit: int = Field(default=15, ge=1, le=50)
    include_blocked: bool = False


class ClipFetchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: str = Field(min_length=8, max_length=2048)
    segment_in_ms: int = Field(default=0, ge=0)
    segment_out_ms: int = Field(default=8000, gt=0)
    platform: str | None = Field(default=None, max_length=64)
    channel_owner: str | None = Field(default=None, max_length=255)
    title: str | None = Field(default=None, max_length=500)
    license_detected: str | None = Field(default=None, max_length=64)
    source_duration_ms: int | None = Field(default=None, gt=0)
    is_music_only: bool = False
    has_real_person: bool = False


class ClipTakedownRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clip_id: uuid.UUID | None = None
    source_url: str | None = Field(default=None, max_length=2048)
    domain: str | None = Field(default=None, max_length=255)
    channel_owner: str | None = Field(default=None, max_length=255)
    reason: str = Field(min_length=3, max_length=2000)
    claimant: str | None = Field(default=None, max_length=255)
    block_future: bool = True


class BlockedSourceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match_kind: Literal["url", "domain", "channel"]
    value: str = Field(min_length=2, max_length=1024)
    reason: str = Field(default="", max_length=1000)


class ClipValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    storyboard: dict[str, Any] | None = None
    render_spec: dict[str, Any] | None = None


class ClipPlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=3, max_length=500)
    brief: str = Field(min_length=3, max_length=4000)
    clip_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    search_sources: list[str] | None = Field(default=None, max_length=16)
    research_source_ids: list[str] = Field(default_factory=list, max_length=20)
    target_duration_ms: int = Field(default=30_000, ge=5000, le=600_000)


class ClipRealtimePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trend_report_id: uuid.UUID | None = None
    breaking_topic: str | None = Field(default=None, max_length=500)
    suggestion_index: int = Field(default=0, ge=0, le=50)
    clip_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    search_sources: list[str] | None = Field(default=None, max_length=16)


class ClipPlanApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_hash: str = Field(min_length=16, max_length=64)
    notes: str = Field(default="", max_length=1000)
    queue_render: bool = False


class ClipPlanRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: str = Field(default="", max_length=1000)


# ---------- Routes ----------


@router.post("/v1/clips/sources/search")
def search_sources_route(
    body: ClipSearchRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        res = cs.search_clip_sources(
            body.query,
            db=db,
            tenant_id=tenant_id,
            settings=get_settings(),
            sources=body.sources,
            web_urls=body.web_urls,
            cc_only=body.cc_only,
            limit=body.limit,
            include_blocked=body.include_blocked,
        )
    except cs.ClipSourcingError as exc:
        _raise_http(exc)
    return res.to_dict()


@router.post("/v1/clips/sources/fetch", status_code=status.HTTP_201_CREATED)
def fetch_source_route(
    body: ClipFetchRequest,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    try:
        clip = cs.fetch_clip_segment(
            db,
            tenant_id,
            source_url=body.source_url,
            segment_in_ms=body.segment_in_ms,
            segment_out_ms=body.segment_out_ms,
            platform=body.platform,
            channel_owner=body.channel_owner,
            title=body.title,
            license_detected=body.license_detected,
            source_duration_ms=body.source_duration_ms,
            is_music_only=body.is_music_only,
            has_real_person=body.has_real_person,
            attested_by=_actor(request, tenant_id),
            settings=get_settings(),
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.clip_to_dict(clip)


@router.get("/v1/clips/sources")
def list_sources_route(
    tenant_id: TenantId,
    db: DbSession,
    use_mode: Annotated[Literal["licensed", "fair_use_excerpt"] | None, Query()] = None,
    platform: Annotated[str | None, Query(max_length=64)] = None,
    include_taken_down: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    rows = cs.list_sourced_clips(
        db,
        tenant_id,
        use_mode=use_mode,
        platform=platform,
        include_taken_down=include_taken_down,
        limit=limit,
    )
    items = [cs.clip_to_dict(r) for r in rows]
    return {"clips": items, "total": len(items)}


@router.get("/v1/clips/sources/{clip_id}")
def get_source_route(
    clip_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        clip = cs.get_sourced_clip(db, tenant_id, clip_id)
    except cs.ClipSourcingError as exc:
        _raise_http(exc)
    return cs.clip_to_dict(clip)


@router.post("/v1/clips/sources/takedown", status_code=status.HTTP_201_CREATED)
def takedown_source_route(
    body: ClipTakedownRequest,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    try:
        td = cs.record_takedown(
            db,
            tenant_id,
            clip_id=body.clip_id,
            source_url=body.source_url,
            domain=body.domain,
            channel_owner=body.channel_owner,
            reason=body.reason,
            claimant=body.claimant,
            recorded_by=_actor(request, tenant_id),
            block_future=body.block_future,
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.takedown_to_dict(td)


@router.get("/v1/clips/takedowns")
def list_takedowns_route(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(ClipTakedown)
            .where(ClipTakedown.tenant_id == tenant_id)
            .order_by(ClipTakedown.created_at.desc())
            .limit(limit)
        )
    )
    return {"takedowns": [cs.takedown_to_dict(r) for r in rows], "total": len(rows)}


@router.get("/v1/clips/blocked-sources")
def list_blocked_sources_route(
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(ClipBlockedSource)
            .where(ClipBlockedSource.tenant_id == tenant_id)
            .order_by(ClipBlockedSource.created_at.desc())
        )
    )
    return {"blocked_sources": [cs.blocked_source_to_dict(r) for r in rows], "total": len(rows)}


@router.post("/v1/clips/blocked-sources", status_code=status.HTTP_201_CREATED)
def add_blocked_source_route(
    body: BlockedSourceCreateRequest,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    row = cs._upsert_blocked_source(
        db,
        tenant_id,
        match_kind=body.match_kind,
        value=body.value,
        reason=body.reason,
        created_by=_actor(request, tenant_id),
    )
    db.commit()
    return cs.blocked_source_to_dict(row)


@router.delete("/v1/clips/blocked-sources/{block_id}")
def delete_blocked_source_route(
    block_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        cs.delete_blocked_source(db, tenant_id, block_id)
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return {"deleted": True, "id": str(block_id)}


@router.get("/v1/clips/policy")
def get_policy_route(
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    policy = csg.get_tenant_policy(db, tenant_id)
    audits = csg.list_policy_audits(db, tenant_id, limit=10)
    return {
        "policy": policy.as_audit_dict(),
        "recent_audits": [
            {
                "id": str(a.id),
                "changed_by": a.changed_by,
                "reason": a.reason,
                "before": a.before_json,
                "after": a.after_json,
                "created_at": a.created_at.isoformat(),
            }
            for a in audits
        ],
    }


@router.put("/v1/clips/policy")
def update_policy_route(
    body: csg.GuardrailPolicyPatch,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    policy, audit_row = csg.update_tenant_policy(
        db,
        tenant_id,
        body,
        changed_by=_actor(request, tenant_id),
    )
    db.commit()
    return {
        "policy": policy.as_audit_dict(),
        "audit": {
            "id": str(audit_row.id),
            "changed_by": audit_row.changed_by,
            "reason": audit_row.reason,
            "before": audit_row.before_json,
            "after": audit_row.after_json,
            "created_at": audit_row.created_at.isoformat(),
        },
    }


@router.get("/v1/clips/policy/audit")
def list_policy_audit_route(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    rows = csg.list_policy_audits(db, tenant_id, limit=limit)
    return {
        "audits": [
            {
                "id": str(a.id),
                "changed_by": a.changed_by,
                "reason": a.reason,
                "before": a.before_json,
                "after": a.after_json,
                "created_at": a.created_at.isoformat(),
            }
            for a in rows
        ],
        "total": len(rows),
    }


@router.post("/v1/clips/validate")
def validate_clip_guardrails_route(
    body: ClipValidateRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    if (body.storyboard is None) == (body.render_spec is None):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "send exactly one of storyboard or render_spec",
        )
    if body.storyboard is not None:
        policy = csg.get_tenant_policy(db, tenant_id)
        blocked = csg.list_tenant_blocked_rules(db, tenant_id)
        tenant_clips = list(db.scalars(select(SourcedClip).where(SourcedClip.tenant_id == tenant_id)))
        clips_by_id = {str(c.id): csg.SourcedClipInfo.from_row(c) for c in tenant_clips}
        res = csg.validate_storyboard_clip_guardrails(
            body.storyboard,
            policy=policy,
            clips_by_id=clips_by_id,
            blocked_sources=blocked,
        )
        return res.model_dump(mode="json")

    settings = get_settings()
    spec_res = validate_spec_payload(
        body.render_spec,
        db=db,
        tenant_id=tenant_id,
        data_dir=settings.data_dir,
        check_plan=False,
    )
    return spec_res.model_dump(mode="json")


@router.post("/v1/clips/plans", status_code=status.HTTP_201_CREATED)
def create_plan_route(
    body: ClipPlanCreateRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        plan = cs.create_clip_storyboard_plan(
            db,
            tenant_id,
            topic=body.topic,
            brief=body.brief,
            clip_ids=body.clip_ids,
            search_sources=body.search_sources,
            research_source_ids=body.research_source_ids,
            target_duration_ms=body.target_duration_ms,
            settings=get_settings(),
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.plan_to_dict(plan)


@router.post("/v1/clips/plans/realtime", status_code=status.HTTP_201_CREATED)
def create_realtime_plan_route(
    body: ClipRealtimePlanRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        plan = cs.create_realtime_trend_plan(
            db,
            tenant_id,
            trend_report_id=body.trend_report_id,
            breaking_topic=body.breaking_topic,
            suggestion_index=body.suggestion_index,
            clip_ids=body.clip_ids,
            search_sources=body.search_sources,
            settings=get_settings(),
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.plan_to_dict(plan)


@router.get("/v1/clips/plans")
def list_plans_route(
    tenant_id: TenantId,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    rows = list(
        db.scalars(
            select(ClipStoryboardPlan)
            .where(ClipStoryboardPlan.tenant_id == tenant_id)
            .order_by(ClipStoryboardPlan.created_at.desc())
            .limit(limit)
        )
    )
    return {"plans": [cs.plan_to_dict(r) for r in rows], "total": len(rows)}


@router.get("/v1/clips/plans/{plan_id}")
def get_plan_route(
    plan_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    try:
        plan = cs.get_clip_plan(db, tenant_id, plan_id)
    except cs.ClipSourcingError as exc:
        _raise_http(exc)
    return cs.plan_to_dict(plan)


@router.post("/v1/clips/plans/{plan_id}/approve")
def approve_plan_route(
    plan_id: uuid.UUID,
    body: ClipPlanApproveRequest,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    try:
        plan = cs.approve_clip_plan(
            db,
            tenant_id,
            plan_id,
            content_hash=body.content_hash,
            approved_by=_actor(request, tenant_id),
            notes=body.notes,
            queue_render=body.queue_render,
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.plan_to_dict(plan)


@router.post("/v1/clips/plans/{plan_id}/reject")
def reject_plan_route(
    plan_id: uuid.UUID,
    body: ClipPlanRejectRequest,
    tenant_id: TenantId,
    db: DbSession,
    request: Request,
) -> dict[str, Any]:
    try:
        plan = cs.reject_clip_plan(
            db,
            tenant_id,
            plan_id,
            rejected_by=_actor(request, tenant_id),
            notes=body.notes,
        )
        db.commit()
    except cs.ClipSourcingError as exc:
        db.rollback()
        _raise_http(exc)
    return cs.plan_to_dict(plan)
