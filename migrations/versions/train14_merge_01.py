"""Merge train13_merge_01, avatars_01, voice_cloning_01, and self_avatars_01 heads.

Revision ID: train14_merge_01
Revises: train13_merge_01, avatars_01, voice_cloning_01, self_avatars_01
"""

revision = "train14_merge_01"
down_revision = (
    "train13_merge_01",
    "avatars_01",
    "voice_cloning_01",
    "self_avatars_01",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
