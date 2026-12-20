"""Merge train11_merge_01, dialogue_scripts_01, motion_scenes_01, and youtube_intel_key_01 heads.

Revision ID: train12_merge_01
Revises: train11_merge_01, dialogue_scripts_01, motion_scenes_01, youtube_intel_key_01
"""

revision = "train12_merge_01"
down_revision = (
    "train11_merge_01",
    "dialogue_scripts_01",
    "motion_scenes_01",
    "youtube_intel_key_01",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
