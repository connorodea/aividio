"""Record the agent responsible for reversing an edit, with the observed starting cut."""

import sqlalchemy as sa
from alembic import op

revision = "studio_edit_undo_run_01"
down_revision = "studio_edit_agent_run_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("studio_edits", sa.Column("undone_by_agent_run_id", sa.Uuid(), nullable=True))
    op.add_column("studio_edits", sa.Column("agent_undo_before", sa.JSON(), nullable=True))
    op.create_foreign_key(
        "fk_studio_edits_undo_run",
        "studio_edits",
        "agent_runs",
        ["undone_by_agent_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_studio_edits_undone_by_agent_run_id", "studio_edits", ["undone_by_agent_run_id"])


def downgrade() -> None:
    op.drop_index("ix_studio_edits_undone_by_agent_run_id", table_name="studio_edits")
    op.drop_constraint("fk_studio_edits_undo_run", "studio_edits", type_="foreignkey")
    op.drop_column("studio_edits", "agent_undo_before")
    op.drop_column("studio_edits", "undone_by_agent_run_id")
