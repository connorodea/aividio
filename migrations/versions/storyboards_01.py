"""Storyboard / Production Timeline planning layer.

Revision ID: storyboards_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "storyboards_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storyboards",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("schema_version", sa.String(16), nullable=False, server_default="1"),
        sa.Column("status", sa.String(32), nullable=False, server_default="awaiting_approval"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("compiled_render_spec", sa.JSON(), nullable=True),
        sa.Column("approved_content_hash", sa.String(64), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.String(200), nullable=True),
        sa.Column("approval_notes", sa.Text(), nullable=True),
        sa.Column(
            "commission_id",
            sa.Uuid(),
            sa.ForeignKey("commissions.id", ondelete="SET NULL", name="fk_storyboards_commission_id"),
            nullable=True,
        ),
        sa.Column(
            "latest_render_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_storyboards_render_job_id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_storyboards_tenant_id", "storyboards", ["tenant_id"])
    op.create_index("ix_storyboards_tenant_updated", "storyboards", ["tenant_id", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_storyboards_tenant_updated", table_name="storyboards")
    op.drop_index("ix_storyboards_tenant_id", table_name="storyboards")
    op.drop_table("storyboards")
