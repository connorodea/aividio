"""Merge render_templates_merge_01 and social_publish_01 migration heads.

Revision ID: social_publish_merge_01
Revises: render_templates_merge_01, social_publish_01
"""

revision = "social_publish_merge_01"
down_revision = ("render_templates_merge_01", "social_publish_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
