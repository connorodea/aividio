from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.schema import CreateSchema, DropSchema

from video_studio import db as models

pytestmark = pytest.mark.db


def test_project_source_upgrade_backfill_downgrade_and_drift(database, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    revision = "studio_project_sources_01"
    chain = ScriptDirectory.from_config(cfg)
    (head,) = chain.get_heads()
    assert revision in {r.revision for r in chain.walk_revisions(base=revision, head=head)}
    # Run the full chain in a fresh schema so tests using the regular migrated database can run concurrently.
    schema = f"source_migration_{uuid4().hex}"
    admin = models.get_engine()
    with admin.begin() as db:
        db.execute(CreateSchema(schema))
    engine = create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(models, "get_engine", lambda: engine)
    try:
        command.upgrade(cfg, "0034")
        # Reflect the actual historical schema. ORM models track head and may now require later columns.
        metadata = MetaData()
        tenants, uploads, projects, jobs = (
            Table(name, metadata, autoload_with=engine) for name in ("tenants", "uploads", "studio_projects", "jobs")
        )
        owner, project, admitted_job, a, b, published, master = (uuid4() for _ in range(7))
        now = models.utcnow()
        with engine.begin() as db:
            db.execute(tenants.insert().values(id=owner, name="legacy private", created_at=now))
            db.execute(
                uploads.insert(),
                [
                    dict(
                        id=uid,
                        tenant_id=owner,
                        filename="same.mp4",
                        size_bytes=4,
                        received_bytes=4,
                        sha256="a" * 64,
                        status="ready",
                        created_at=now,
                    )
                    for uid in (a, b, master)
                ],
            )
            project_row = dict(tenant_id=owner, created_at=now, updated_at=now)
            db.execute(projects.insert().values(**project_row, id=project, name="Old reservation"))
            db.execute(
                projects.insert().values(**project_row, id=published, name="Already assembled", upload_id=master)
            )
            job_row = dict(
                tenant_id=owner, kind="owned_composition", attempts=0, cancel_requested=False, created_at=now
            )
            db.execute(
                jobs.insert().values(
                    **job_row,
                    id=uuid4(),
                    topic="Already assembled",
                    status="succeeded",
                    result={"master_upload_id": str(master)},
                    options={
                        "project_id": str(published),
                        "_source_pins": {
                            str(a): {"sha256": "a" * 64, "size_bytes": 4},
                            str(b): {"sha256": "b" * 64, "size_bytes": 4},  # Bytes no longer match receipt.
                        },
                    },
                )
            )
            db.execute(
                jobs.insert().values(
                    **job_row,
                    id=admitted_job,
                    topic="Old reservation",
                    status="queued",
                    options={
                        "project_id": str(project),
                        "_source_pins": {str(uid): {"sha256": "a" * 64, "size_bytes": 4} for uid in (a, b)},
                    },
                )
            )
        command.upgrade(cfg, revision)
        sources = Table("studio_project_sources", metadata, autoload_with=engine)
        with engine.connect() as db:
            rows = db.execute(select(sources).where(sources.c.project_id == project)).all()
            assert {r.upload_id for r in rows} == {a, b} and len({r.name for r in rows}) == 2
            assert all(r.project_id == project and r.pending_job_id == admitted_job for r in rows)
            completed = db.execute(select(sources).where(sources.c.project_id == published)).all()
            assert [(r.upload_id, r.pending_job_id) for r in completed] == [(a, None)]
        command.upgrade(cfg, "head")
        command.check(cfg)
        command.downgrade(cfg, "0034")
        assert not inspect(engine).has_table("studio_project_sources")
        assert "ix_studio_projects_upload_id" not in {i["name"] for i in inspect(engine).get_indexes("studio_projects")}
        command.upgrade(cfg, "head")
        command.check(cfg)
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(DropSchema(schema, cascade=True))
