"""Persist Fish Audio webhook event ids so replayed deliveries are rejected across workers and restarts."""

import sqlalchemy as sa
from alembic import op

revision = "fish_webhook_events_01"
down_revision = "studio_named_compositions_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fish_webhook_events",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("fish_webhook_events")
