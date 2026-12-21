"""channel_profiles + channel_profile_versions; jobs.channel_profile_id

Revision ID: 0021
Revises: 0020
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.String(48), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("youtube_channel_id", sa.String(24), nullable=True),
        sa.Column("credential_sealed", sa.Text(), nullable=True),
        sa.Column("credential_channel_id", sa.String(24), nullable=True),
        sa.Column("credential_bound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_channel_profiles_tenant_id"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_profiles")),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_channel_profiles_tenant_slug"),
    )
    op.create_index("ix_channel_profiles_tenant_id", "channel_profiles", ["tenant_id"])
    op.create_table(
        "channel_profile_versions",
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["channel_profiles.id"],
            name=op.f("fk_channel_profile_versions_profile_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("profile_id", "version", name=op.f("pk_channel_profile_versions")),
    )
    op.add_column("jobs", sa.Column("channel_profile_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_jobs_channel_profile_id", "jobs", "channel_profiles", ["channel_profile_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_jobs_channel_profile_id", "jobs", ["channel_profile_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_channel_profile_id", table_name="jobs")
    op.drop_constraint("fk_jobs_channel_profile_id", "jobs", type_="foreignkey")
    op.drop_column("jobs", "channel_profile_id")
    op.drop_table("channel_profile_versions")
    op.drop_index("ix_channel_profiles_tenant_id", table_name="channel_profiles")
    op.drop_table("channel_profiles")
