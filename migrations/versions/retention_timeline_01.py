"""Retention at timeline events tables: format specs, snapshots, and mapped points (VS-15-011).

Revision ID: retention_timeline_01
Revises: youtube_analytics_01
"""

import sqlalchemy as sa
from alembic import op

revision = "retention_timeline_01"
down_revision = "youtube_analytics_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retention_format_specs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("format_key", sa.String(64), nullable=False),
        sa.Column("hook_window_s", sa.Float(), nullable=False),
        sa.Column("opening_segment_window_s", sa.Float(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("spec_metadata", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_retention_format_specs"),
        sa.UniqueConstraint("tenant_id", "format_key", name="uq_retention_format_specs_tenant_key"),
        sa.CheckConstraint("hook_window_s > 0", name="ck_retention_format_specs_hook_window_positive"),
        sa.CheckConstraint(
            "opening_segment_window_s IS NULL OR opening_segment_window_s >= hook_window_s",
            name="ck_retention_format_specs_opening_window_ge_hook",
        ),
    )
    op.create_index("ix_retention_format_specs_tenant_id", "retention_format_specs", ["tenant_id"])

    op.create_table(
        "retention_timeline_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_video_id", sa.String(128), nullable=False),
        sa.Column("publication_id", sa.Uuid(), sa.ForeignKey("publications.id", ondelete="SET NULL"), nullable=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "youtube_analytics_record_id",
            sa.Uuid(),
            sa.ForeignKey("youtube_video_analytics.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("format_key", sa.String(64), nullable=False),
        sa.Column("configured_hook_window_s", sa.Float(), nullable=False),
        sa.Column("effective_hook_window_s", sa.Float(), nullable=False),
        sa.Column("opening_segment_window_s", sa.Float(), nullable=False),
        sa.Column("video_duration_ms", sa.Integer(), nullable=False),
        sa.Column("retention_status", sa.String(16), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("point_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("hook_retention_ratio", sa.Float(), nullable=True),
        sa.Column("opening_segment_retention_ratio", sa.Float(), nullable=True),
        sa.Column("format_spec", sa.JSON(), nullable=False),
        sa.Column("timeline_events", sa.JSON(), nullable=False),
        sa.Column("mapped_points", sa.JSON(), nullable=False),
        sa.Column("hook_summary", sa.JSON(), nullable=True),
        sa.Column("opening_segment_summary", sa.JSON(), nullable=True),
        sa.Column("event_summaries", sa.JSON(), nullable=False),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("metric_definitions", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_retention_timeline_snapshots"),
        sa.CheckConstraint(
            "retention_status IN ('available', 'unavailable')",
            name="ck_retention_timeline_snapshots_retention_status_valid",
        ),
        sa.CheckConstraint("video_duration_ms > 0", name="ck_retention_timeline_snapshots_video_duration_positive"),
        sa.CheckConstraint(
            "configured_hook_window_s > 0",
            name="ck_retention_timeline_snapshots_configured_hook_positive",
        ),
        sa.CheckConstraint(
            "effective_hook_window_s > 0",
            name="ck_retention_timeline_snapshots_effective_hook_positive",
        ),
        sa.CheckConstraint(
            "opening_segment_window_s > 0",
            name="ck_retention_timeline_snapshots_opening_segment_positive",
        ),
        sa.CheckConstraint("point_count >= 0", name="ck_retention_timeline_snapshots_point_count_nonneg"),
        sa.CheckConstraint(
            "(retention_status = 'unavailable' AND point_count = 0 AND "
            "hook_retention_ratio IS NULL AND opening_segment_retention_ratio IS NULL) OR "
            "(retention_status = 'available' AND point_count > 0)",
            name="ck_retention_timeline_snapshots_unavailable_never_zero",
        ),
    )
    op.create_index("ix_retention_timeline_snapshots_tenant_id", "retention_timeline_snapshots", ["tenant_id"])
    op.create_index(
        "ix_retention_timeline_snapshots_publication_id", "retention_timeline_snapshots", ["publication_id"]
    )
    op.create_index("ix_retention_timeline_snapshots_job_id", "retention_timeline_snapshots", ["job_id"])
    op.create_index(
        "ix_retention_timeline_snapshots_youtube_analytics_record_id",
        "retention_timeline_snapshots",
        ["youtube_analytics_record_id"],
    )
    op.create_index("ix_ret_tl_snap_tenant_job", "retention_timeline_snapshots", ["tenant_id", "job_id"])
    op.create_index("ix_ret_tl_snap_tenant_pub", "retention_timeline_snapshots", ["tenant_id", "publication_id"])
    op.create_index("ix_ret_tl_snap_tenant_fmt", "retention_timeline_snapshots", ["tenant_id", "format_key"])
    op.create_index(
        "ix_ret_tl_snap_tenant_yt_fmt",
        "retention_timeline_snapshots",
        ["tenant_id", "youtube_analytics_record_id", "format_key"],
    )

    op.create_table(
        "retention_timeline_points",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("retention_timeline_snapshots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("point_index", sa.Integer(), nullable=False),
        sa.Column("time_ms", sa.Integer(), nullable=False),
        sa.Column("time_s", sa.Float(), nullable=False),
        sa.Column("elapsed_ratio", sa.Float(), nullable=False),
        sa.Column("audience_watch_ratio", sa.Float(), nullable=False),
        sa.Column("relative_retention_performance", sa.Float(), nullable=True),
        sa.Column("timeline_event_id", sa.String(128), nullable=True),
        sa.Column("timeline_event_kind", sa.String(16), nullable=True),
        sa.Column("in_hook_window", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("in_opening_segment", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metric_definition", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_retention_timeline_points"),
        sa.UniqueConstraint("snapshot_id", "point_index", name="uq_ret_tl_points_snap_idx"),
        sa.CheckConstraint("point_index >= 0", name="ck_retention_timeline_points_point_index_nonneg"),
        sa.CheckConstraint("time_ms >= 0", name="ck_retention_timeline_points_time_ms_nonneg"),
        sa.CheckConstraint("time_s >= 0", name="ck_retention_timeline_points_time_s_nonneg"),
        sa.CheckConstraint(
            "elapsed_ratio >= 0.0 AND elapsed_ratio <= 1.0",
            name="ck_retention_timeline_points_elapsed_ratio_range",
        ),
        sa.CheckConstraint("audience_watch_ratio >= 0.0", name="ck_retention_timeline_points_watch_ratio_nonneg"),
        sa.CheckConstraint(
            "relative_retention_performance IS NULL OR "
            "(relative_retention_performance >= 0.0 AND relative_retention_performance <= 1.0)",
            name="ck_retention_timeline_points_rel_perf_range",
        ),
        sa.CheckConstraint(
            "timeline_event_kind IS NULL OR timeline_event_kind IN ('scene', 'shot')",
            name="ck_retention_timeline_points_event_kind_valid",
        ),
    )
    op.create_index("ix_retention_timeline_points_snapshot_id", "retention_timeline_points", ["snapshot_id"])
    op.create_index("ix_retention_timeline_points_tenant_id", "retention_timeline_points", ["tenant_id"])
    op.create_index("ix_ret_tl_points_tenant_snap", "retention_timeline_points", ["tenant_id", "snapshot_id"])
    op.create_index("ix_ret_tl_points_snap_event", "retention_timeline_points", ["snapshot_id", "timeline_event_id"])


def downgrade() -> None:
    op.drop_index("ix_ret_tl_points_snap_event", table_name="retention_timeline_points")
    op.drop_index("ix_ret_tl_points_tenant_snap", table_name="retention_timeline_points")
    op.drop_index("ix_retention_timeline_points_tenant_id", table_name="retention_timeline_points")
    op.drop_index("ix_retention_timeline_points_snapshot_id", table_name="retention_timeline_points")
    op.drop_table("retention_timeline_points")

    op.drop_index("ix_ret_tl_snap_tenant_yt_fmt", table_name="retention_timeline_snapshots")
    op.drop_index("ix_ret_tl_snap_tenant_fmt", table_name="retention_timeline_snapshots")
    op.drop_index("ix_ret_tl_snap_tenant_pub", table_name="retention_timeline_snapshots")
    op.drop_index("ix_ret_tl_snap_tenant_job", table_name="retention_timeline_snapshots")
    op.drop_index(
        "ix_retention_timeline_snapshots_youtube_analytics_record_id",
        table_name="retention_timeline_snapshots",
    )
    op.drop_index("ix_retention_timeline_snapshots_job_id", table_name="retention_timeline_snapshots")
    op.drop_index("ix_retention_timeline_snapshots_publication_id", table_name="retention_timeline_snapshots")
    op.drop_index("ix_retention_timeline_snapshots_tenant_id", table_name="retention_timeline_snapshots")
    op.drop_table("retention_timeline_snapshots")

    op.drop_index("ix_retention_format_specs_tenant_id", table_name="retention_format_specs")
    op.drop_table("retention_format_specs")
