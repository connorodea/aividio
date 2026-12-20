"""Persist DB-backed film manifests and ChannelProfile style_bible_active flag."""

import sqlalchemy as sa
from alembic import op

revision = "film_director_manifest_01"
down_revision = "studio_named_compositions_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "channel_profiles",
        sa.Column("style_bible_active", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "films",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="SET NULL", name="fk_films_channel_profile_id"),
            nullable=True,
        ),
        sa.Column("profile_version", sa.Integer(), nullable=True),
        sa.Column(
            "commission_id",
            sa.Uuid(),
            sa.ForeignKey("commissions.id", ondelete="SET NULL", name="fk_films_commission_id"),
            nullable=True,
        ),
        sa.Column(
            "shot_commission_id",
            sa.Uuid(),
            sa.ForeignKey("commissions.id", ondelete="SET NULL", name="fk_films_shot_commission_id"),
            nullable=True,
        ),
        sa.Column("idea", sa.Text(), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("style_id", sa.String(64), nullable=False, server_default="flat_design"),
        sa.Column("style_bible", sa.JSON(), nullable=False),
        sa.Column("timeline", sa.JSON(), nullable=True),
        sa.Column("scene_plan", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="planning"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "latest_plan_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_plan_job_id"),
            nullable=True,
        ),
        sa.Column(
            "latest_render_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_render_job_id"),
            nullable=True,
        ),
        sa.Column(
            "latest_export_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_export_job_id"),
            nullable=True,
        ),
        sa.Column(
            "latest_thumbnails_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_thumbnails_job_id"),
            nullable=True,
        ),
        sa.Column(
            "latest_titles_job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_films_titles_job_id"),
            nullable=True,
        ),
        sa.Column("artifacts", sa.JSON(), nullable=False),
        sa.Column("titles", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_films_tenant_id", "films", ["tenant_id"])
    op.create_index("ix_films_tenant_updated", "films", ["tenant_id", "updated_at"])


def downgrade():
    op.drop_index("ix_films_tenant_updated", table_name="films")
    op.drop_index("ix_films_tenant_id", table_name="films")
    op.drop_table("films")
    op.drop_column("channel_profiles", "style_bible_active")
