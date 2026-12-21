"""Alembic migration checks for team_workspaces_01 (SQLite upgrade/downgrade + single head)."""

from importlib import import_module
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    create_engine,
    event,
    inspect,
)


def test_alembic_single_head_includes_team_workspaces_01():
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected single Alembic head, got {heads}"
    ancestors = {r.revision for r in script.walk_revisions(base="base", head=heads[0])}
    assert "team_workspaces_01" in ancestors
    rev = script.get_revision("team_workspaces_01")
    assert rev is not None and rev.down_revision == "render_templates_merge_01"


def test_team_workspaces_migration_upgrade_and_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'team-workspaces-mig.sqlite'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        meta = MetaData()
        Table(
            "tenants",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("name", String(200), nullable=False),
            Column("plan", String(32), nullable=False),
            Column("billing_status", String(24), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
        )
        Table(
            "api_keys",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("tenant_id", Uuid(), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            Column("key_hash", String(64), nullable=False, unique=True),
            Column("stage_webhooks", Boolean(), nullable=False, server_default="false"),
            Column("created_at", DateTime(timezone=True), nullable=False),
            Column("revoked_at", DateTime(timezone=True), nullable=True),
        )
        Table(
            "users",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("tenant_id", Uuid(), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            Column("email", String(320), nullable=False, unique=True),
            Column("password_hash", Text(), nullable=False),
            Column("email_verified_at", DateTime(timezone=True), nullable=True),
            Column("created_at", DateTime(timezone=True), nullable=False),
            Column("updated_at", DateTime(timezone=True), nullable=False),
        )
        Table(
            "user_sessions",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("user_id", Uuid(), ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            Column("tenant_id", Uuid(), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            Column("token_hash", String(64), nullable=False, unique=True),
            Column("created_at", DateTime(timezone=True), nullable=False),
            Column("expires_at", DateTime(timezone=True), nullable=False),
            Column("revoked_at", DateTime(timezone=True), nullable=True),
        )
        meta.create_all(engine)

        migration = import_module("migrations.versions.team_workspaces_01")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        insp = inspect(engine)
        assert {"display_name", "role"} <= {c["name"] for c in insp.get_columns("users")}
        assert {"user_id", "role"} <= {c["name"] for c in insp.get_columns("api_keys")}
        sess_cols = {c["name"]: c for c in insp.get_columns("user_sessions")}
        assert sess_cols["user_id"]["nullable"] is True
        assert {"api_key_id", "auth_method", "user_agent", "ip_address", "last_seen_at"} <= set(sess_cols)

        for table in (
            "workspace_memberships",
            "team_invites",
            "oidc_providers",
            "oidc_auth_states",
            "user_oidc_identities",
        ):
            assert insp.has_table(table), f"missing table {table}"

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()

        insp2 = inspect(engine)
        assert "role" not in {c["name"] for c in insp2.get_columns("users")}
        assert "role" not in {c["name"] for c in insp2.get_columns("api_keys")}
        assert "api_key_id" not in {c["name"] for c in insp2.get_columns("user_sessions")}
        for table in (
            "workspace_memberships",
            "team_invites",
            "oidc_providers",
            "oidc_auth_states",
            "user_oidc_identities",
        ):
            assert not insp2.has_table(table), f"table not dropped: {table}"
    finally:
        engine.dispose()
