"""Add tenant-scoped render_templates and render_template_batches tables.

Revision ID: render_templates_01
Revises: signup_paywall_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "render_templates_01"
down_revision = "signup_paywall_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "render_templates",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("spec_template", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("variables", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "name", name="uq_render_templates_tenant_name"),
    )
    op.create_index("ix_render_templates_tenant_id", "render_templates", ["tenant_id"])

    op.create_table(
        "render_template_batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "template_id",
            sa.Uuid(),
            sa.ForeignKey("render_templates.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("row_results", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_rt_batches_tenant_idem"),
    )
    op.create_index("ix_render_template_batches_tenant_id", "render_template_batches", ["tenant_id"])
    op.create_index("ix_render_template_batches_template_id", "render_template_batches", ["template_id"])


def downgrade() -> None:
    op.drop_index("ix_render_template_batches_template_id", table_name="render_template_batches")
    op.drop_index("ix_render_template_batches_tenant_id", table_name="render_template_batches")
    op.drop_table("render_template_batches")
    op.drop_index("ix_render_templates_tenant_id", table_name="render_templates")
    op.drop_table("render_templates")
