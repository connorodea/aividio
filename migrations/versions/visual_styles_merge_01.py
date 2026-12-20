"""Merge social_publish_merge_01 and visual_styles_01 migration heads.

Revision ID: visual_styles_merge_01
Revises: social_publish_merge_01, visual_styles_01
"""

revision = "visual_styles_merge_01"
down_revision = ("social_publish_merge_01", "visual_styles_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
