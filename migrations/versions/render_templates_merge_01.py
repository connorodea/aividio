"""Merge destinations_01 and render_templates_01 migration heads.

Revision ID: render_templates_merge_01
Revises: destinations_01, render_templates_01
"""

revision = "render_templates_merge_01"
down_revision = ("destinations_01", "render_templates_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
