"""Opt-in job.stage webhooks: per-key/webhook config flags and durable stage webhook deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "job_events_webhooks_01"
down_revision = "studio_named_compositions_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("stage_webhooks", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("webhook_secrets", sa.Column("stage_events", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(
        "webhook_deliveries", sa.Column("stage_events", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_table(
        "webhook_event_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("event", sa.String(32), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_status_code", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(200), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_webhook_event_deliveries_job_id", "webhook_event_deliveries", ["job_id"])
    op.create_index("ix_webhook_event_deliveries_due", "webhook_event_deliveries", ["status", "next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_webhook_event_deliveries_due", table_name="webhook_event_deliveries")
    op.drop_index("ix_webhook_event_deliveries_job_id", table_name="webhook_event_deliveries")
    op.drop_table("webhook_event_deliveries")
    op.drop_column("webhook_deliveries", "stage_events")
    op.drop_column("webhook_secrets", "stage_events")
    op.drop_column("api_keys", "stage_webhooks")
