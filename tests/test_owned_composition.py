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
        assert db.get(StudioProject, receipt.project_id).deleted_at is not None
        assert not db.scalars(select(StudioUsage).where(StudioUsage.job_id == receipt.job_id)).all()


def test_transient_settlement_failure_rolls_back_and_retries(inputs, monkeypatch):
    from video_studio.jobs import RetryableJobError, execute

    service, tenant, graph = inputs
    receipt = service.admit(tenant, "Retry after storage failure", graph, "retry-storage")
    original = owned.os.link

    def fail_link(*args, **kwargs):
        raise OSError("test storage outage")

    with monkeypatch.context() as patch:
        patch.setattr(owned.os, "link", fail_link)
        with pytest.raises(RetryableJobError, match="execution failed"):
            execute(receipt.job_id, get_settings(), None, final_attempt=False)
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


def test_public_project_cut_uses_owned_sources_and_worker(inputs, client, make_tenant, monkeypatch):
    from dataclasses import replace

    from sqlalchemy import create_engine

    from video_studio.db import StudioProjectSource, get_session
    from video_studio.jobs import execute
    from video_studio.quotas import CONCURRENCY_RETRY_S, PLANS

    service, tenant, graph = inputs
    _, foreign_headers = make_tenant("foreign")
    # Give the public client its own tenant and identical real input bytes.
    caller, headers = make_tenant("public cut", plan="business")
    caller = UUID(caller)
    assets = []
    for clip in graph.clips[:2]:
        with service.sessions() as db:
            name = db.get_one(Upload, clip.asset_id).filename
        raw = source_path(service.data_dir, tenant, clip.asset_id).read_bytes()
        assets.append(UUID(upload(client, headers, raw, name)["id"]))
    source, other = assets
    with service.sessions.begin() as db:
        project = StudioProject(tenant_id=caller, upload_id=source, name="Original")
        db.add(project)
        db.flush()
        original = project.id
    path = f"/v1/studio/projects/{original}/compositions"
    body = {
        "name": "Cut",
        "graph": {"width": 128, "height": 96, "clips": [{"asset_id": str(x)} for x in (other, source, other)]},
    }
    dispatched = []
    monkeypatch.setattr("video_studio.worker.enqueue", dispatched.append)
    assert client.post(path, headers=foreign_headers, json=body).status_code == 404
    assert client.post(path, headers=headers, json=body).status_code == 404
    assert not dispatched
    with service.sessions.begin() as db:
        for i, asset in enumerate(assets):
            db.add(StudioProjectSource(project_id=original, upload_id=asset, name=f"source-{i}.mp4"))
    headers = {**headers, "Idempotency-Key": "one-cut"}
    # Authentication and composition admission must fit in one pooled connection.
    one_connection = create_engine(get_engine().url, pool_size=1, max_overflow=0, pool_timeout=1)
    sessions = sessionmaker(one_connection, expire_on_commit=False)

    def request_session():
        with sessions() as db:
            yield db

    try:
        with monkeypatch.context() as limited:
            limited.setitem(client.app.dependency_overrides, get_session, request_session)
            response = client.post(path, headers=headers, json=body)
    finally:
        one_connection.dispose()
    assert response.status_code == 202, response.text
    receipt = response.json()
    job_id = UUID(receipt["job_id"])
    assert UUID(receipt["project_id"]) != original
    with monkeypatch.context() as limited:
        limited.setitem(PLANS, "business", replace(PLANS["business"], max_concurrent_jobs=1))
        denied = client.post(path, headers={**headers, "Idempotency-Key": "second-cut"}, json=body)
        assert denied.status_code == 429
        assert denied.headers["Retry-After"] == str(CONCURRENCY_RETRY_S)
    assert client.post(path, headers=headers, json=body).json() == receipt
    assert client.post(path, headers=headers, json={**body, "name": "Different"}).status_code == 409
    assert dispatched == [job_id]
    assert execute(job_id, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
    assert execute(job_id, get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
    result = service.verify(caller, job_id)
    assert [item["asset_id"] for item in result["graph"]["clips"]] == [str(x) for x in (other, source, other)]
    with service.sessions() as db:
        assert db.get_one(StudioProject, original).upload_id == source

    # A submitted receipt remains recoverable when its original project disappears.
    cancel_headers = {**headers, "Idempotency-Key": "cancel-cut"}
    cancelled = client.post(path, headers=cancel_headers, json=body)
    assert cancelled.status_code == 202
    pending = cancelled.json()
    assert client.post(f"/v1/jobs/{pending['job_id']}/cancel", headers=headers).status_code == 200
    assert client.get(f"/v1/studio/projects/{pending['project_id']}", headers=headers).status_code == 404
    with service.sessions.begin() as db:
        assert db.get_one(StudioProject, original).deleted_at is None
        assert not db.scalars(
            select(StudioProjectSource).where(StudioProjectSource.pending_job_id == UUID(pending["job_id"]))
        ).all()
        db.get_one(StudioProject, original).deleted_at = utcnow()
    assert client.post(path, headers=headers, json=body).json() == receipt
    assert client.post(path, headers=headers, json={**body, "name": "different"}).status_code == 409


def test_queued_cuts_reserve_capacity_and_settle_once(inputs, monkeypatch):
    from dataclasses import replace

    from video_studio.quotas import PLANS

    service, tenant, graph = inputs
    monkeypatch.setitem(PLANS, "business", replace(PLANS["business"], monthly_render_seconds=4))
    cut = service.admit(tenant, "First", graph)
    with pytest.raises(owned.CompositionQuota, match="monthly render quota"):
        service.admit(tenant, "Over capacity", graph)
    service.cancel(tenant, cut.job_id)
    winner = service.admit(tenant, "Uses freed capacity", graph)
    assert service.run(tenant, winner.job_id) == service.verify(tenant, winner.job_id)
    with pytest.raises(owned.CompositionQuota, match="monthly render quota"):
        service.admit(tenant, "Already used", graph)


@pytest.mark.parametrize("last_attempt", [False, True])
def test_process_exit_during_master_publication(inputs, last_attempt):
    import subprocess
    import sys

    from video_studio.jobs import execute, max_attempts, reap_stale
    from video_studio.storage import job_dir

    service, tenant, graph = inputs
    cut = service.admit(tenant, "Crash", graph)
    if last_attempt:
        with service.sessions.begin() as db:
            db.get_one(Job, cut.job_id).attempts = max_attempts() - 1
    # Exit after link succeeds and before PostgreSQL can commit the publication.
    child = """
import os, sys
from uuid import UUID
from video_studio.config import get_settings
from video_studio.jobs import execute
from video_studio.studio import owned_composition
link = os.link
def crash_after_link(source, target):
    link(source, target)
    os._exit(73)
owned_composition.os.link = crash_after_link
execute(UUID(sys.argv[1]), get_settings(), None, True)
"""
    proc = subprocess.run([sys.executable, "-c", child, str(cut.job_id)], capture_output=True, timeout=300)
    assert proc.returncode == 73, proc.stderr
    root = job_dir(service.data_dir, tenant, cut.job_id)
    with service.sessions.begin() as db:
        job = db.get_one(Job, cut.job_id)
        orphan = source_path(service.data_dir, tenant, owned._attempt_master(job, job.attempts))
        assert orphan.is_file() and list(root.glob("attempt-*"))
        assert job.status == JobStatus.RUNNING and db.get_one(StudioProject, cut.project_id).upload_id is None
        job.heartbeat_at = utcnow() - timedelta(seconds=STALE_AFTER_S + 5)
    redelivery = reap_stale()
    if last_attempt:
        assert cut.job_id not in redelivery
        with service.sessions() as db:
            assert db.get_one(Job, cut.job_id).status == JobStatus.FAILED
            assert db.get_one(StudioProject, cut.project_id).deleted_at is not None
            assert not db.scalars(select(StudioUsage).where(StudioUsage.job_id == cut.job_id)).all()
    else:
        assert cut.job_id in redelivery
        assert execute(cut.job_id, get_settings(), None, True) == JobStatus.SUCCEEDED
        assert execute(cut.job_id, get_settings(), None, True) == JobStatus.SUCCEEDED
        winner = service.verify(tenant, cut.job_id)
        with service.sessions() as db:
            assert db.get_one(Job, cut.job_id).detail is None
        assert source_path(service.data_dir, tenant, UUID(winner["master_upload_id"])).is_file()
    assert not orphan.parent.exists() and not list(root.glob("attempt-*"))
    assert len(list(orphan.parent.parent.glob("*/source"))) == (2 if last_attempt else 3)


def test_stale_worker_does_not_schedule_another_workers_retry(inputs, monkeypatch):
    from video_studio.jobs import execute

    service, tenant, graph = inputs
    cut = service.admit(tenant, "Fenced retry", graph)

    def superseded(*args, **kwargs):
        with service.sessions.begin() as db:
            job = db.get_one(Job, cut.job_id)
            job.status, job.attempts = JobStatus.QUEUED, job.attempts + 1
        raise owned.CompositionError("composition attempt is no longer current")

    monkeypatch.setattr(owned.OwnedCompositions, "run_claimed", superseded)
    assert execute(cut.job_id, get_settings(), None, True) == JobStatus.QUEUED


def test_file_cleanup_retries_after_terminal_state_commits(inputs, monkeypatch):
    from video_studio.jobs import reap_stale

    service, tenant, graph = inputs
    cut = service.admit(tenant, "Cleanup retry", graph)
    with service.sessions.begin() as db:
        job = db.get_one(Job, cut.job_id)
        job.attempts = 1
        orphan = source_path(service.data_dir, tenant, owned._attempt_master(job, 1))
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"unpublished attempt")

    with monkeypatch.context() as denied:

        def refuse(*args):
            raise PermissionError("storage temporarily read-only")

        denied.setattr(owned, "_discard_attempts", refuse)
        assert service.cancel(tenant, cut.job_id) == JobStatus.CANCELLED

    with service.sessions() as db:
        assert db.get_one(Job, cut.job_id).options["_cleanup_pending"]
        assert db.get_one(StudioProject, cut.project_id).deleted_at is not None
    assert orphan.exists()
    reap_stale()
    assert not orphan.exists()
    with service.sessions() as db:
        assert "_cleanup_pending" not in db.get_one(Job, cut.job_id).options


def test_hard_duration_cap_takes_precedence_over_remaining_quota(inputs, monkeypatch):
    from dataclasses import replace

    from video_studio.quotas import PLANS

    service, tenant, graph = inputs
    monkeypatch.setitem(PLANS, "business", replace(PLANS["business"], max_video_seconds=1, monthly_render_seconds=1))
    with pytest.raises(owned.CompositionError, match="composition duration exceeds the limit"):
        service.admit(tenant, "Too long", graph)


def test_fenced_publication_exits_before_acquiring_the_tenant_lock(inputs, monkeypatch):
    service, tenant, graph = inputs
    cut = service.admit(tenant, "Fenced publication", graph)
    with service.sessions.begin() as db:
        db.get_one(Job, cut.job_id).attempts = 2
    monkeypatch.setattr(owned, "_tenant", lambda *args: pytest.fail("stale publication acquired the tenant lock"))
    with pytest.raises(owned.CompositionError, match="no longer current"):
        service._publish(tenant, cut.job_id, 1, graph, None, {}, "")
