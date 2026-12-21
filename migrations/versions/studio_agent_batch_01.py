"""Link one agent action to the creative batch it starts."""

import sqlalchemy as sa
from alembic import op

revision = "studio_agent_batch_01"
down_revision = "studio_creative_batches_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_actions", sa.Column("batch_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_agent_actions_batch_id", "agent_actions", "batches", ["batch_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_agent_actions_batch_id", "agent_actions", ["batch_id"])


def downgrade():
    op.drop_index("ix_agent_actions_batch_id", table_name="agent_actions")
    op.drop_constraint("fk_agent_actions_batch_id", "agent_actions", type_="foreignkey")
    op.drop_column("agent_actions", "batch_id")
