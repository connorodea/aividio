"""Merge train14_merge_01, polar_funnel_01, researched_scripts_01, and retention_timeline_01 heads.

Revision ID: train15_merge_01
Revises: train14_merge_01, polar_funnel_01, researched_scripts_01, retention_timeline_01
"""

revision = "train15_merge_01"
down_revision = (
    "train14_merge_01",
    "polar_funnel_01",
    "researched_scripts_01",
    "retention_timeline_01",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
