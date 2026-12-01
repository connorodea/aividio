"""Bind project editing conversations to one Studio project.

Revision ID: studio_agent_project_scope_01
Revises: studio_edit_undo_run_01
"""

import sqlalchemy as sa
from alembic import op

revision = "studio_agent_project_scope_01"
down_revision = "studio_edit_undo_run_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_conversations", sa.Column("project_id", sa.Uuid(), nullable=True))
    op.execute("""
        CREATE FUNCTION keep_agent_project_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'The project scope of an agent conversation is immutable';
        END
        $$;
        CREATE TRIGGER immutable_agent_project_scope BEFORE UPDATE OF project_id ON agent_conversations
        FOR EACH ROW WHEN (NEW.project_id IS DISTINCT FROM OLD.project_id)
        EXECUTE FUNCTION keep_agent_project_scope()
    """)
    op.create_index("ix_agent_conversations_project_id", "agent_conversations", ["project_id"])


def downgrade() -> None:
    # Removing the binding would silently turn every surviving project chat into a workspace-wide chat.
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM agent_conversations WHERE project_id IS NOT NULL)")):
        raise RuntimeError("Downgrade would remove the access boundary of existing project conversations.")
    op.drop_index("ix_agent_conversations_project_id", table_name="agent_conversations")
    op.execute("DROP TRIGGER immutable_agent_project_scope ON agent_conversations")
    op.execute("DROP FUNCTION keep_agent_project_scope()")
    op.drop_column("agent_conversations", "project_id")
