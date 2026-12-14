"""Add clip sourcing, fair-use guardrail policies, audit trail, takedowns, blocked sources, and storyboard plans.

Revision ID: clip_sourcing_01
Revises: train12_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "clip_sourcing_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "clip_sourcing_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("max_excerpt_seconds", sa.Float(), nullable=False),
        sa.Column("max_unlicensed_ratio", sa.Float(), nullable=False),
        sa.Column("max_source_coverage_ratio", sa.Float(), nullable=False),
        sa.Column("require_commentary_overlay", sa.Boolean(), nullable=False),
        sa.Column("require_attribution_overlay", sa.Boolean(), nullable=False),
        sa.Column("block_full_length_reposts", sa.Boolean(), nullable=False),
        sa.Column("block_music_only", sa.Boolean(), nullable=False),
        sa.Column("allow_web_video_fallback", sa.Boolean(), nullable=False),
        sa.Column("human_approval_required", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_clip_sourcing_policies_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_sourcing_policies")),
        sa.UniqueConstraint("tenant_id", name="uq_clip_sourcing_policies_tenant_id"),
    )

    op.create_table(
        "clip_sourcing_policy_audits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("changed_by", sa.String(length=200), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("before_json", sa.JSON(), nullable=False),
        sa.Column("after_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_clip_sourcing_policy_audits_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_sourcing_policy_audits")),
    )
    op.create_index(
        "ix_clip_sourcing_policy_audits_tenant_created",
        "clip_sourcing_policy_audits",
        ["tenant_id", "created_at"],
    )

    op.create_table(
        "clip_takedowns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("domain", sa.String(length=255), nullable=True),
        sa.Column("channel_owner", sa.String(length=255), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("claimant", sa.String(length=255), nullable=True),
        sa.Column("recorded_by", sa.String(length=200), nullable=False),
        sa.Column("block_future", sa.Boolean(), nullable=False),
        sa.Column("removed_clip_ids", sa.JSON(), nullable=False),
        sa.Column("flagged_job_ids", sa.JSON(), nullable=False),
        sa.Column("flagged_publication_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_clip_takedowns_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_takedowns")),
    )
    op.create_index("ix_clip_takedowns_tenant_created", "clip_takedowns", ["tenant_id", "created_at"])

    op.create_table(
        "clip_blocked_sources",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("match_kind", sa.String(length=24), nullable=False),
        sa.Column("value", sa.String(length=1024), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("takedown_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["takedown_id"],
            ["clip_takedowns.id"],
            name=op.f("fk_clip_blocked_sources_takedown_id"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_clip_blocked_sources_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_blocked_sources")),
        sa.UniqueConstraint("tenant_id", "match_kind", "value", name="uq_clip_blocked_sources_tenant_kind_value"),
    )
    op.create_index("ix_clip_blocked_sources_tenant_kind", "clip_blocked_sources", ["tenant_id", "match_kind"])

    op.create_table(
        "sourced_clips",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("media_id", sa.Uuid(), nullable=False),
        sa.Column("upload_id", sa.Uuid(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column("channel_owner", sa.String(length=255), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("license_detected", sa.String(length=64), nullable=False),
        sa.Column("use_mode", sa.String(length=32), nullable=False),
        sa.Column("attribution_text", sa.String(length=300), nullable=False),
        sa.Column("segment_in_ms", sa.Integer(), nullable=False),
        sa.Column("segment_out_ms", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("source_duration_ms", sa.Integer(), nullable=True),
        sa.Column("is_music_only", sa.Boolean(), nullable=False),
        sa.Column("has_real_person", sa.Boolean(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("taken_down", sa.Boolean(), nullable=False),
        sa.Column("takedown_id", sa.Uuid(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["takedown_id"],
            ["clip_takedowns.id"],
            name=op.f("fk_sourced_clips_takedown_id"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_sourced_clips_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["upload_id"],
            ["uploads.id"],
            name=op.f("fk_sourced_clips_upload_id"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sourced_clips")),
    )
    op.create_index("ix_sourced_clips_tenant_created", "sourced_clips", ["tenant_id", "created_at"])
    op.create_index("ix_sourced_clips_tenant_media", "sourced_clips", ["tenant_id", "media_id"])
    op.create_index("ix_sourced_clips_tenant_upload", "sourced_clips", ["tenant_id", "upload_id"])

    op.create_table(
        "clip_storyboard_plans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("topic", sa.String(length=500), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("trend_report_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("research_json", sa.JSON(), nullable=False),
        sa.Column("storyboard_json", sa.JSON(), nullable=False),
        sa.Column("validation_json", sa.JSON(), nullable=False),
        sa.Column("approved_by", sa.String(length=200), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_notes", sa.Text(), nullable=False),
        sa.Column("render_job_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["render_job_id"],
            ["jobs.id"],
            name=op.f("fk_clip_storyboard_plans_render_job_id"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_clip_storyboard_plans_tenant_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_storyboard_plans")),
    )
    op.create_index("ix_clip_storyboard_plans_tenant_created", "clip_storyboard_plans", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_clip_storyboard_plans_tenant_created", table_name="clip_storyboard_plans")
    op.drop_table("clip_storyboard_plans")
    op.drop_index("ix_sourced_clips_tenant_upload", table_name="sourced_clips")
    op.drop_index("ix_sourced_clips_tenant_media", table_name="sourced_clips")
    op.drop_index("ix_sourced_clips_tenant_created", table_name="sourced_clips")
    op.drop_table("sourced_clips")
    op.drop_index("ix_clip_blocked_sources_tenant_kind", table_name="clip_blocked_sources")
    op.drop_table("clip_blocked_sources")
    op.drop_index("ix_clip_takedowns_tenant_created", table_name="clip_takedowns")
    op.drop_table("clip_takedowns")
    op.drop_index("ix_clip_sourcing_policy_audits_tenant_created", table_name="clip_sourcing_policy_audits")
    op.drop_table("clip_sourcing_policy_audits")
    op.drop_table("clip_sourcing_policies")
