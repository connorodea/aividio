"""Channel Studio (faceless channel factory) and owner-only Colab GPU compute tables.

Revision ID: channel_studio_01
Revises: train13_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "channel_studio_01"
down_revision = "train13_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_studios",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="SET NULL", name="fk_channel_studios_profile_id"),
            nullable=True,
        ),
        sa.Column("slug", sa.String(48), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("niche", sa.String(200), nullable=False),
        sa.Column("audience", sa.String(500), nullable=False, server_default=""),
        sa.Column("tone", sa.String(200), nullable=False, server_default=""),
        sa.Column("language", sa.String(16), nullable=False, server_default="en"),
        sa.Column("look_prompt", sa.Text(), nullable=False, server_default=""),
        sa.Column("style_frame_path", sa.String(512), nullable=True),
        sa.Column("style_frame_sha256", sa.String(64), nullable=True),
        sa.Column("style_frame_features", sa.JSON(), nullable=False),
        sa.Column("style_bible", sa.JSON(), nullable=False),
        sa.Column("character_id", sa.Uuid(), nullable=True),
        sa.Column("narrator_voice", sa.String(120), nullable=False, server_default="af_heart"),
        sa.Column("narrator_voice_style", sa.String(64), nullable=False, server_default="playful"),
        sa.Column("narrator_speed", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("script_template", sa.JSON(), nullable=False),
        sa.Column("episode_length_s", sa.Integer(), nullable=False, server_default="45"),
        sa.Column("aspect", sa.String(16), nullable=False, server_default="vertical"),
        sa.Column("cadence", sa.JSON(), nullable=False),
        sa.Column("packaging_rules", sa.JSON(), nullable=False),
        sa.Column("drift_threshold", sa.Float(), nullable=False, server_default="0.72"),
        sa.Column("max_scene_retries", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("max_usd_per_episode", sa.Float(), nullable=False, server_default="1.5"),
        sa.Column("art_profile_path", sa.String(512), nullable=True),
        sa.Column("art_profile_sha256", sa.String(64), nullable=True),
        sa.Column("art_banner_path", sa.String(512), nullable=True),
        sa.Column("art_banner_sha256", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_channel_studios_tenant_slug"),
    )
    op.create_index("ix_channel_studios_tenant_created", "channel_studios", ["tenant_id", "created_at"])

    op.create_table(
        "channel_studio_batches",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_id",
            sa.Uuid(),
            sa.ForeignKey("channel_studios.id", ondelete="CASCADE", name="fk_cs_batches_channel_id"),
            nullable=False,
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("topics", sa.JSON(), nullable=False),
        sa.Column("episode_ids", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="completed"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_channel_studio_batches_tenant_created", "channel_studio_batches", ["tenant_id", "created_at"])

    op.create_table(
        "channel_studio_episodes",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_id",
            sa.Uuid(),
            sa.ForeignKey("channel_studios.id", ondelete="CASCADE", name="fk_cs_episodes_channel_id"),
            nullable=False,
        ),
        sa.Column(
            "batch_id",
            sa.Uuid(),
            sa.ForeignKey("channel_studio_batches.id", ondelete="SET NULL", name="fk_cs_episodes_batch_id"),
            nullable=True,
        ),
        sa.Column("episode_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("topic", sa.String(500), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="awaiting_approval"),
        sa.Column("approval_status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("publish_authorized", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("approval_notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("brain_snapshot", sa.JSON(), nullable=False),
        sa.Column("task_list", sa.JSON(), nullable=False),
        sa.Column("script", sa.JSON(), nullable=False),
        sa.Column("scenes", sa.JSON(), nullable=False),
        sa.Column("qa_report", sa.JSON(), nullable=False),
        sa.Column("self_review", sa.JSON(), nullable=False),
        sa.Column("budget_ledger", sa.JSON(), nullable=False),
        sa.Column("packaging", sa.JSON(), nullable=False),
        sa.Column("render_verify", sa.JSON(), nullable=False),
        sa.Column("output_mp4_path", sa.String(512), nullable=True),
        sa.Column("output_sha256", sa.String(64), nullable=True),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_cs_episodes_job_id"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_channel_studio_episodes_tenant_created", "channel_studio_episodes", ["tenant_id", "created_at"])
    op.create_index(
        "ix_channel_studio_episodes_channel_created", "channel_studio_episodes", ["channel_id", "created_at"]
    )

    op.create_table(
        "colab_compute_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("model_id", sa.String(120), nullable=False),
        sa.Column("model_license", sa.String(120), nullable=False),
        sa.Column("gpu_tier", sa.String(16), nullable=False, server_default="L4"),
        sa.Column("session_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="succeeded"),
        sa.Column("runtime_disconnected", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("hygiene_status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("duration_s", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("compute_units_used", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("estimated_usd_equivalent", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("request_payload", sa.JSON(), nullable=False),
        sa.Column("result_payload", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_colab_compute_jobs_tenant_created", "colab_compute_jobs", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_colab_compute_jobs_tenant_created", table_name="colab_compute_jobs")
    op.drop_table("colab_compute_jobs")
    op.drop_index("ix_channel_studio_episodes_channel_created", table_name="channel_studio_episodes")
    op.drop_index("ix_channel_studio_episodes_tenant_created", table_name="channel_studio_episodes")
    op.drop_table("channel_studio_episodes")
    op.drop_index("ix_channel_studio_batches_tenant_created", table_name="channel_studio_batches")
    op.drop_table("channel_studio_batches")
    op.drop_index("ix_channel_studios_tenant_created", table_name="channel_studios")
    op.drop_table("channel_studios")
