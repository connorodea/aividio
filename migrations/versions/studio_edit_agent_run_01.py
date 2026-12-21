"""Record the editing agent run that wrote each new Studio edit.

Revision ID: studio_edit_agent_run_01
Revises: studio_partner_handoffs_01
"""

import sqlalchemy as sa
from alembic import op

revision = "studio_edit_agent_run_01"
down_revision = "studio_partner_handoffs_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Prior edits have no proven run identity; preserve their history with a null reference.
    op.add_column("studio_edits", sa.Column("agent_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_studio_edits_agent_run", "studio_edits", "agent_runs", ["agent_run_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_studio_edits_agent_run_id", "studio_edits", ["agent_run_id"])


def downgrade() -> None:
    op.drop_index("ix_studio_edits_agent_run_id", table_name="studio_edits")
    op.drop_constraint("fk_studio_edits_agent_run", "studio_edits", type_="foreignkey")
    op.drop_column("studio_edits", "agent_run_id")
