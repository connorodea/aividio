"""Add tenant-owned sealed YouTube Data API key for trend & idea research (VS-09-008).

Revision ID: youtube_intel_key_01
Revises: social_publish_merge_01
"""

import sqlalchemy as sa
from alembic import op

revision = "youtube_intel_key_01"
down_revision = "social_publish_merge_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("youtube_data_api_key_sealed", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("tenants", "youtube_data_api_key_sealed")
