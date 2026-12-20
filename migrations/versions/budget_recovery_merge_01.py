"""Merge budget_recovery_01 with release train 2 migration head.

Revision ID: budget_recovery_merge_01
Revises: fish_webhook_events_merge_01, budget_recovery_01
"""

revision = "budget_recovery_merge_01"
down_revision = ("fish_webhook_events_merge_01", "budget_recovery_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
