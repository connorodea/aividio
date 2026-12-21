"""commissioning: evidence snapshots, concept commissions, revisions, decisions, briefs, dry-run receipts (UPS-691)

Revision ID: 0033
Revises: 0032
"""

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def _tenant() -> sa.Column:
    return sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "commissioning_evidence_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column(
            "channel_profile_id",
            sa.Uuid(),
            sa.ForeignKey("channel_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_kind", sa.String(32), nullable=False),
        sa.Column("fixture_id", sa.String(64), nullable=True),
        sa.Column("window_start", _TS, nullable=True),
        sa.Column("window_end", _TS, nullable=True),
        sa.Column("freshness_status", sa.String(16), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commissioning_evidence_snapshots"),
    )
    op.create_index(
        "ix_comm_snapshots_tenant_channel",
        "commissioning_evidence_snapshots",
        ["tenant_id", "channel_profile_id", "created_at"],
    )

    op.create_table(
        "commissioning_evidence_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("commissioning_evidence_snapshots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_key", sa.String(64), nullable=False),
        sa.Column("topic_key", sa.String(64), nullable=False),
        sa.Column("classification", sa.String(24), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("source", sa.String(500), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("metric", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commissioning_evidence_items"),
        sa.UniqueConstraint("snapshot_id", "external_key", name="uq_comm_evidence_snapshot_key"),
    )

    op.create_table(
        "commissioning_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column(
            "channel_profile_id", sa.Uuid(), sa.ForeignKey("channel_profiles.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("profile_version", sa.Integer(), nullable=False),
        sa.Column("profile_content_hash", sa.String(64), nullable=False),
        sa.Column(
            "snapshot_id",
            sa.Uuid(),
            sa.ForeignKey("commissioning_evidence_snapshots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("requested_count", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("produced_count", sa.Integer(), nullable=False),
        sa.Column("shortfall", sa.JSON(), nullable=True),
        sa.Column("planner_mode", sa.String(24), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commissioning_runs"),
    )

    op.create_table(
        "commissions",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("commissioning_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "channel_profile_id", sa.Uuid(), sa.ForeignKey("channel_profiles.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("profile_version", sa.Integer(), nullable=False),
        sa.Column("topic_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", _TS, nullable=False),
        sa.Column("updated_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commissions"),
        sa.UniqueConstraint("run_id", "topic_key", name="uq_commissions_run_topic"),
    )
    op.create_index("ix_commissions_tenant_status", "commissions", ["tenant_id", "status", "created_at"])

    op.create_table(
        "commission_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("commission_id", sa.Uuid(), sa.ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commission_revisions"),
        sa.UniqueConstraint("commission_id", "revision", name="uq_commission_revisions_num"),
    )

    op.create_table(
        "commission_decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("commission_id", sa.Uuid(), sa.ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("actor", sa.String(120), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("changes", sa.JSON(), nullable=True),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commission_decisions"),
        sa.UniqueConstraint("commission_id", "revision", "decision", name="uq_commission_decisions_rev"),
    )
    op.create_index(
        "ix_commission_decisions_lookup", "commission_decisions", ["tenant_id", "commission_id", "revision"]
    )

    op.create_table(
        "commission_briefs",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("commission_id", sa.Uuid(), sa.ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("revision_hash", sa.String(64), nullable=False),
        sa.Column(
            "decision_id", sa.Uuid(), sa.ForeignKey("commission_decisions.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("brief_hash", sa.String(64), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commission_briefs"),
        sa.UniqueConstraint("commission_id", "revision", name="uq_commission_briefs_rev"),
    )

    op.create_table(
        "commission_receipts",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("commission_id", sa.Uuid(), sa.ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("brief_id", sa.Uuid(), sa.ForeignKey("commission_briefs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("brief_hash", sa.String(64), nullable=False),
        sa.Column("producer", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commission_receipts"),
    )

    op.create_table(
        "commission_handoff_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        _tenant(),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("commission_id", sa.Uuid(), sa.ForeignKey("commissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("brief_id", sa.Uuid(), sa.ForeignKey("commission_briefs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("brief_hash", sa.String(64), nullable=False),
        sa.Column("producer", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "receipt_id",
            sa.Uuid(),
            sa.ForeignKey(
                "commission_receipts.id",
                ondelete="SET NULL",
                name="fk_commission_handoff_attempts_receipt_id",
            ),
            nullable=True,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_commission_handoff_attempts"),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_comm_handoff_tenant_idem"),
    )


def downgrade() -> None:
    op.drop_table("commission_handoff_attempts")
    op.drop_table("commission_receipts")
    op.drop_table("commission_briefs")
    op.drop_index("ix_commission_decisions_lookup", table_name="commission_decisions")
    op.drop_table("commission_decisions")
    op.drop_table("commission_revisions")
    op.drop_index("ix_commissions_tenant_status", table_name="commissions")
    op.drop_table("commissions")
    op.drop_table("commissioning_runs")
    op.drop_table("commissioning_evidence_items")
    op.drop_index("ix_comm_snapshots_tenant_channel", table_name="commissioning_evidence_snapshots")
    op.drop_table("commissioning_evidence_snapshots")
