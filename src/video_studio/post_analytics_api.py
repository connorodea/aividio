"""REST routes for post analytics sync into A/B experiments and stats (VS-09-002).

GET  /v1/analytics/posts                             per-post views, watch time, engagement, CTR & platform rollups
GET  /v1/analytics/posts/{publication_id}            single publication post analytics + daily rows (404 cross-tenant)
POST /v1/analytics/posts/sync                        pull post analytics from YouTube/TikTok/Instagram (approval-gated)
GET  /v1/experiments/{experiment_id}/publications    linked published variants and their synced post metrics
POST /v1/experiments/{experiment_id}/publications    bind a tenant publication to an experiment variant
POST /v1/experiments/{experiment_id}/sync-analytics  pull published-variant metrics into A/B observations
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import post_analytics
from video_studio.api import DbSession, TenantId, _experiment_out, _owned_experiment
from video_studio.config import get_settings
from video_studio.db import utcnow
from video_studio.experiment_analytics_sync import (
    ExperimentSyncError,
    ExperimentSyncNotFoundError,
    PlatformMetricsAuthError,
    PlatformNotConfiguredError,
)
from video_studio.observability import audit

router = APIRouter()

PlatformFilter = Literal["youtube", "tiktok", "instagram"]


class PostAnalyticsSyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=30, ge=1, le=365)
    start_date: date | None = None
    end_date: date | None = None
    platform: PlatformFilter | None = None
    publication_id: uuid.UUID | None = None
    approve_live_pull: bool = False
    dry_run: bool = False
    partial_ok: bool = True


class ExperimentAnalyticsSyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=30, ge=1, le=365)
    start_date: date | None = None
    end_date: date | None = None
    platform: PlatformFilter | None = None
    approve_live_pull: bool = False
    dry_run: bool = False
    partial_ok: bool = True


class ExperimentPublicationBindIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    publication_id: uuid.UUID
    variant: str = Field(pattern="^[A-D]$")


def _raise_http(exc: ExperimentSyncError) -> None:
    if isinstance(exc, ExperimentSyncNotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, PlatformNotConfiguredError):
        raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, str(exc)) from exc
    if isinstance(exc, PlatformMetricsAuthError):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.get("/v1/analytics/posts")
def get_post_analytics(
    tenant_id: TenantId,
    db: DbSession,
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    platform: PlatformFilter | None = None,
) -> dict:
    """Per-post views, watch time, engagement, and honest CTR across YouTube, TikTok, and Instagram."""
    try:
        return post_analytics.summarize_tenant_post_stats(db, tenant_id, now=utcnow(), days=days, platform=platform)
    except ExperimentSyncError as exc:
        _raise_http(exc)


@router.get("/v1/analytics/posts/{publication_id}")
def get_publication_analytics(
    publication_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> dict:
    """Aggregated and daily metrics for one published post owned by the caller's tenant."""
    try:
        return post_analytics.get_publication_stats(db, tenant_id, publication_id, now=utcnow(), days=days)
    except ExperimentSyncError as exc:
        _raise_http(exc)


@router.post("/v1/analytics/posts/sync")
def sync_post_analytics(body: PostAnalyticsSyncIn, tenant_id: TenantId, db: DbSession) -> dict:
    """Pull daily metrics from YouTube/TikTok/Instagram for this tenant's published posts."""
    try:
        out = post_analytics.sync_tenant_posts(
            db,
            get_settings(),
            tenant_id,
            start_date=body.start_date,
            end_date=body.end_date,
            days=body.days,
            platform=body.platform,
            publication_id=body.publication_id,
            approve_live_pull=body.approve_live_pull,
            dry_run=body.dry_run,
            partial_ok=body.partial_ok,
        )
    except ExperimentSyncError as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit(
        "post_analytics.synced",
        dry_run=out["dry_run"],
        targeted=out["targeted_count"],
        synced=out["synced_count"],
        failed=out["failed_count"],
    )
    return out


@router.get("/v1/experiments/{experiment_id}/publications")
def list_experiment_publications(experiment_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    """List published posts linked to an experiment's variants with their synced metrics."""
    try:
        return post_analytics.list_experiment_publications(db, tenant_id, experiment_id)
    except ExperimentSyncError as exc:
        _raise_http(exc)


@router.post("/v1/experiments/{experiment_id}/publications", status_code=status.HTTP_201_CREATED)
def bind_experiment_publication(
    experiment_id: uuid.UUID,
    body: ExperimentPublicationBindIn,
    tenant_id: TenantId,
    db: DbSession,
) -> dict:
    """Bind an owned publication to one variant of an owned A/B experiment."""
    try:
        out = post_analytics.bind_experiment_publication(
            db,
            tenant_id,
            experiment_id,
            publication_id=body.publication_id,
            variant_key=body.variant,
        )
    except ExperimentSyncError as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    audit(
        "experiment.publication_bound",
        experiment_id=str(experiment_id),
        publication_id=str(body.publication_id),
        variant=body.variant,
    )
    return out


@router.post("/v1/experiments/{experiment_id}/sync-analytics")
def sync_experiment_analytics(
    experiment_id: uuid.UUID,
    body: ExperimentAnalyticsSyncIn,
    tenant_id: TenantId,
    db: DbSession,
) -> dict:
    """Pull platform analytics for an experiment's published variants into its A/B observations."""
    try:
        sync_out = post_analytics.sync_experiment_posts(
            db,
            get_settings(),
            tenant_id,
            experiment_id,
            start_date=body.start_date,
            end_date=body.end_date,
            days=body.days,
            platform=body.platform,
            approve_live_pull=body.approve_live_pull,
            dry_run=body.dry_run,
            partial_ok=body.partial_ok,
        )
    except ExperimentSyncError as exc:
        db.rollback()
        _raise_http(exc)
    db.commit()
    exp = _owned_experiment(db, tenant_id, experiment_id)
    sync_out["experiment"] = _experiment_out(db, exp)
    audit(
        "experiment.analytics_synced",
        experiment_id=str(experiment_id),
        dry_run=sync_out["dry_run"],
        synced=sync_out["synced_count"],
        failed=sync_out["failed_count"],
    )
    return sync_out
