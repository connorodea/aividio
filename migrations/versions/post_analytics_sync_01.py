"""Post analytics sync tables (VS-09-002): daily platform metrics and experiment-publication links.

Revision ID: post_analytics_sync_01
Revises: social_publish_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "post_analytics_sync_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "post_analytics_links",
        sa.Column(
            "publication_id",
            sa.Uuid(),
            sa.ForeignKey("publications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), sa.ForeignKey("experiments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("variant_key", sa.String(1), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("publication_id"),
    )
    op.create_index("ix_post_analytics_links_tenant_id", "post_analytics_links", ["tenant_id"])
    op.create_index("ix_post_analytics_links_experiment_id", "post_analytics_links", ["experiment_id"])
    op.create_index("ix_post_analytics_links_tenant_exp", "post_analytics_links", ["tenant_id", "experiment_id"])

    op.create_table(
        "post_metric_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("publication_id", sa.Uuid(), sa.ForeignKey("publications.id", ondelete="CASCADE"), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), sa.ForeignKey("experiments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("variant_key", sa.String(1), nullable=True),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("external_post_id", sa.String(128), nullable=False),
        sa.Column("metric_date", sa.Date(), nullable=False),
        sa.Column("views", sa.Integer(), nullable=False),
        sa.Column("watch_seconds", sa.Float(), nullable=False),
        sa.Column("likes", sa.Integer(), nullable=False),
        sa.Column("comments", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("shares", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("impressions", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="auto_sync"),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "publication_id",
            "metric_date",
            name="uq_post_metric_snapshots_tenant_pub_day",
        ),
    )
    op.create_index("ix_post_metric_snapshots_tenant_id", "post_metric_snapshots", ["tenant_id"])
    op.create_index("ix_post_metric_snapshots_publication_id", "post_metric_snapshots", ["publication_id"])
    op.create_index("ix_post_metric_snapshots_experiment_id", "post_metric_snapshots", ["experiment_id"])
    op.create_index("ix_post_metric_snapshots_tenant_date", "post_metric_snapshots", ["tenant_id", "metric_date"])
    op.create_index(
        "ix_post_metric_snapshots_tenant_exp",
        "post_metric_snapshots",
        ["tenant_id", "experiment_id", "variant_key"],
    )


def downgrade() -> None:
    op.drop_index("ix_post_metric_snapshots_tenant_exp", table_name="post_metric_snapshots")
    op.drop_index("ix_post_metric_snapshots_tenant_date", table_name="post_metric_snapshots")
    op.drop_index("ix_post_metric_snapshots_experiment_id", table_name="post_metric_snapshots")
    op.drop_index("ix_post_metric_snapshots_publication_id", table_name="post_metric_snapshots")
    op.drop_index("ix_post_metric_snapshots_tenant_id", table_name="post_metric_snapshots")
    op.drop_table("post_metric_snapshots")
    op.drop_index("ix_post_analytics_links_tenant_exp", table_name="post_analytics_links")
    op.drop_index("ix_post_analytics_links_experiment_id", table_name="post_analytics_links")
    op.drop_index("ix_post_analytics_links_tenant_id", table_name="post_analytics_links")
    op.drop_table("post_analytics_links")
