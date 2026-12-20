"""publications: one row per intent to publish a rendered video to a channel

Revision ID: 0023
Revises: 0022
"""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

STATES = (
    "draft",
    "awaiting_review",
    "approved",
    "uploading",
    "processing",
    "scheduled",
    "published",
    "failed",
    "canceled",
    "reconciliation_required",
)


def upgrade() -> None:
    state = sa.Enum(*STATES, name="publication_state")
    op.create_table(
        "publications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("channel_profile_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("state", state, nullable=False),
        sa.Column("artifact_path", sa.String(1024), nullable=False),
        sa.Column("artifact_sha256", sa.String(64), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.Column("metadata_version", sa.Integer(), nullable=False),
        sa.Column("publish_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("display_timezone", sa.String(64), nullable=False),
        sa.Column("approved_metadata_version", sa.Integer(), nullable=True),
        sa.Column("approved_artifact_sha256", sa.String(64), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("upload_session_sealed", sa.Text(), nullable=True),
        sa.Column("external_video_id", sa.String(32), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_by", sa.String(128), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_kind", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_publications_tenant_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["channel_profile_id"],
            ["channel_profiles.id"],
            name="fk_publications_channel_profile_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name="fk_publications_job_id", ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publications")),
    )
    op.create_index(
        "uq_publications_live_intent",
        "publications",
        ["channel_profile_id", "artifact_sha256"],
        unique=True,
        postgresql_where=sa.text("state <> 'canceled'"),
    )
    op.create_index("ix_publications_tenant_created", "publications", ["tenant_id", "created_at"])
    op.create_index("ix_publications_state_next", "publications", ["state", "next_attempt_at"])
    op.create_index("ix_publications_job_id", "publications", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_publications_job_id", table_name="publications")
    op.drop_index("ix_publications_state_next", table_name="publications")
    op.drop_index("ix_publications_tenant_created", table_name="publications")
    op.drop_index("uq_publications_live_intent", table_name="publications")
    op.drop_table("publications")
    sa.Enum(name="publication_state").drop(op.get_bind(), checkfirst=True)
