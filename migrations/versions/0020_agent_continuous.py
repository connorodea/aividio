"""agent: continuous schedules and owner alerts

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_schedules", sa.Column("mode", sa.String(16), nullable=False, server_default="cron"))
    op.add_column("agent_schedules", sa.Column("delay_seconds", sa.Integer(), nullable=True))
    op.add_column("agent_schedules", sa.Column("max_runs", sa.Integer(), nullable=True))
    op.add_column("agent_schedules", sa.Column("runs_done", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "agent_alerts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("schedule_id", sa.Uuid(), sa.ForeignKey("agent_schedules.id", ondelete="CASCADE"), nullable=False),
        sa.Column("schedule_name", sa.String(200), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_alerts_tenant", "agent_alerts", ["tenant_id", "read_at", "created_at"])


def downgrade() -> None:
    op.drop_table("agent_alerts")
    op.drop_column("agent_schedules", "runs_done")
    op.drop_column("agent_schedules", "max_runs")
    op.drop_column("agent_schedules", "delay_seconds")
    op.drop_column("agent_schedules", "mode")
