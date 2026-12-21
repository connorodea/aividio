"""Merge fish_webhook_events_01 with release train 1 migration head.

Revision ID: fish_webhook_events_merge_01
Revises: merge_train1_job_events_01, fish_webhook_events_01
"""

revision = "fish_webhook_events_merge_01"
down_revision = ("merge_train1_job_events_01", "fish_webhook_events_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
