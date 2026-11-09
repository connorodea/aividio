"""presets (presets and brand kits)

Revision ID: 0026
Revises: resolve_attempts_01
"""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "resolve_attempts_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "presets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=op.f("fk_presets_tenant_id"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_presets")),
        sa.UniqueConstraint("tenant_id", "kind", "name", name="uq_presets_tenant_kind_name"),
    )
    op.create_index("ix_presets_tenant_id", "presets", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_presets_tenant_id", table_name="presets")
    op.drop_table("presets")
