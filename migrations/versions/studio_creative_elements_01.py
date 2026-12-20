"""Store immutable tenant creative element revisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "studio_creative_elements_01"
down_revision = "studio_project_folders_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "creative_element_revisions",
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("library_id", sa.String(64), primary_key=True),
        sa.Column("design_id", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("manifest", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.CheckConstraint("revision > 0", name="valid_revision"),
    )


def downgrade():
    op.drop_table("creative_element_revisions")
