"""Persist named script cuts independently of the editable default project cut."""

import sqlalchemy as sa
from alembic import op

revision = "studio_named_compositions_01"
down_revision = "studio_agent_batch_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "studio_named_compositions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("studio_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("graph", sa.JSON(), nullable=False),
        sa.Column("transcript", sa.JSON()),
        sa.UniqueConstraint("project_id", "name", name="uq_studio_named_composition_name"),
    )


def downgrade():
    op.drop_table("studio_named_compositions")
