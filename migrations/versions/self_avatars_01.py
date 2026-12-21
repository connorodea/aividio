"""Custom avatar of yourself: self_avatars and self_avatar_renders tables (VS-10-005).

Revision ID: self_avatars_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "self_avatars_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "self_avatars",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500), nullable=False, server_default=""),
        sa.Column("account_holder_name", sa.String(120), nullable=False),
        sa.Column("source_video_path", sa.String(500), nullable=False),
        sa.Column("source_video_sha256", sa.String(64), nullable=False),
        sa.Column("source_video_duration_ms", sa.Integer(), nullable=False),
        sa.Column("source_video_width", sa.Integer(), nullable=False),
        sa.Column("source_video_height", sa.Integer(), nullable=False),
        sa.Column("portrait_path", sa.String(500), nullable=False),
        sa.Column("portrait_sha256", sa.String(64), nullable=False),
        sa.Column("consent_recording_path", sa.String(500), nullable=False),
        sa.Column("consent_recording_sha256", sa.String(64), nullable=False),
        sa.Column("consent_recording_duration_ms", sa.Integer(), nullable=False),
        sa.Column("consent_method", sa.String(32), nullable=False),
        sa.Column("consent_attestation", sa.JSON(), nullable=False),
        sa.Column("default_voice", sa.String(80), nullable=False, server_default="af_bella"),
        sa.Column("voice_consent_attestation", sa.String(500), nullable=True),
        sa.Column("style_preset", sa.String(32), nullable=False, server_default="studio_clean"),
        sa.Column(
            "watermark_text",
            sa.String(80),
            nullable=False,
            server_default="AI-GENERATED SELF-AVATAR",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_self_avatars_tenant_created", "self_avatars", ["tenant_id", "created_at"])

    op.create_table(
        "self_avatar_renders",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("avatar_id", sa.Uuid(), sa.ForeignKey("self_avatars.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("script", sa.Text(), nullable=False),
        sa.Column("voice", sa.String(80), nullable=False, server_default="af_bella"),
        sa.Column("voice_consent_attestation", sa.String(500), nullable=True),
        sa.Column("speed", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("lipsync_provider", sa.String(32), nullable=False, server_default="native_self_lipsync"),
        sa.Column("lipsync_license", sa.String(120), nullable=False, server_default="Apache-2.0"),
        sa.Column("width", sa.Integer(), nullable=False, server_default="1080"),
        sa.Column("height", sa.Integer(), nullable=False, server_default="1920"),
        sa.Column("fps", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("background_color", sa.String(16), nullable=False, server_default="#111827"),
        sa.Column("caption_style", sa.String(32), nullable=False, server_default="clean"),
        sa.Column(
            "watermark_text",
            sa.String(80),
            nullable=False,
            server_default="AI-GENERATED SELF-AVATAR",
        ),
        sa.Column("status", sa.String(24), nullable=False, server_default="succeeded"),
        sa.Column("output_path", sa.String(500), nullable=True),
        sa.Column("output_sha256", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("disclosure", sa.JSON(), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_self_avatar_renders_tenant_created", "self_avatar_renders", ["tenant_id", "created_at"])
    op.create_index("ix_self_avatar_renders_avatar_created", "self_avatar_renders", ["avatar_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_self_avatar_renders_avatar_created", table_name="self_avatar_renders")
    op.drop_index("ix_self_avatar_renders_tenant_created", table_name="self_avatar_renders")
    op.drop_table("self_avatar_renders")
    op.drop_index("ix_self_avatars_tenant_created", table_name="self_avatars")
    op.drop_table("self_avatars")
