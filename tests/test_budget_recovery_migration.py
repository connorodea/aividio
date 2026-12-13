"""Alembic migration tests for budget_recovery_01 (upgrade, constraints, defaults, and downgrade)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from video_studio.db import AgentRun, Job, Tenant


def _create_pre_migration_agent_ledger(engine) -> None:
    """Create the pre-budget_recovery_01 agent_ledger schema (matching 0017_agent.py)."""
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE agent_ledger (
                    id CHAR(32) PRIMARY KEY,
                    tenant_id CHAR(32) REFERENCES tenants(id) ON DELETE SET NULL,
                    run_id CHAR(32) REFERENCES agent_runs(id) ON DELETE SET NULL,
                    state VARCHAR(16) NOT NULL DEFAULT 'reserved',
                    model VARCHAR(100) NOT NULL,
                    price_version VARCHAR(64) NOT NULL,
                    reserved_micros BIGINT NOT NULL,
                    actual_micros BIGINT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    cache_write_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    provider_message_id VARCHAR(100),
                    note VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    settled_at DATETIME
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX ix_agent_ledger_created ON agent_ledger (created_at)"))
        conn.execute(text("CREATE INDEX ix_agent_ledger_run ON agent_ledger (run_id)"))


def test_budget_recovery_migration_upgrade_constraints_and_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'budget-recovery-migration.sqlite'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        # Create minimal parent tables needed by FKs.
        Tenant.__table__.create(engine)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE agent_conversations (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE batches (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE uploads (id CHAR(32) PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE channel_profiles (id CHAR(32) PRIMARY KEY)"))
        AgentRun.__table__.create(engine)
        Job.__table__.create(engine)
        _create_pre_migration_agent_ledger(engine)

        # Seed a pre-existing agent row to verify default backfill on upgrade.
        t1, t2 = uuid.uuid4(), uuid.uuid4()
        old_id = uuid.uuid4()
        now = datetime.now(UTC)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (id, name, plan, created_at) VALUES (:id, :name, 'pro', :now)"),
                [{"id": t1.hex, "name": "t1", "now": now}, {"id": t2.hex, "name": "t2", "now": now}],
            )
            conn.execute(
                text(
                    "INSERT INTO agent_ledger (id, tenant_id, state, model, price_version, reserved_micros, created_at)"
                    " VALUES (:id, :tid, 'settled', 'claude-haiku-5-5', 'v1', 1000, :now)"
                ),
                {"id": old_id.hex, "tid": t1.hex, "now": now},
            )

        migration = import_module("migrations.versions.budget_recovery_01")
        assert migration.revision == "budget_recovery_01"
        assert migration.down_revision == "studio_named_compositions_01"

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        inspector = inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("agent_ledger")}
        expected_cols = {
            "job_id",
            "entry_kind",
            "provider",
            "operation",
            "idempotency_key",
            "input_hash",
            "provider_request_id",
            "provider_meta",
            "attempts",
            "updated_at",
        }
        assert expected_cols.issubset(columns)

        fks = inspector.get_foreign_keys("agent_ledger")
        job_fk = next(fk for fk in fks if fk["constrained_columns"] == ["job_id"])
        assert job_fk["referred_table"] == "jobs"
        assert job_fk["options"]["ondelete"] == "SET NULL"

        indexes = {ix["name"]: ix for ix in inspector.get_indexes("agent_ledger")}
        assert "ix_agent_ledger_job" in indexes
        assert "ix_agent_ledger_tenant_kind_created" in indexes
        assert "uq_agent_ledger_tenant_idempotency" in indexes
        assert indexes["uq_agent_ledger_tenant_idempotency"]["unique"] in (1, True)

        # Pre-existing agent row received defaults ("agent", attempts=1).
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT entry_kind, attempts FROM agent_ledger WHERE id = :id"),
                {"id": old_id.hex},
            ).one()
            assert row == ("agent", 1)

        # Partial unique index enforces (tenant_id, idempotency_key) uniqueness per tenant,
        # allows NULL idempotency_key repeats, and isolates identical keys across tenants.
        insert_sql = text(
            "INSERT INTO agent_ledger "
            "(id, tenant_id, entry_kind, state, model, price_version, "
            "reserved_micros, idempotency_key, created_at)"
            " VALUES (:id, :tid, 'provider', 'reserved', 'flux', 'v1', 3000, :key, :now)"
        )
        with engine.begin() as conn:
            for key in (None, None, "idem-1"):
                conn.execute(insert_sql, {"id": uuid.uuid4().hex, "tid": t1.hex, "key": key, "now": now})
            # Same key for another tenant MUST succeed (tenant isolation).
            conn.execute(insert_sql, {"id": uuid.uuid4().hex, "tid": t2.hex, "key": "idem-1", "now": now})

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(insert_sql, {"id": uuid.uuid4().hex, "tid": t1.hex, "key": "idem-1", "now": now})

        # Downgrade cleanly removes every added column and index.
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()

        post_cols = {col["name"] for col in inspect(engine).get_columns("agent_ledger")}
        assert post_cols.isdisjoint(expected_cols)
        post_indexes = {ix["name"] for ix in inspect(engine).get_indexes("agent_ledger")}
        assert "uq_agent_ledger_tenant_idempotency" not in post_indexes
    finally:
        engine.dispose()
