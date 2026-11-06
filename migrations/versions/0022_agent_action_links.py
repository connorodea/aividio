"""agent: link each action to its tool call and the job it started

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_actions", sa.Column("tool_use_id", sa.String(200), nullable=True))
    op.add_column(
        "agent_actions",
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_agent_actions_job_id")),
    )
    op.create_index("ix_agent_actions_job_id", "agent_actions", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_actions_job_id", table_name="agent_actions")
    op.drop_constraint("fk_agent_actions_job_id", "agent_actions", type_="foreignkey")
    op.drop_column("agent_actions", "job_id")
    op.drop_column("agent_actions", "tool_use_id")
