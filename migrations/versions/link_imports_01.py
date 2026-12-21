"""Add link_imports table for rights-attested YouTube & social video imports (VS-09-007).

Revision ID: link_imports_01
Revises: train12_merge_01
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "link_imports_01"
down_revision = "train12_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "link_imports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("upload_id", sa.Uuid(), nullable=True),
        sa.Column("project_id", sa.Uuid(), nullable=True),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("external_video_id", sa.String(length=128), nullable=True),
        sa.Column("source_title", sa.String(length=300), nullable=True),
        sa.Column("source_author", sa.String(length=200), nullable=True),
        sa.Column("filename", sa.String(length=200), nullable=True),
        sa.Column("downloader", sa.String(length=32), server_default="http", nullable=False),
        sa.Column("rights_attested", sa.Boolean(), nullable=False),
        sa.Column("rights_statement", sa.Text(), nullable=False),
        sa.Column("license_basis", sa.String(length=32), server_default="owner", nullable=False),
        sa.Column("attested_by", sa.String(length=160), nullable=False),
        sa.Column("attested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attribution", sa.String(length=200), nullable=True),
        sa.Column(
            "provenance",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("rights_attested = true", name=op.f("ck_link_imports_rights_attested_true")),
        sa.CheckConstraint(
            "license_basis IN ('owner', 'authorized-license', 'public-domain', 'creative-commons')",
            name=op.f("ck_link_imports_valid_license_basis"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_link_imports_valid_status"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_link_imports_tenant_id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_link_imports_job_id"), ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["upload_id"], ["uploads.id"], name=op.f("fk_link_imports_upload_id"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["studio_projects.id"], name=op.f("fk_link_imports_project_id"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_link_imports")),
    )
    op.create_index(op.f("ix_link_imports_tenant_id"), "link_imports", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_link_imports_job_id"), "link_imports", ["job_id"], unique=False)
    op.create_index(op.f("ix_link_imports_upload_id"), "link_imports", ["upload_id"], unique=False)
    op.create_index(op.f("ix_link_imports_project_id"), "link_imports", ["project_id"], unique=False)
    op.create_index(op.f("ix_link_imports_status"), "link_imports", ["status"], unique=False)
    op.create_index("ix_link_imports_tenant_created", "link_imports", ["tenant_id", "created_at"], unique=False)
    op.create_index("ix_link_imports_tenant_upload", "link_imports", ["tenant_id", "upload_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_link_imports_tenant_upload", table_name="link_imports")
    op.drop_index("ix_link_imports_tenant_created", table_name="link_imports")
    op.drop_index(op.f("ix_link_imports_status"), table_name="link_imports")
    op.drop_index(op.f("ix_link_imports_project_id"), table_name="link_imports")
    op.drop_index(op.f("ix_link_imports_upload_id"), table_name="link_imports")
    op.drop_index(op.f("ix_link_imports_job_id"), table_name="link_imports")
    op.drop_index(op.f("ix_link_imports_tenant_id"), table_name="link_imports")
    op.drop_table("link_imports")
