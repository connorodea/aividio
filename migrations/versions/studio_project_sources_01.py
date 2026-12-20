"""Retain the original uploads of a live Studio project.

Revision ID: studio_project_sources_01
Revises: 0034
"""

import sqlalchemy as sa
from alembic import op

revision = "studio_project_sources_01"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_studio_projects_upload_id", "studio_projects", ["upload_id"])
    op.create_table(
        "studio_project_sources",
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("studio_projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("upload_id", sa.Uuid(), sa.ForeignKey("uploads.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("pending_job_id", sa.Uuid(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=True),
        sa.UniqueConstraint("project_id", "name", name="uq_studio_project_sources_name"),
    )
    op.create_index("ix_studio_project_sources_upload_id", "studio_project_sources", ["upload_id"])
    # The private qualification service predates this relation. Recover only its authenticated, hash-pinned
    # uploads. Legacy single-source projects already carry upload_id and need no copied membership.
    op.execute("""
        WITH pinned AS (
            SELECT p.id AS project_id, u.id AS upload_id, u.filename AS name,
                   CASE WHEN j.status = 'succeeded' THEN NULL ELSE j.id END AS pending_job_id,
                   count(*) OVER (PARTITION BY p.id, u.filename) AS same_name
            FROM jobs j
            JOIN studio_projects p ON p.id::text = j.options->>'project_id'
                AND p.tenant_id = j.tenant_id AND p.deleted_at IS NULL
            CROSS JOIN LATERAL json_each(
                CASE WHEN json_typeof(j.options->'_source_pins') = 'object'
                     THEN j.options->'_source_pins' ELSE '{}'::json END
            ) AS pin(ref, metadata)
            JOIN uploads u ON u.id::text = pin.ref AND u.tenant_id = j.tenant_id
                AND u.status = 'ready' AND u.deleted_at IS NULL
                AND u.sha256 = pin.metadata->>'sha256' AND u.size_bytes::text = pin.metadata->>'size_bytes'
            WHERE j.kind = 'owned_composition' AND NOT j.cancel_requested
              AND ((j.status = 'succeeded' AND p.upload_id::text = j.result->>'master_upload_id')
                   OR (j.status IN ('queued','running') AND p.upload_id IS NULL))
        )
        INSERT INTO studio_project_sources (project_id, upload_id, name, pending_job_id)
        SELECT project_id, upload_id,
               CASE WHEN same_name > 1 THEN upload_id::text || '/' || right(name, 163)
                    ELSE name END,
               pending_job_id
        FROM pinned
    """)


def downgrade() -> None:
    op.drop_table("studio_project_sources")
    op.drop_index("ix_studio_projects_upload_id", table_name="studio_projects")
