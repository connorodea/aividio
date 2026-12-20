"""Add tenant-scoped visual_style_presets table (VS-08-012).

Revision ID: visual_styles_01
Revises: render_templates_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "visual_styles_01"
down_revision = "render_templates_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "visual_style_presets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.String(500), nullable=False, server_default=""),
        sa.Column("prompt_suffix", sa.String(500), nullable=False),
        sa.Column("negative_prompt", sa.String(500), nullable=True),
        sa.Column("default_quality_tier", sa.String(16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_visual_style_presets_tenant_slug"),
    )
    op.create_index("ix_visual_style_presets_tenant_id", "visual_style_presets", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_visual_style_presets_tenant_id", table_name="visual_style_presets")
    op.drop_table("visual_style_presets")
