"""Keep the full Descript callback address encrypted while preserving native webhook rows."""

import sqlalchemy as sa
from alembic import op

revision = "studio_job_callback_01"
down_revision = "studio_publish_visibility_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("webhook_deliveries", sa.Column("descript_target", sa.Text()))


def downgrade() -> None:
    # A legacy worker cannot deliver these payloads or use their sealed addresses.
    op.execute(
        "UPDATE webhook_deliveries SET status = 'failed', last_error = 'callback disabled by downgrade' "
        "WHERE status = 'pending' AND descript_target IS NOT NULL"
    )
    op.drop_column("webhook_deliveries", "descript_target")
