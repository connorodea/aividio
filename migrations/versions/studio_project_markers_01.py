"""Keep authored editorial point markers on the project master."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "studio_project_markers_01"
down_revision = "studio_drive_folder_time_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("studio_projects", sa.Column("editorial_markers", JSONB(), nullable=True))


def downgrade():
    op.drop_column("studio_projects", "editorial_markers")
