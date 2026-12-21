"""Tenant-private custom cloned/designed voices and voice changer runs (VS-10-006).

Revision ID: voice_cloning_01
Revises: train11_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "voice_cloning_01"
down_revision = "train11_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "custom_voices",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("language", sa.String(16), nullable=False, server_default="en-us"),
        sa.Column("model_id", sa.String(64), nullable=False),
        sa.Column("model_license", sa.String(64), nullable=False),
        sa.Column("commercial_use_permitted", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("voicebox_profile_id", sa.String(64), nullable=True),
        sa.Column("sample_upload_id", sa.Uuid(), nullable=True),
        sa.Column("sample_sha256", sa.String(64), nullable=True),
        sa.Column("sample_duration_ms", sa.Integer(), nullable=True),
        sa.Column("consent_recording_upload_id", sa.Uuid(), nullable=True),
        sa.Column("consent_recording_sha256", sa.String(64), nullable=True),
        sa.Column("consent_phrase_id", sa.String(64), nullable=True),
        sa.Column("consent_attestation", sa.JSON(), nullable=True),
        sa.Column("consent_attestation_sha256", sa.String(64), nullable=True),
        sa.Column("design_spec", sa.JSON(), nullable=True),
        sa.Column("watermark_id", sa.String(64), nullable=False),
        sa.Column("preview_object_key", sa.String(512), nullable=True),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_custom_voices_tenant_id", "custom_voices", ["tenant_id"])
    op.create_index("ix_custom_voices_tenant_created", "custom_voices", ["tenant_id", "created_at"])

    op.create_table(
        "voice_change_runs",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_upload_id", sa.Uuid(), nullable=False),
        sa.Column("target_voice_id", sa.String(80), nullable=False),
        sa.Column("model_id", sa.String(64), nullable=False),
        sa.Column("model_license", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("output_format", sa.String(16), nullable=False),
        sa.Column("output_object_key", sa.String(512), nullable=False),
        sa.Column("output_sha256", sa.String(64), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("watermark_id", sa.String(64), nullable=False),
        sa.Column("consent_attestation", sa.JSON(), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_voice_change_runs_tenant_id", "voice_change_runs", ["tenant_id"])
    op.create_index("ix_voice_change_runs_tenant_created", "voice_change_runs", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_voice_change_runs_tenant_created", table_name="voice_change_runs")
    op.drop_index("ix_voice_change_runs_tenant_id", table_name="voice_change_runs")
    op.drop_table("voice_change_runs")
    op.drop_index("ix_custom_voices_tenant_created", table_name="custom_voices")
    op.drop_index("ix_custom_voices_tenant_id", table_name="custom_voices")
    op.drop_table("custom_voices")
