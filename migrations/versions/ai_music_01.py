"""Tenant-scoped commercial-licensed AI music tracks (VS-10-007).

Revision ID: ai_music_01
Revises: social_publish_merge_01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "ai_music_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "music_tracks",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("model_id", sa.String(120), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("upstream_model", sa.String(200), nullable=False),
        sa.Column("mood", sa.String(32), nullable=False, server_default="upbeat"),
        sa.Column("genre", sa.String(32), nullable=False, server_default="electronic"),
        sa.Column("bpm", sa.Integer(), nullable=False),
        sa.Column("seed", sa.BigInteger(), nullable=False),
        sa.Column("instrumental", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("sample_rate", sa.Integer(), nullable=False),
        sa.Column("channels", sa.Integer(), nullable=False),
        sa.Column("audio_codec", sa.String(32), nullable=False),
        sa.Column("content_type", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("object_key", sa.String(512), nullable=False),
        sa.Column("commercial_use_permitted", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("license_id", sa.String(120), nullable=False),
        sa.Column("license_summary", sa.Text(), nullable=False),
        sa.Column("provenance", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("reservation_id", sa.Uuid(), nullable=True),
        sa.Column("media_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_sha256", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_music_tracks_tenant_idem"),
    )
    op.create_index("ix_music_tracks_tenant_created", "music_tracks", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_music_tracks_tenant_created", table_name="music_tracks")
    op.drop_table("music_tracks")
