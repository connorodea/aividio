"""Durable Serve asset registry and tenant-owned encrypted delivery destinations.

Revision ID: destinations_01
Revises: signup_paywall_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "destinations_01"
down_revision = "signup_paywall_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "serve_assets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL", name="fk_serve_assets_job_id"),
            nullable=True,
        ),
        sa.Column(
            "upload_id",
            sa.Uuid(),
            sa.ForeignKey("uploads.id", ondelete="SET NULL", name="fk_serve_assets_upload_id"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("storage_backend", sa.String(16), nullable=False, server_default="local"),
        sa.Column("storage_key", sa.String(1024), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("fps", sa.Float(), nullable=True),
        sa.Column("video_codec", sa.String(32), nullable=True),
        sa.Column("audio_codec", sa.String(32), nullable=True),
        sa.Column("cdn_url", sa.String(2048), nullable=True),
        sa.Column("retention_ttl_s", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_serve_assets_tenant_created", "serve_assets", ["tenant_id", "created_at"])
    op.create_index("ix_serve_assets_tenant_job", "serve_assets", ["tenant_id", "job_id"])
    op.create_index("ix_serve_assets_expires_at", "serve_assets", ["expires_at"])

    op.create_table(
        "tenant_destinations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("credentials_sealed", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "name", name="uq_tenant_destinations_tenant_name"),
    )
    op.create_index("ix_tenant_destinations_tenant_created", "tenant_destinations", ["tenant_id", "created_at"])

    op.create_table(
        "destination_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("tenant_destinations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "serve_asset_id",
            sa.Uuid(),
            sa.ForeignKey("serve_assets.id", ondelete="SET NULL", name="fk_destination_deliveries_serve_asset_id"),
            nullable=True,
        ),
        sa.Column("source_file", sa.String(200), nullable=False),
        sa.Column("remote_key", sa.String(1024), nullable=True),
        sa.Column("remote_url", sa.String(2048), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_status_code", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("receipt", sa.JSON(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_destination_deliveries_due", "destination_deliveries", ["status", "next_attempt_at"])
    op.create_index("ix_destination_deliveries_tenant_job", "destination_deliveries", ["tenant_id", "job_id"])
    op.create_index(
        "ix_destination_deliveries_dest_created", "destination_deliveries", ["destination_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_destination_deliveries_dest_created", table_name="destination_deliveries")
    op.drop_index("ix_destination_deliveries_tenant_job", table_name="destination_deliveries")
    op.drop_index("ix_destination_deliveries_due", table_name="destination_deliveries")
    op.drop_table("destination_deliveries")

    op.drop_index("ix_tenant_destinations_tenant_created", table_name="tenant_destinations")
    op.drop_table("tenant_destinations")

    op.drop_index("ix_serve_assets_expires_at", table_name="serve_assets")
    op.drop_index("ix_serve_assets_tenant_job", table_name="serve_assets")
    op.drop_index("ix_serve_assets_tenant_created", table_name="serve_assets")
    op.drop_table("serve_assets")
