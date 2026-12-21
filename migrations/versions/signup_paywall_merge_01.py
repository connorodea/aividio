"""Merge signup_paywall_01 with budget_recovery_merge_01.

Revision ID: signup_paywall_merge_01
Revises: budget_recovery_merge_01, signup_paywall_01
"""

revision = "signup_paywall_merge_01"
down_revision = ("budget_recovery_merge_01", "signup_paywall_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
