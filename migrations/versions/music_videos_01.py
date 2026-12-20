"""Beat-synced and ASR lyric-captioned music video projects (VS-10-010).

Revision ID: music_videos_01
Revises: social_publish_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "music_videos_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "music_videos",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("audio_source_kind", sa.String(24), nullable=False, server_default="media_library"),
        sa.Column("audio_media_id", sa.Uuid(), nullable=True),
        sa.Column("licensed_track_id", sa.String(120), nullable=True),
        sa.Column("audio_provenance", sa.JSON(), nullable=False),
        sa.Column("beat_analysis", sa.JSON(), nullable=False),
        sa.Column("beat_cuts", sa.JSON(), nullable=False),
        sa.Column("lyrics", sa.JSON(), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("render_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_music_videos_job_id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_music_videos_tenant_created", "music_videos", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_music_videos_tenant_created", table_name="music_videos")
    op.drop_table("music_videos")
