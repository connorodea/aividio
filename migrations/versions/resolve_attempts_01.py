"""Add tenant-scoped Resolve mutation attempt records.

Revision ID: resolve_attempts_01
Revises: 0025
"""

import sqlalchemy as sa
from alembic import op

revision = "resolve_attempts_01"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "resolve_mutation_attempts",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.String(128), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("timeline_id", sa.String(128), nullable=True),
        sa.Column("recovery_intent", sa.JSON(), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "status IN ('dispatched', 'applied', 'unknown')", name=op.f("ck_resolve_mutation_attempts_status")
        ),
        sa.CheckConstraint(
            "(status = 'applied' AND timeline_id IS NOT NULL) OR "
            "(status IN ('dispatched', 'unknown') AND timeline_id IS NULL)",
            name=op.f("ck_resolve_mutation_attempts_timeline_status"),
        ),
        sa.CheckConstraint("length(fingerprint) = 64", name=op.f("ck_resolve_mutation_attempts_fingerprint_length")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], ondelete="CASCADE", name=op.f("fk_resolve_mutation_attempts_tenant_id")
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], ondelete="SET NULL", name=op.f("fk_resolve_mutation_attempts_job_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resolve_mutation_attempts")),
        sa.UniqueConstraint("tenant_id", "operation_id", name="uq_resolve_attempt_tenant_operation"),
    )


def downgrade() -> None:
    op.drop_table("resolve_mutation_attempts")
