"""Add director_runs and director_run_events tables for Agentic Director mode.

Revision ID: agentic_director_01
Revises: train13_merge_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "agentic_director_01"
down_revision = "train13_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "director_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("format", sa.String(length=16), server_default="16:9", nullable=False),
        sa.Column("target_duration_s", sa.Integer(), server_default="300", nullable=False),
        sa.Column("channel_id", sa.Uuid(), nullable=True),
        sa.Column("style_profile", sa.JSON(), nullable=False),
        sa.Column("benchmark_profile", sa.JSON(), nullable=False),
        sa.Column("model", sa.String(length=160), nullable=False),
        sa.Column("budget_usd", sa.Float(), server_default="10.0", nullable=False),
        sa.Column("spent_usd", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("status", sa.String(length=32), server_default="queued", nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=True),
        sa.Column("progress", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("task_list", sa.JSON(), nullable=False),
        sa.Column("style_frame", sa.JSON(), nullable=False),
        sa.Column("production_log", sa.JSON(), nullable=False),
        sa.Column("output_dir", sa.Text(), nullable=True),
        sa.Column("artifact_manifest", sa.JSON(), nullable=False),
        sa.Column("approval_note", sa.Text(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channel_profiles.id"], name="fk_director_runs_channel_id", ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_director_runs_tenant_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_director_runs"),
    )
    op.create_index("ix_director_runs_tenant_created", "director_runs", ["tenant_id", "created_at"], unique=False)
    op.create_index("ix_director_runs_tenant_status", "director_runs", ["tenant_id", "status"], unique=False)

    op.create_table(
        "director_run_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id"], ["director_runs.id"], name="fk_director_run_events_run_id", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_director_run_events_tenant_id", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_director_run_events"),
    )
    op.create_index("ix_director_run_events_run_id", "director_run_events", ["run_id", "id"], unique=False)
    op.create_index("ix_director_run_events_tenant_id", "director_run_events", ["tenant_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_director_run_events_tenant_id", table_name="director_run_events")
    op.drop_index("ix_director_run_events_run_id", table_name="director_run_events")
    op.drop_table("director_run_events")
    op.drop_index("ix_director_runs_tenant_status", table_name="director_runs")
    op.drop_index("ix_director_runs_tenant_created", table_name="director_runs")
    op.drop_table("director_runs")
