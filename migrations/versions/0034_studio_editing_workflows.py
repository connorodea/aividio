"""Recorded editing workflow artifacts and tenant-scoped review previews.

Revision ID: 0034
Revises: 0033
"""

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_editing_workflows",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("studio_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("stages", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", name="uq_studio_editing_workflow_project"),
    )
    op.create_index("ix_studio_editing_workflows_tenant_id", "studio_editing_workflows", ["tenant_id"])
    op.create_table(
        "studio_editing_previews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workflow_id", sa.Uuid(), sa.ForeignKey("studio_editing_workflows.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage_hash", sa.String(64), nullable=False),
        sa.Column("name", sa.String(24), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workflow_id", "stage_hash", "name", name="uq_studio_editing_preview_stage_name"),
    )


def downgrade() -> None:
    op.drop_table("studio_editing_previews")
    op.drop_index("ix_studio_editing_workflows_tenant_id", table_name="studio_editing_workflows")
    op.drop_table("studio_editing_workflows")
