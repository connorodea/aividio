"""Tenant media folders and import manifests."""

import sqlalchemy as sa
from alembic import op

revision = "studio_drive_media_import_01"
down_revision = "studio_job_callback_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "studio_drive_folders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.UniqueConstraint("tenant_id", "path", name="uq_studio_drive_folder_path"),
    )
    op.create_table(
        "studio_drive_import_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("folder_id", sa.Uuid(), sa.ForeignKey("studio_drive_folders.id")),
        sa.Column("reference", sa.String(512), nullable=False),
        sa.Column("category", sa.String(8), nullable=False),
        sa.Column("sealed_url", sa.Text()),
        sa.Column("artifact_id", sa.Uuid()),
        sa.Column("expected_bytes", sa.BigInteger()),
        sa.Column("lease", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("error", sa.String(160)),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("sha256", sa.String(64)),
        sa.UniqueConstraint("job_id", "reference", name="uq_studio_drive_job_reference"),
    )


def downgrade():
    op.drop_table("studio_drive_import_items")
    op.drop_table("studio_drive_folders")
