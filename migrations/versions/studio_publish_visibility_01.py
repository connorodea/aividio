"""Private-by-default share page visibility and immediate owner withdrawal."""

import sqlalchemy as sa
from alembic import op

revision = "studio_publish_visibility_01"
down_revision = "studio_private_publish_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "studio_published_pages", sa.Column("access_level", sa.String(8), nullable=False, server_default="private")
    )
    op.add_column("studio_published_pages", sa.Column("sharing_revoked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("studio_published_pages", "sharing_revoked_at")
    op.drop_column("studio_published_pages", "access_level")
