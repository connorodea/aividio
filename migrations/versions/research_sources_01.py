"""Tenant-scoped general research sources table (VS-12-005).

Revision ID: research_sources_01
Revises: social_publish_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "research_sources_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_sources",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_research_sources"),
        sa.UniqueConstraint("tenant_id", "source_id", name="uq_research_sources_tenant_source_id"),
    )
    op.create_index("ix_research_sources_tenant_created", "research_sources", ["tenant_id", "created_at"])
    op.create_index("ix_research_sources_channel_profile_id", "research_sources", ["channel_profile_id"])


def downgrade() -> None:
    op.drop_index("ix_research_sources_channel_profile_id", table_name="research_sources")
    op.drop_index("ix_research_sources_tenant_created", table_name="research_sources")
    op.drop_table("research_sources")
