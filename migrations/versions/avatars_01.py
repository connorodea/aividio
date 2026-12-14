"""Talking AI avatar presenters, avatar scenes, and commercial lip-sync provider connections (VS-10-004).

Revision ID: avatars_01
Revises: train11_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "avatars_01"
down_revision = "train11_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "custom_avatars",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500), nullable=False, server_default=""),
        sa.Column("image_path", sa.String(500), nullable=False),
        sa.Column("image_sha256", sa.String(64), nullable=False),
        sa.Column("license_attestation", sa.String(500), nullable=False),
        sa.Column("consent_attestation", sa.JSON(), nullable=False),
        sa.Column("voice_id", sa.String(80), nullable=True),
        sa.Column("voice_consent_attestation", sa.String(500), nullable=True),
        sa.Column("style_preset", sa.String(32), nullable=False, server_default="studio_neutral"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_custom_avatars_tenant_created", "custom_avatars", ["tenant_id", "created_at"])

    op.create_table(
        "avatar_scenes",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("avatar_id", sa.String(80), nullable=False),
        sa.Column("avatar_kind", sa.String(16), nullable=False, server_default="stock"),
        sa.Column("scene_type", sa.String(16), nullable=False, server_default="avatar"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("script", sa.Text(), nullable=False),
        sa.Column("voice", sa.String(80), nullable=False, server_default="af_bella"),
        sa.Column("voice_consent_attestation", sa.String(500), nullable=True),
        sa.Column("speed", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("lipsync_provider", sa.String(32), nullable=False, server_default="native_lipsync"),
        sa.Column("lipsync_license", sa.String(120), nullable=False, server_default="Apache-2.0"),
        sa.Column("width", sa.Integer(), nullable=False, server_default="1080"),
        sa.Column("height", sa.Integer(), nullable=False, server_default="1920"),
        sa.Column("fps", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("background_color", sa.String(16), nullable=False, server_default="#111827"),
        sa.Column("caption_style", sa.String(32), nullable=False, server_default="clean"),
        sa.Column("watermark_text", sa.String(80), nullable=False, server_default="AI-GENERATED PRESENTER"),
        sa.Column("status", sa.String(24), nullable=False, server_default="draft"),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_avatar_scenes_job_id"),
            nullable=True,
        ),
        sa.Column("output_path", sa.String(500), nullable=True),
        sa.Column("output_sha256", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("disclosure", sa.JSON(), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_avatar_scenes_tenant_created", "avatar_scenes", ["tenant_id", "created_at"])

    op.create_table(
        "avatar_provider_connections",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("base_url", sa.String(500), nullable=False),
        sa.Column("api_key_sealed", sa.Text(), nullable=True),
        sa.Column("license_name", sa.String(120), nullable=False),
        sa.Column("approved_for_live_calls", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("cost_per_minute_usd", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "provider", name="uq_avatar_provider_conn_tenant_provider"),
    )
    op.create_index("ix_avatar_provider_conn_tenant", "avatar_provider_connections", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_avatar_provider_conn_tenant", table_name="avatar_provider_connections")
    op.drop_table("avatar_provider_connections")
    op.drop_index("ix_avatar_scenes_tenant_created", table_name="avatar_scenes")
    op.drop_table("avatar_scenes")
    op.drop_index("ix_custom_avatars_tenant_created", table_name="custom_avatars")
    op.drop_table("custom_avatars")
