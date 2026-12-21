"""Add style_from_url_jobs table for Style-from-URL custom template generation.

Revision ID: style_from_url_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "style_from_url_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "style_from_url_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("platform", sa.String(length=32), server_default="direct", nullable=False),
        sa.Column("requested_name", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=24), server_default="queued", nullable=False),
        sa.Column("completeness", sa.String(length=16), server_default="full", nullable=False),
        sa.Column("current_stage", sa.String(length=32), nullable=True),
        sa.Column("progress", sa.Float(), server_default="0", nullable=False),
        sa.Column("fallback_reason", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("stage_states", _JSON, nullable=False),
        sa.Column("events", _JSON, nullable=False),
        sa.Column("measured_profile", _JSON, nullable=True),
        sa.Column("style_report", _JSON, nullable=True),
        sa.Column("template_draft", _JSON, nullable=True),
        sa.Column("storyboard_skeleton", _JSON, nullable=True),
        sa.Column("field_citations", _JSON, nullable=True),
        sa.Column("preview_meta", _JSON, nullable=True),
        sa.Column("saved_template_id", sa.String(length=96), nullable=True),
        sa.Column("paid_model_calls", sa.Integer(), server_default="0", nullable=False),
        sa.Column("media_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_style_from_url_jobs_valid_status"),
        ),
        sa.CheckConstraint(
            "completeness IN ('full', 'partial')",
            name=op.f("ck_style_from_url_jobs_valid_completeness"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name=op.f("fk_style_from_url_jobs_job_id"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_style_from_url_jobs_tenant_id"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_style_from_url_jobs")),
    )
    op.create_index(op.f("ix_style_from_url_jobs_job_id"), "style_from_url_jobs", ["job_id"], unique=False)
    op.create_index(
        "ix_style_from_url_jobs_tenant_created", "style_from_url_jobs", ["tenant_id", "created_at"], unique=False
    )
    op.create_index(op.f("ix_style_from_url_jobs_tenant_id"), "style_from_url_jobs", ["tenant_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_style_from_url_jobs_tenant_id"), table_name="style_from_url_jobs")
    op.drop_index("ix_style_from_url_jobs_tenant_created", table_name="style_from_url_jobs")
    op.drop_index(op.f("ix_style_from_url_jobs_job_id"), table_name="style_from_url_jobs")
    op.drop_table("style_from_url_jobs")
