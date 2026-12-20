from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.schema import CreateSchema, DropSchema

from video_studio import db as models


def test_folder_times_survive_upgrade_and_rebuild_from_legacy_receipts(database, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    schema = f"folder_migration_{uuid4().hex}"
    admin = models.get_engine()
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    engine = create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(models, "get_engine", lambda: engine)
    old = "studio_drive_media_import_01"
    new = "studio_drive_folder_time_01"
    try:
        command.upgrade(cfg, old)
        before = MetaData()
        tenants, jobs, folders, items = (
            Table(name, before, autoload_with=engine)
            for name in ("tenants", "jobs", "studio_drive_folders", "studio_drive_import_items")
        )
        start = datetime(2026, 1, 1, tzinfo=UTC)
        owner = uuid4()
        paths = ["Cuts", "Cuts/Field", "Cuts/Field/Day", "Cuts/Art"]
        ids = {path: uuid4() for path in paths}
        with engine.begin() as db:
            db.execute(tenants.insert().values(id=owner, name="Legacy", created_at=start))
            db.execute(folders.insert(), [dict(id=ids[p], tenant_id=owner, path=p) for p in paths])
            for day, path in enumerate(["Cuts/Field/Day", "Cuts/Art", "Cuts/Field/Day"]):
                job = uuid4()
                db.execute(
                    jobs.insert().values(
                        id=job,
                        tenant_id=owner,
                        kind="studio_drive_import",
                        topic="Legacy",
                        status="queued",
                        attempts=0,
                        cancel_requested=False,
                        created_at=start + timedelta(days=day),
                    )
                )
                db.execute(
                    items.insert().values(
                        id=uuid4(),
                        job_id=job,
                        folder_id=ids[path],
                        reference=f"{path}/note.wav",
                        category="music",
                        state="pending",
                    )
                )
        for attempt in range(2):
            command.upgrade(cfg, new)
            upgraded = Table("studio_drive_folders", MetaData(), autoload_with=engine)
            with engine.connect() as db:
                stamps = dict(db.execute(select(upgraded.c.id, upgraded.c.updated_at)).all())
            assert stamps == {
                ids["Cuts"]: start + timedelta(days=1),
                ids["Cuts/Art"]: start + timedelta(days=1),
                ids["Cuts/Field"]: start,
                ids["Cuts/Field/Day"]: start,
            }
            if attempt == 0:
                command.downgrade(cfg, old)
                assert "updated_at" not in {c["name"] for c in inspect(engine).get_columns("studio_drive_folders")}
        command.upgrade(cfg, "head")
        command.check(cfg)
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
