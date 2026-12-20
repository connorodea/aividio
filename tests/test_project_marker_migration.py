from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.schema import CreateSchema, DropSchema

from video_studio import db as models


def test_existing_projects_gain_nullable_markers_without_a_freshness_change(database, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    schema = f"marker_migration_{uuid4().hex}"
    admin = models.get_engine()
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    engine = create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(models, "get_engine", lambda: engine)
    previous = "studio_drive_folder_time_01"
    try:
        command.upgrade(cfg, previous)
        metadata = MetaData()
        tenants, projects = (Table(name, metadata, autoload_with=engine) for name in ("tenants", "studio_projects"))
        tenant, project, stamp = uuid4(), uuid4(), models.utcnow()
        with engine.begin() as db:
            db.execute(tenants.insert().values(id=tenant, name="Owner", created_at=stamp))
            db.execute(
                projects.insert().values(
                    id=project, tenant_id=tenant, name="Legacy", created_at=stamp, updated_at=stamp
                )
            )
        for i in range(2):
            command.upgrade(cfg, "head")
            migrated = Table("studio_projects", MetaData(), autoload_with=engine)
            with engine.connect() as db:
                row = db.execute(
                    select(migrated.c.editorial_markers, migrated.c.updated_at).where(migrated.c.id == project)
                ).one()
            assert tuple(row) == (None, stamp)
            if i == 0:
                command.downgrade(cfg, previous)
                assert "editorial_markers" not in {c["name"] for c in inspect(engine).get_columns("studio_projects")}
        command.check(cfg)
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
