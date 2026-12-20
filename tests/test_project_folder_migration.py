from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.schema import CreateSchema, DropSchema

from video_studio import db as models


def test_migrate_existing_folder_paths_without_rewriting_projects(database, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    old = "studio_project_markers_01"
    admin = models.get_engine()
    schema = f"folder_project_migration_{uuid4().hex}"
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    engine = create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(models, "get_engine", lambda: engine)
    try:
        command.upgrade(cfg, old)
        metadata = MetaData()
        tenants, projects = (Table(n, metadata, autoload_with=engine) for n in ("tenants", "studio_projects"))
        a, b = uuid4(), uuid4()
        legacy_time = datetime(2020, 1, 1, tzinfo=UTC)
        fixtures = [
            (a, "/Film/Day_1/Audio", None),
            (a, "/Film/Day_1/Audio", None),
            (a, "/Film/Day_1", None),
            (a, "/Film/Day_1/Retired", legacy_time),
            (a, "/Gone/Only", legacy_time),
            (b, "/Film/Day_1", None),
            (b, "/", None),
        ]
        with engine.begin() as db:
            for owner in (a, b):
                db.execute(tenants.insert().values(id=owner, name="Editor", created_at=legacy_time))
            for owner, path, hidden in fixtures:
                db.execute(
                    projects.insert().values(
                        id=uuid4(),
                        tenant_id=owner,
                        name="Original",
                        folder=path,
                        deleted_at=hidden,
                        created_at=legacy_time,
                        updated_at=legacy_time,
                    )
                )
            stored = list(db.execute(select(projects).order_by(projects.c.id)))
        command.upgrade(cfg, "head")
        registry = Table("studio_project_folders", MetaData(), autoload_with=engine)
        with engine.connect() as db:
            assert list(db.execute(select(projects).order_by(projects.c.id))) == stored
            rows = db.execute(select(registry)).all()
        counts = {(r.tenant_id, r.path): (r.parent_path, r.direct_project_count, r.subtree_project_count) for r in rows}
        assert counts == {
            (a, "/Film"): ("/", 0, 3),
            (a, "/Film/Day_1"): ("/Film", 1, 3),
            (a, "/Film/Day_1/Audio"): ("/Film/Day_1", 2, 2),
            (a, "/Film/Day_1/Retired"): ("/Film/Day_1", 0, 0),
            (a, "/Gone"): ("/", 0, 0),
            (a, "/Gone/Only"): ("/Gone", 0, 0),
            (b, "/Film"): ("/", 0, 1),
            (b, "/Film/Day_1"): ("/Film", 1, 1),
        }
        assert len({r.id for r in rows}) == len(rows)
        assert len({r.updated_at for r in rows}) == 1 and rows[0].updated_at > legacy_time
        command.check(cfg)
        # FK cascade and all triggers/functions disappear cleanly; historical project data survives.
        command.downgrade(cfg, old)
        assert not inspect(engine).has_table("studio_project_folders")
        with engine.begin() as db:
            assert list(db.execute(select(projects).order_by(projects.c.id))) == stored
            db.execute(projects.update().where(projects.c.tenant_id == b).values(folder="/After Downgrade"))
        command.upgrade(cfg, "head")
        with engine.connect() as db:
            assert (
                db.scalar(
                    select(registry.c.direct_project_count).where(
                        registry.c.tenant_id == b, registry.c.path == "/After Downgrade"
                    )
                )
                == 2
            )
        command.check(cfg)
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
