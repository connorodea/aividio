"""Track idempotent creative batch submissions and their row mapping."""

import sqlalchemy as sa
from alembic import op

revision = "studio_creative_batches_01"
down_revision = "studio_creative_elements_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("batches", sa.Column("creative_key", sa.String(128)))
    op.add_column("batches", sa.Column("creative_request", sa.JSON()))
    op.create_unique_constraint("uq_batches_tenant_creative_key", "batches", ["tenant_id", "creative_key"])


def downgrade():
    op.drop_constraint("uq_batches_tenant_creative_key", "batches", type_="unique")
    op.drop_column("batches", "creative_request")
    op.drop_column("batches", "creative_key")
