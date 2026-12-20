"""Multi-speaker podcast/dialogue and AI news scripts (VS-10-011).

Revision ID: dialogue_scripts_01
Revises: social_publish_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "dialogue_scripts_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dialogue_scripts",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False, server_default="dialogue"),
        sa.Column("topic", sa.String(500), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("speakers", sa.JSON(), nullable=False),
        sa.Column("turns", sa.JSON(), nullable=False),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("provider", sa.String(32), nullable=False, server_default="custom"),
        sa.Column("render_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_dialogue_scripts_job_id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_dialogue_scripts_tenant_created", "dialogue_scripts", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_dialogue_scripts_tenant_created", table_name="dialogue_scripts")
    op.drop_table("dialogue_scripts")
