"""Record structural changes to private drive folders."""

import sqlalchemy as sa
from alembic import op

revision = "studio_drive_folder_time_01"
down_revision = "studio_drive_media_import_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "studio_drive_folders",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Each historical import created its missing path components at admission. Recover the first
    # known creation of each folder and the last creation of one of its immediate children.
    op.execute("""
        WITH first_import AS (
            SELECT f.tenant_id, string_to_array(f.path, '/') AS parts, min(j.created_at) AS stamp
            FROM studio_drive_import_items i
            JOIN studio_drive_folders f ON f.id = i.folder_id
            JOIN jobs j ON j.id = i.job_id AND j.tenant_id = f.tenant_id
            GROUP BY f.tenant_id, f.path
        ), births AS (
            SELECT tenant_id, array_to_string(parts[1:n], '/') AS path, min(stamp) AS stamp
            FROM first_import CROSS JOIN LATERAL generate_subscripts(parts, 1) AS s(n)
            GROUP BY tenant_id, array_to_string(parts[1:n], '/')
        ), changes AS (
            SELECT tenant_id, path, stamp FROM births
            UNION ALL
            SELECT tenant_id, regexp_replace(path, '/[^/]+$', ''), stamp FROM births WHERE strpos(path, '/') > 0
        )
        UPDATE studio_drive_folders f SET updated_at = latest.stamp
        FROM (SELECT tenant_id, path, max(stamp) AS stamp FROM changes GROUP BY tenant_id, path) latest
        WHERE f.tenant_id = latest.tenant_id AND f.path = latest.path
    """)
    op.create_index("ix_studio_drive_import_items_folder_id", "studio_drive_import_items", ["folder_id"])


def downgrade():
    op.drop_index("ix_studio_drive_import_items_folder_id", table_name="studio_drive_import_items")
    op.drop_column("studio_drive_folders", "updated_at")
