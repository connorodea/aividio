"""Migration checks use a dedicated temporary SQLite database only."""

from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect

from video_studio.db import Tenant


def test_resolve_migration_creates_scoped_attempt_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'resolve-migration-test.sqlite'}")
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    try:
        Tenant.__table__.create(engine)
        migration = import_module("migrations.versions.resolve_attempts_01")
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
        inspector = inspect(engine)
        assert inspector.has_table("resolve_mutation_attempts")
        foreign_keys = inspector.get_foreign_keys("resolve_mutation_attempts")
        tenant = next(key for key in foreign_keys if key["constrained_columns"] == ["tenant_id"])
        assert tenant["referred_table"] == "tenants"
        assert tenant["options"]["ondelete"] == "CASCADE"
        assert any(
            item["column_names"] == ["tenant_id", "operation_id"]
            for item in inspector.get_unique_constraints("resolve_mutation_attempts")
        )
    finally:
        engine.dispose()
