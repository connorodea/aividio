"""merge job events and release train 1 migration heads

Revision ID: merge_train1_job_events_01
Revises: film_director_manifest_01, job_events_webhooks_01
"""

revision = "merge_train1_job_events_01"
down_revision = ("film_director_manifest_01", "job_events_webhooks_01")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
