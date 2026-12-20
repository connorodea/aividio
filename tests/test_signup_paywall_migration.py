"""Alembic migration checks for signup_paywall_01 (SQLite upgrade/downgrade + single head)."""

from importlib import import_module
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, create_engine, event, inspect


def test_alembic_has_single_head_at_signup_paywall_01():
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected single Alembic head, got {heads}"
    ancestors = {r.revision for r in script.walk_revisions(base="base", head=heads[0])}
    assert "signup_paywall_01" in ancestors
    rev = script.get_revision("signup_paywall_01")
    assert rev is not None and rev.down_revision == "studio_named_compositions_01"


def test_signup_paywall_migration_upgrade_and_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'signup-paywall-mig.sqlite'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        # Create pre-migration tenants table without billing_status.
        meta = MetaData()
        Table(
            "tenants",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("name", String(200), nullable=False),
            Column("plan", String(32), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
        )
        meta.create_all(engine)

        migration = import_module("migrations.versions.signup_paywall_01")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        insp = inspect(engine)
        tenant_cols = {c["name"] for c in insp.get_columns("tenants")}
        assert "billing_status" in tenant_cols
        for table in ("users", "user_sessions", "auth_tokens"):
            assert insp.has_table(table)

        user_fks = insp.get_foreign_keys("users")
        assert any(fk["referred_table"] == "tenants" and fk["options"].get("ondelete") == "CASCADE" for fk in user_fks)
        assert any(u["column_names"] == ["email"] for u in insp.get_unique_constraints("users"))

        sess_fks = insp.get_foreign_keys("user_sessions")
        assert {fk["referred_table"] for fk in sess_fks} == {"users", "tenants"}
        assert any(u["column_names"] == ["token_hash"] for u in insp.get_unique_constraints("user_sessions"))

        tok_fks = insp.get_foreign_keys("auth_tokens")
        assert any(fk["referred_table"] == "users" and fk["options"].get("ondelete") == "CASCADE" for fk in tok_fks)
        assert any(u["column_names"] == ["token_hash"] for u in insp.get_unique_constraints("auth_tokens"))

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()

        insp2 = inspect(engine)
        assert "billing_status" not in {c["name"] for c in insp2.get_columns("tenants")}
        for table in ("users", "user_sessions", "auth_tokens"):
            assert not insp2.has_table(table)
    finally:
        engine.dispose()
