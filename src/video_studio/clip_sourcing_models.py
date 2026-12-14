"""SQLAlchemy models for internet clip sourcing, fair-use guardrails, takedowns, and storyboard plans."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from video_studio.db import Base, utcnow


class ClipSourcingPolicy(Base):
    """Per-tenant fair-use guardrail policy for sourced internet clips."""

    __tablename__ = "clip_sourcing_policies"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_clip_sourcing_policies_tenant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    max_excerpt_seconds: Mapped[float] = mapped_column(Float, default=10.0)
    max_unlicensed_ratio: Mapped[float] = mapped_column(Float, default=0.30)
    max_source_coverage_ratio: Mapped[float] = mapped_column(Float, default=0.50)
    require_commentary_overlay: Mapped[bool] = mapped_column(Boolean, default=True)
    require_attribution_overlay: Mapped[bool] = mapped_column(Boolean, default=True)
    block_full_length_reposts: Mapped[bool] = mapped_column(Boolean, default=True)
    block_music_only: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_web_video_fallback: Mapped[bool] = mapped_column(Boolean, default=True)
    human_approval_required: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ClipSourcingPolicyAudit(Base):
    """Immutable audit log of every change to a tenant's clip-sourcing guardrail policy."""

    __tablename__ = "clip_sourcing_policy_audits"
    __table_args__ = (Index("ix_clip_sourcing_policy_audits_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    changed_by: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(Text, default="")
    before_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    after_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClipTakedown(Base):
    """Per-tenant takedown record disabling a source and flagging affected renders/publications."""

    __tablename__ = "clip_takedowns"
    __table_args__ = (Index("ix_clip_takedowns_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    source_url: Mapped[str | None] = mapped_column(Text)
    domain: Mapped[str | None] = mapped_column(String(255))
    channel_owner: Mapped[str | None] = mapped_column(String(255))
    reason: Mapped[str] = mapped_column(Text)
    claimant: Mapped[str | None] = mapped_column(String(255))
    recorded_by: Mapped[str] = mapped_column(String(200))
    block_future: Mapped[bool] = mapped_column(Boolean, default=True)
    removed_clip_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    flagged_job_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    flagged_publication_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClipBlockedSource(Base):
    """Per-tenant blocked-source list (exact URL, domain, or channel/owner)."""

    __tablename__ = "clip_blocked_sources"
    __table_args__ = (
        Index("ix_clip_blocked_sources_tenant_kind", "tenant_id", "match_kind"),
        UniqueConstraint("tenant_id", "match_kind", "value", name="uq_clip_blocked_sources_tenant_kind_value"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    match_kind: Mapped[str] = mapped_column(String(24))  # "url" | "domain" | "channel"
    value: Mapped[str] = mapped_column(String(1024))
    reason: Mapped[str] = mapped_column(Text, default="")
    takedown_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("clip_takedowns.id", ondelete="SET NULL"))
    created_by: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SourcedClip(Base):
    """Tenant-scoped sourced internet clip registered in the media library with full provenance."""

    __tablename__ = "sourced_clips"
    __table_args__ = (
        Index("ix_sourced_clips_tenant_created", "tenant_id", "created_at"),
        Index("ix_sourced_clips_tenant_media", "tenant_id", "media_id"),
        Index("ix_sourced_clips_tenant_upload", "tenant_id", "upload_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    media_id: Mapped[uuid.UUID] = mapped_column()
    upload_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("uploads.id", ondelete="SET NULL"))
    source_url: Mapped[str] = mapped_column(Text)
    domain: Mapped[str] = mapped_column(String(255))
    platform: Mapped[str] = mapped_column(String(64))
    channel_owner: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(500))
    license_detected: Mapped[str] = mapped_column(String(64))
    use_mode: Mapped[str] = mapped_column(String(32))  # "licensed" | "fair_use_excerpt"
    attribution_text: Mapped[str] = mapped_column(String(300))
    segment_in_ms: Mapped[int] = mapped_column(Integer, default=0)
    segment_out_ms: Mapped[int] = mapped_column(Integer)
    duration_ms: Mapped[int] = mapped_column(Integer)
    source_duration_ms: Mapped[int | None] = mapped_column(Integer)
    is_music_only: Mapped[bool] = mapped_column(Boolean, default=False)
    has_real_person: Mapped[bool] = mapped_column(Boolean, default=False)
    sha256: Mapped[str] = mapped_column(String(64))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    provenance_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    taken_down: Mapped[bool] = mapped_column(Boolean, default=False)
    takedown_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("clip_takedowns.id", ondelete="SET NULL"))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClipStoryboardPlan(Base):
    """Agent-produced clip-sourcing storyboard draft awaiting human approval before render."""

    __tablename__ = "clip_storyboard_plans"
    __table_args__ = (Index("ix_clip_storyboard_plans_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    topic: Mapped[str] = mapped_column(String(500))
    brief: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(32), default="standard")  # "standard" | "realtime"
    trend_report_id: Mapped[uuid.UUID | None] = mapped_column()
    status: Mapped[str] = mapped_column(String(32), default="awaiting_approval")
    content_hash: Mapped[str] = mapped_column(String(64))
    research_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    storyboard_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    validation_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    approved_by: Mapped[str | None] = mapped_column(String(200))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_notes: Mapped[str] = mapped_column(Text, default="")
    render_job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
