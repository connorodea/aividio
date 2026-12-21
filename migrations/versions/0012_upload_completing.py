"""uploads: 'completing' status and check_started_at, so the completion check runs outside a row lock

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE upload_status ADD VALUE IF NOT EXISTS 'completing' AFTER 'pending'")
    op.add_column("uploads", sa.Column("check_started_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # PostgreSQL cannot drop an enum value; the unused 'completing' label stays. Interrupted checks restart.
    op.execute("UPDATE uploads SET status = 'pending' WHERE status = 'completing'")
    op.drop_column("uploads", "check_started_at")
