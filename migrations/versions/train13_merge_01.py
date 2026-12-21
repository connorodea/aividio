"""Merge train12_merge_01 and music_videos_01 heads.

Revision ID: train13_merge_01
Revises: train12_merge_01, music_videos_01
"""

revision = "train13_merge_01"
down_revision = (
    "train12_merge_01",
    "music_videos_01",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
