"""Add billing_credit_ledger table for idempotent credit top-up packs (VS-10-002).

Revision ID: billing_plans_v2_01
Revises: train17_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "billing_plans_v2_01"
down_revision = "train17_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "billing_credit_ledger",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(24), nullable=False, server_default="polar"),
        sa.Column("external_order_id", sa.String(255), nullable=False),
        sa.Column("entry_type", sa.String(24), nullable=False, server_default="topup_grant"),
        sa.Column("pack_id", sa.String(32), nullable=False),
        sa.Column("product_id", sa.String(255), nullable=True),
        sa.Column("credits_delta", sa.Integer(), nullable=False),
        sa.Column("ai_allowance_micros", sa.BigInteger(), nullable=False),
        sa.Column("bonus_render_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("webhook_event_id", sa.Text(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "external_order_id",
            "entry_type",
            name="uq_billing_credit_ledger_provider_order_type",
        ),
    )
    op.create_index("ix_billing_credit_ledger_tenant_created", "billing_credit_ledger", ["tenant_id", "created_at"])
    op.create_index("ix_billing_credit_ledger_tenant_expires", "billing_credit_ledger", ["tenant_id", "expires_at"])


def downgrade() -> None:
    op.drop_index("ix_billing_credit_ledger_tenant_expires", table_name="billing_credit_ledger")
    op.drop_index("ix_billing_credit_ledger_tenant_created", table_name="billing_credit_ledger")
    op.drop_table("billing_credit_ledger")
