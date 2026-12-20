"""Link public editing jobs to their exact native conversation turn."""

import sqlalchemy as sa
from alembic import op

revision = "studio_public_agent_job_01"
down_revision = "studio_agent_project_scope_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("agent_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_jobs_agent_run", "jobs", "agent_runs", ["agent_run_id"], ["id"], ondelete="SET NULL")
    op.create_unique_constraint("uq_jobs_agent_run", "jobs", ["agent_run_id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM jobs WHERE agent_run_id IS NOT NULL)")):
        raise RuntimeError("Downgrade would remove links between public jobs and their native editing runs.")
    op.drop_constraint("uq_jobs_agent_run", "jobs", type_="unique")
    op.drop_constraint("fk_jobs_agent_run", "jobs", type_="foreignkey")
    op.drop_column("jobs", "agent_run_id")
