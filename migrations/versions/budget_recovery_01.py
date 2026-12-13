"""Extend agent_ledger with persistent provider budget reservations, request IDs, and idempotency keys.

Revision ID: budget_recovery_01
Revises: studio_named_compositions_01
"""

import sqlalchemy as sa
from alembic import op

revision = "budget_recovery_01"
down_revision = "studio_named_compositions_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("agent_ledger") as batch_op:
        batch_op.add_column(sa.Column("job_id", sa.Uuid(), nullable=True))
        batch_op.add_column(
            sa.Column("entry_kind", sa.String(24), nullable=False, server_default="agent"),
        )
        batch_op.add_column(sa.Column("provider", sa.String(48), nullable=True))
        batch_op.add_column(sa.Column("operation", sa.String(128), nullable=True))
        batch_op.add_column(sa.Column("idempotency_key", sa.String(160), nullable=True))
        batch_op.add_column(sa.Column("input_hash", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("provider_request_id", sa.String(160), nullable=True))
        batch_op.add_column(sa.Column("provider_meta", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"))
        batch_op.add_column(sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key(
            "fk_agent_ledger_job_id",
            "jobs",
            ["job_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_index("ix_agent_ledger_job", "agent_ledger", ["job_id", "created_at"])
    op.create_index(
        "ix_agent_ledger_tenant_kind_created",
        "agent_ledger",
        ["tenant_id", "entry_kind", "created_at"],
    )
    op.create_index(
        "uq_agent_ledger_tenant_idempotency",
        "agent_ledger",
        ["tenant_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_agent_ledger_tenant_idempotency", table_name="agent_ledger")
    op.drop_index("ix_agent_ledger_tenant_kind_created", table_name="agent_ledger")
    op.drop_index("ix_agent_ledger_job", table_name="agent_ledger")

    with op.batch_alter_table("agent_ledger") as batch_op:
        batch_op.drop_constraint("fk_agent_ledger_job_id", type_="foreignkey")
        batch_op.drop_column("updated_at")
        batch_op.drop_column("attempts")
        batch_op.drop_column("provider_meta")
        batch_op.drop_column("provider_request_id")
        batch_op.drop_column("input_hash")
        batch_op.drop_column("idempotency_key")
        batch_op.drop_column("operation")
        batch_op.drop_column("provider")
        batch_op.drop_column("entry_kind")
        batch_op.drop_column("job_id")
