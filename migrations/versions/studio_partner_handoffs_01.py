"""One-time partner import links.

Revision ID: studio_partner_handoffs_01
Revises: studio_project_sources_01
"""

import sqlalchemy as sa
from alembic import op

revision = "studio_partner_handoffs_01"
down_revision = "studio_project_sources_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "studio_partner_handoffs",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("partner_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sealed_source", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_studio_partner_handoffs_expires_at", "studio_partner_handoffs", ["expires_at"])


def downgrade() -> None:
    op.drop_table("studio_partner_handoffs")
