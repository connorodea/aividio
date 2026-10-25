"""uploads table; jobs.source_upload_id and jobs.options for captioning uploaded videos

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

upload_status = sa.Enum("pending", "ready", "rejected", "deleted", name="upload_status")


def upgrade() -> None:
    op.create_table(
        "uploads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("received_bytes", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", upload_status, nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("container", sa.String(16), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("has_audio", sa.Boolean(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=op.f("fk_uploads_tenant_id"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_uploads")),
    )
    op.create_index("ix_uploads_tenant_created", "uploads", ["tenant_id", "created_at"])
    op.add_column("jobs", sa.Column("source_upload_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_jobs_source_upload_id", "jobs", "uploads", ["source_upload_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_jobs_source_upload_id", "jobs", ["source_upload_id"])
    op.add_column("jobs", sa.Column("options", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "options")
    op.drop_index("ix_jobs_source_upload_id", table_name="jobs")
    op.drop_constraint("fk_jobs_source_upload_id", "jobs", type_="foreignkey")
    op.drop_column("jobs", "source_upload_id")
    op.drop_index("ix_uploads_tenant_created", table_name="uploads")
    op.drop_table("uploads")
    upload_status.drop(op.get_bind(), checkfirst=True)
