"""Tenant-scoped researched script runs table (VS-15-004).

Revision ID: researched_scripts_01
Revises: train12_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "researched_scripts_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "researched_script_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("topic", sa.String(500), nullable=False),
        sa.Column("domain", sa.String(24), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("outline", sa.JSON(), nullable=True),
        sa.Column("fact_sheet", sa.JSON(), nullable=False),
        sa.Column("script", sa.JSON(), nullable=True),
        sa.Column("verification", sa.JSON(), nullable=False),
        sa.Column("rubric_score", sa.Float(), nullable=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_researched_script_runs"),
    )
    op.create_index("ix_researched_script_runs_tenant_created", "researched_script_runs", ["tenant_id", "created_at"])
    op.create_index("ix_researched_script_runs_tenant_status", "researched_script_runs", ["tenant_id", "status"])
    op.create_index("ix_researched_script_runs_job_id", "researched_script_runs", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_researched_script_runs_job_id", table_name="researched_script_runs")
    op.drop_index("ix_researched_script_runs_tenant_status", table_name="researched_script_runs")
    op.drop_index("ix_researched_script_runs_tenant_created", table_name="researched_script_runs")
    op.drop_table("researched_script_runs")
