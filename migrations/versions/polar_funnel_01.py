"""Add Polar customer/subscription columns and provider-neutral billing webhook tables.

Revision ID: polar_funnel_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "polar_funnel_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.add_column(sa.Column("polar_customer_id", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("polar_subscription_id", sa.String(255), nullable=True))
        batch_op.create_unique_constraint("uq_tenants_polar_customer_id", ["polar_customer_id"])

    op.create_table(
        "billing_webhook_events",
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("provider", "event_id", name="pk_billing_webhook_events"),
    )

    op.create_table(
        "polar_subscriptions",
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("id", sa.String(255), nullable=False),
        sa.Column("last_event_at", sa.BigInteger(), nullable=False),
        sa.Column("terminal", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="pk_polar_subscriptions"),
    )


def downgrade() -> None:
    op.drop_table("polar_subscriptions")
    op.drop_table("billing_webhook_events")
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.drop_constraint("uq_tenants_polar_customer_id", type_="unique")
        batch_op.drop_column("polar_subscription_id")
        batch_op.drop_column("polar_customer_id")
