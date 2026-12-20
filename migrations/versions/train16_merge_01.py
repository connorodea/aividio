"""Merge train-16 branch heads into a single Alembic head.

Revision ID: train16_merge_01
Revises: train15_merge_01, ai_music_01, link_imports_01, storyboards_01, clip_sourcing_01, style_from_url_01, channel_studio_01
"""

revision = "train16_merge_01"
down_revision = (
    "train15_merge_01",
    "ai_music_01",
    "link_imports_01",
    "storyboards_01",
    "clip_sourcing_01",
    "style_from_url_01",
    "channel_studio_01",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
