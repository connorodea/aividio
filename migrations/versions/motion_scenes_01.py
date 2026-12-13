"""Add tenant-scoped motion_scenes table (VS-10-009).

Revision ID: motion_scenes_01
Revises: social_publish_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "motion_scenes_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "motion_scenes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("template", sa.String(48), nullable=False),
        sa.Column("spec", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_render_meta", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "name", name="uq_motion_scenes_tenant_name"),
    )
    op.create_index("ix_motion_scenes_tenant_id", "motion_scenes", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_motion_scenes_tenant_id", table_name="motion_scenes")
    op.drop_table("motion_scenes")
