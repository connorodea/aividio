from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from tests.test_source_composition import _picture, _sound, _source
from tests.test_upload_api import upload
from tests.upload_fixtures import needs_ffmpeg
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, StudioProject, StudioUsage, Tenant, Upload, get_engine, utcnow
from video_studio.ingest import source_path
from video_studio.jobs import STALE_AFTER_S
from video_studio.studio import owned_composition as owned
from video_studio.studio.source_composition import CompositionClip, CompositionPlan
from video_studio.studio.sources import locate

pytestmark = [pytest.mark.db, needs_ffmpeg]


@pytest.fixture
def inputs(tmp_path, make_tenant, client, data_dir):
    tid, headers = make_tenant("composition owner", plan="business")
    service = owned.OwnedCompositions(sessionmaker(get_engine()), data_dir)
    ids = []
    for name, color, tone, video_format in [
        ("red.mp4", "red", 440, "size=96x64:rate=25"),
        ("blue.mp4", "blue", 880, "size=64x96:rate=30"),
    ]:
        source = _source(tmp_path, name, color, video_format, "libx264", tone, "1.2")
        row = upload(client, headers, source.path.read_bytes(), name)
        assert row["status"] == "ready", row
        ids.append(UUID(row["id"]))
    a, b = ids
    graph = CompositionPlan(width=128, height=96, clips=tuple(CompositionClip(asset_id=id_) for id_ in (b, a, b)))
    return service, UUID(tid), graph


def test_admission_replay_and_tenant_boundaries(inputs, make_tenant, monkeypatch):
    service, tenant, graph = inputs
    foreign = UUID(make_tenant("composition neighbor", plan="business")[0])
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *_: pytest.fail("private admission enqueued a job"))
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=8)
        return service.admit(tenant, "Rough cut", graph, "request-one")

    with ThreadPoolExecutor(2) as threads:
        futures = [threads.submit(submit) for _ in range(2)]
        one, two = (future.result(timeout=15) for future in futures)
    assert one == two and one.project_id != one.job_id
    with service.sessions.begin() as db:
        db.get(Tenant, tenant).plan = "free"
    assert service.admit(tenant, "Rough cut", graph, "request-one") == one
    with pytest.raises(owned.CompositionError, match="concurrency"):
        service.admit(tenant, "Additional cut", graph, "request-two")
    with pytest.raises(owned.CompositionError, match="different request"):
        service.admit(tenant, "Different cut", graph, "request-one")
    with pytest.raises(owned.CompositionError, match="source unavailable"):
        service.admit(foreign, "Cross-tenant import", graph, "request-one")
    with pytest.raises(owned.CompositionError, match="unavailable"):
        service.run(foreign, one.job_id)
    with pytest.raises(owned.CompositionError, match="unavailable"):
        service.cancel(foreign, one.job_id)
    with pytest.raises(owned.CompositionError, match="timeout"):
        service.run(tenant, one.job_id, timeout_s=0)
    with service.sessions() as db:
        assert len(db.scalars(select(StudioProject).where(StudioProject.tenant_id == tenant)).all()) == 1
        assert len(db.scalars(select(Job).where(Job.tenant_id == tenant)).all()) == 1
        assert db.get(StudioProject, one.project_id).upload_id is None
        job = db.get(Job, one.job_id)
        assert job.status == JobStatus.QUEUED and job.attempts == 0
    assert service.cancel(tenant, one.job_id) == JobStatus.CANCELLED
    with pytest.raises(owned.CompositionError, match="stopped"):
        service.run(tenant, one.job_id)
    other = service.admit(tenant, "Cancellation pending", graph)
    with service.sessions.begin() as db:
        job = db.get(Job, other.job_id)
        job.status, job.cancel_requested = JobStatus.RUNNING, True
    with pytest.raises(owned.CompositionError, match="stopped"):
        service.run(tenant, other.job_id)
    with service.sessions() as db:
        assert db.get(Job, other.job_id).status == JobStatus.CANCELLED


def test_render_publish_and_verify_after_restart(inputs, make_tenant):
    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Real assembly", graph, "compose")
    result = service.run(tenant, receipt.job_id, timeout_s=25)
    reopened = owned.OwnedCompositions(sessionmaker(get_engine()), service.data_dir)
    assert reopened.run(tenant, receipt.job_id) == reopened.verify(tenant, receipt.job_id) == result
    assert result["project_id"] == result["composition_id"] == str(receipt.project_id)
    assert CompositionPlan.model_validate(result["graph"]) == graph and result["duration_ms"] == 3600
    with service.sessions() as db:
        project = db.get(StudioProject, receipt.project_id)
        actual = locate(get_settings(), project)
        assert project.upload_id == UUID(result["master_upload_id"])
        assert actual.sha256 == result["sha256"] and actual.duration_ms == 3600
        assert db.get(Job, receipt.job_id).attempts == 1
        charges = db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()
        assert {charge.kind: charge.quantity for charge in charges} == {"renders": 1, "media_minutes": 0.06}
        assert len(charges) == 2
    for second, color, tone in [(0.25, 2, 880), (1.45, 0, 440), (2.65, 2, 880)]:
        assert _picture(actual.path, second)[color] > 210
        assert _sound(actual.path, second)[0] == tone
    foreign = UUID(make_tenant("other viewer")[0])
    with pytest.raises(owned.CompositionError, match="unavailable"):
        service.verify(foreign, receipt.job_id)
    actual.path.unlink()
    actual.path.write_bytes(b"x" * result["size_bytes"])
    with pytest.raises(owned.CompositionError, match="bytes changed"):
        reopened.run(tenant, receipt.job_id)


@pytest.mark.parametrize("interruption", ["cancel", "replace"])
def test_winner_fenced_after_encoding(inputs, monkeypatch, interruption):
    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Replay", graph)
    ready, proceed = Event(), Event()
    publish = service._publish

    def pause_old(tenant_id, job_id, number, *args):
        if number == 1:
            ready.set()
            assert proceed.wait(timeout=20)
        return publish(tenant_id, job_id, number, *args)

    monkeypatch.setattr(service, "_publish", pause_old)
    with ThreadPoolExecutor(1) as threads:
        old = threads.submit(service.run, tenant, receipt.job_id)
        try:
            assert ready.wait(timeout=20)
            with pytest.raises(owned.CompositionError, match="active attempt"):
                service.run(tenant, receipt.job_id)
            if interruption == "cancel":
                assert service.cancel(tenant, receipt.job_id) == JobStatus.CANCELLED
            else:
                with service.sessions.begin() as db:
                    db.get(Job, receipt.job_id).heartbeat_at = utcnow() - timedelta(seconds=STALE_AFTER_S + 1)
                winner = service.run(tenant, receipt.job_id)
        finally:
            proceed.set()
        with pytest.raises(owned.CompositionError, match="no longer current"):
            old.result(timeout=10)
    with service.sessions() as db:
        job = db.get(Job, receipt.job_id)
        master = db.get(StudioProject, receipt.project_id).upload_id
        upload_count = db.scalar(select(func.count()).select_from(Upload).where(Upload.tenant_id == tenant))
        charges = db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()
        if interruption == "cancel":
            assert job.status == JobStatus.CANCELLED and master is None and not charges and upload_count == 2
        else:
            assert job.status == JobStatus.SUCCEEDED and job.attempts == 2
            assert str(master) == winner["master_upload_id"] and len(charges) == 2 and upload_count == 3
    if interruption == "replace":
        assert service.verify(tenant, receipt.job_id) == winner


def test_changed_input_bytes_cannot_publish(inputs):
    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Pinned", graph)
    src = source_path(service.data_dir, tenant, graph.clips[0].asset_id)
    raw = bytearray(src.read_bytes())
    raw[-1] ^= 1
    src.write_bytes(raw)
    with pytest.raises(owned.CompositionError, match="source unavailable"):
        service.run(tenant, receipt.job_id)
    with service.sessions() as db:
        assert db.get(Job, receipt.job_id).status == JobStatus.FAILED
        assert db.get(StudioProject, receipt.project_id).upload_id is None
        assert not db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()


def test_transient_settlement_failure_rolls_back_and_retries(inputs, monkeypatch):
    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Retry after storage failure", graph, "retry-storage")
    original = owned.os.link

    def fail_link(*args, **kwargs):
        raise OSError("test storage outage")

    with monkeypatch.context() as patch:
        patch.setattr(owned.os, "link", fail_link)
        with pytest.raises(owned.CompositionError, match="execution failed"):
            service.run(tenant, receipt.job_id)
    assert owned.os.link == original
    with service.sessions() as db:
        job = db.get(Job, receipt.job_id)
        assert (job.status, job.attempts, job.result) == (JobStatus.QUEUED, 1, None)
        assert db.get(StudioProject, receipt.project_id).upload_id is None
        assert len(db.scalars(select(Upload).where(Upload.tenant_id == tenant)).all()) == 2
        assert not db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()
    assert service.admit(tenant, "Retry after storage failure", graph, "retry-storage") == receipt
    result = service.run(tenant, receipt.job_id)
    assert service.verify(tenant, receipt.job_id) == result
    with service.sessions() as db:
        assert db.get(Job, receipt.job_id).attempts == 2
        assert len(db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()) == 2
