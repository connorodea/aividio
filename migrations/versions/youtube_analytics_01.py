"""Job-linked YouTube Analytics v2 ingestion table (VS-12-007).

Revision ID: youtube_analytics_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "youtube_analytics_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "youtube_video_analytics",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_video_id", sa.String(128), nullable=False),
        sa.Column("publication_id", sa.Uuid(), sa.ForeignKey("publications.id", ondelete="SET NULL"), nullable=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("video_format", sa.String(16), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("views", sa.Integer(), nullable=False),
        sa.Column("watch_time_minutes", sa.Float(), nullable=False),
        sa.Column("avg_view_duration_seconds", sa.Float(), nullable=False),
        sa.Column("avg_view_percentage", sa.Float(), nullable=True),
        sa.Column("subscribers_gained", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("subscribers_lost", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("likes", sa.Integer(), nullable=True),
        sa.Column("comments", sa.Integer(), nullable=True),
        sa.Column("shares", sa.Integer(), nullable=True),
        sa.Column("impressions", sa.Integer(), nullable=True),
        sa.Column("impressions_ctr", sa.Float(), nullable=True),
        sa.Column("retention_curve", sa.JSON(), nullable=True),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("metric_definitions", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_youtube_video_analytics"),
        sa.UniqueConstraint(
            "tenant_id",
            "external_video_id",
            "period_start",
            "period_end",
            name="uq_yt_video_analytics_tenant_video_period",
        ),
        sa.CheckConstraint(
            "video_format IN ('short', 'long_form')",
            name="ck_youtube_video_analytics_video_format_valid",
        ),
        sa.CheckConstraint(
            "period_start <= period_end",
            name="ck_youtube_video_analytics_period_order",
        ),
        sa.CheckConstraint(
            "views >= 0",
            name="ck_youtube_video_analytics_views_nonneg",
        ),
        sa.CheckConstraint(
            "watch_time_minutes >= 0",
            name="ck_youtube_video_analytics_watch_time_nonneg",
        ),
        sa.CheckConstraint(
            "avg_view_duration_seconds >= 0",
            name="ck_youtube_video_analytics_avg_view_duration_nonneg",
        ),
        sa.CheckConstraint(
            "subscribers_gained >= 0",
            name="ck_youtube_video_analytics_subscribers_gained_nonneg",
        ),
        sa.CheckConstraint(
            "subscribers_lost >= 0",
            name="ck_youtube_video_analytics_subscribers_lost_nonneg",
        ),
        sa.CheckConstraint(
            "impressions IS NULL OR impressions >= 0",
            name="ck_youtube_video_analytics_impressions_nonneg",
        ),
        sa.CheckConstraint(
            "impressions_ctr IS NULL OR "
            "(video_format = 'long_form' AND impressions > 0 AND impressions_ctr >= 0.0 AND impressions_ctr <= 100.0)",
            name="ck_youtube_video_analytics_no_fake_ctr",
        ),
    )
    op.create_index("ix_youtube_video_analytics_tenant_id", "youtube_video_analytics", ["tenant_id"])
    op.create_index("ix_youtube_video_analytics_publication_id", "youtube_video_analytics", ["publication_id"])
    op.create_index("ix_youtube_video_analytics_job_id", "youtube_video_analytics", ["job_id"])
    op.create_index(
        "ix_youtube_video_analytics_channel_profile_id",
        "youtube_video_analytics",
        ["channel_profile_id"],
    )
    op.create_index("ix_yt_video_analytics_tenant_job", "youtube_video_analytics", ["tenant_id", "job_id"])
    op.create_index("ix_yt_video_analytics_tenant_format", "youtube_video_analytics", ["tenant_id", "video_format"])
    op.create_index("ix_yt_video_analytics_tenant_pub", "youtube_video_analytics", ["tenant_id", "publication_id"])


def downgrade() -> None:
    op.drop_index("ix_yt_video_analytics_tenant_pub", table_name="youtube_video_analytics")
    op.drop_index("ix_yt_video_analytics_tenant_format", table_name="youtube_video_analytics")
    op.drop_index("ix_yt_video_analytics_tenant_job", table_name="youtube_video_analytics")
    op.drop_index("ix_youtube_video_analytics_channel_profile_id", table_name="youtube_video_analytics")
    op.drop_index("ix_youtube_video_analytics_job_id", table_name="youtube_video_analytics")
    op.drop_index("ix_youtube_video_analytics_publication_id", table_name="youtube_video_analytics")
    op.drop_index("ix_youtube_video_analytics_tenant_id", table_name="youtube_video_analytics")
    op.drop_table("youtube_video_analytics")
