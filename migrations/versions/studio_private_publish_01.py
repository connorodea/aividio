"""Stable private pages and pinned render revisions."""

import sqlalchemy as sa
from alembic import op

revision = "studio_private_publish_01"
down_revision = "studio_public_agent_job_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_published_pages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("studio_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("media_type", sa.String(5), nullable=False),
        sa.Column("current_job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.UniqueConstraint("project_id", "media_type", name="uq_studio_published_pages_project_id_media_type"),
    )
    op.create_table(
        "studio_published_revisions",
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("page_id", sa.Uuid(), sa.ForeignKey("studio_published_pages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("subtitles", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_studio_published_revisions_page_id", "studio_published_revisions", ["page_id"])


def downgrade() -> None:
    op.drop_table("studio_published_revisions")
    op.drop_table("studio_published_pages")
