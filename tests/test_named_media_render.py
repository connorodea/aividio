from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import event, select, text

from tests.test_source_composition import _picture, _sound, _source
from tests.test_upload_api import upload
from tests.upload_fixtures import needs_ffmpeg
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioProject,
    StudioProjectSource,
    StudioUsage,
    session_scope,
)
from video_studio.jobs import execute

pytestmark = [pytest.mark.db, needs_ffmpeg]


@pytest.fixture
def named_cuts(client, make_tenant, tmp_path, monkeypatch):
    tenant, auth = make_tenant("named render owner", plan="business")
    _, other = make_tenant()
    assets = {}
    for color, frequency in [("red", 440), ("blue", 880), ("lime", 660)]:
        name = color + ".mp4"
        source = _source(tmp_path, name, color, "size=96x64:rate=30", "libx264", frequency, "1.2")
        row = upload(client, auth, source.path.read_bytes(), name)
        assert row.get("status") == "ready", row
        assets[name] = UUID(row["id"])
    with session_scope() as db:
        project = StudioProject(
            tenant_id=UUID(tenant),
            name="Original",
            upload_id=assets["red.mp4"],
            duration_ms=1200,
            transcript={"words": [["red", 0, 300]]},
        )
        db.add(project)
        db.flush()
        pid = str(project.id)
        for name, asset_id in assets.items():
            db.add(StudioProjectSource(project_id=project.id, upload_id=asset_id, name=name))
        db.add(
            Job(
                tenant_id=UUID(tenant),
                kind="studio_import",
                topic="Project media import",
                options={"reserved_project_id": pid},
                status=JobStatus.SUCCEEDED,
                result={
                    "project_id": pid,
                    "source_asset_ids": {n: str(v) for n, v in assets.items() if n != "red.mp4"},
                    "source_transcripts": {n: {"words": [[n, 0, 300]]} for n in assets if n != "red.mp4"},
                },
            )
        )
    orders = {"Forward": ("red", "blue"), "Reverse": ("blue", "red"), "Three": ("blue", "lime", "red")}
    response = client.post(
        "/v1/descript/jobs/import/project_media",
        headers=auth,
        json={
            "project_id": pid,
            "add_compositions": [
                {"name": cut, "width": 96, "height": 64, "clips": [{"media": c + ".mp4"} for c in colors]}
                for cut, colors in orders.items()
            ],
        },
    )
    assert response.status_code == 201, response.text
    detail = client.get("/v1/descript/projects/" + pid, headers=auth).json()
    selected = {row["name"]: row["id"] for row in detail["compositions"]}
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *_: None)

    def route(name):
        return f"/v1/studio/projects/{pid}/compositions/{selected[name]}/render"

    return auth, other, pid, assets, orders, selected, route


def test_private_named_scene_order(client, named_cuts, tmp_path):
    auth, other, pid, assets, orders, selected, route = named_cuts
    assert client.post(route("Forward"), headers=other).status_code == 404
    for name, colors in orders.items():
        headers = {**auth, "Idempotency-Key": name}
        accepted = client.post(route(name), headers=headers)
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]
        assert client.post(route(name), headers=headers).json()["id"] == job_id
        assert client.post(route("Forward" if name == "Reverse" else "Reverse"), headers=headers).status_code == 409
        assert execute(UUID(job_id), get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
        assert execute(UUID(job_id), get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
        files = f"/v1/jobs/{job_id}/files"
        assert client.get(files, headers=other).status_code == 404
        urls = client.get(files, headers=auth).json()["files"]
        data = client.get(urls["output.mp4"])
        assert data.status_code == 200
        output = tmp_path / (name + ".mp4")
        output.write_bytes(data.content)
        for i, color in enumerate(colors):
            t = 0.2 + 1.2 * i
            pixel = _picture(output, t)
            primary = {"red": 0, "lime": 1, "blue": 2}[color]
            assert pixel[primary] > 200 and all(value < 40 for channel, value in enumerate(pixel) if channel != primary)
            hz, _ = _sound(output, t)
            assert abs(hz - ({"red": 440, "blue": 880, "lime": 660}[color])) <= 4
        with session_scope() as db:
            result = db.get(Job, UUID(job_id)).result
            assert result["duration_ms"] == len(colors) * 1200
            assert result["composition_id"] == selected[name]


def test_revoked_named_render_has_no_file_or_charge(client, named_cuts):
    auth, _, pid, assets, _, _, route = named_cuts
    pending = client.post(route("Forward"), headers=auth)
    assert pending.status_code == 202
    pending_id = UUID(pending.json()["id"])
    assert client.delete(f"/v1/uploads/{assets['blue.mp4']}", headers=auth).status_code == 409
    with session_scope() as db:
        db.delete(db.get(StudioProjectSource, (UUID(pid), assets["blue.mp4"])))
    assert client.post(route("Forward"), headers=auth).status_code == 409
    assert execute(pending_id, get_settings(), None, final_attempt=True) == JobStatus.FAILED
    assert client.get(f"/v1/jobs/{pending_id}/files", headers=auth).status_code == 409
    with session_scope() as db:
        assert db.scalar(select(StudioUsage.id).where(StudioUsage.job_id == pending_id)) is None


@pytest.mark.parametrize("revoke", ["project", "membership"])
def test_publication_serializes_with_revocation(client, named_cuts, monkeypatch, revoke):
    from video_studio.studio import named_render

    auth, _, pid, assets, _, _, route = named_cuts
    accepted = client.post(route("Forward"), headers=auth)
    assert accepted.status_code == 202
    job_id = UUID(accepted.json()["id"])
    at_publication, release = Event(), Event()
    worker_pids = []
    waiter_pids = []
    waiter_started = Event()
    original = named_render.meter.record

    # This test observes PostgreSQL locks during publication. The media test above
    # separately decodes the real encoder output for the same saved cut.
    def stage_output(graph, sources, output, **kwargs):
        output.write_bytes(b"publication-lock-test")
        return {"duration_ms": 2400}

    monkeypatch.setattr(named_render, "render_composition", stage_output)

    def hold(db, *args):
        worker_pids.append(db.scalar(text("select pg_backend_pid()")))
        at_publication.set()
        assert release.wait(30)
        return original(db, *args)

    def remove():
        if revoke == "project":
            response = client.delete(f"/v1/studio/projects/{pid}", headers=auth)
            assert response.status_code == 200
        else:
            with session_scope() as db:
                db.delete(db.get(StudioProjectSource, (UUID(pid), assets["blue.mp4"])))

    def capture_waiter(connection, cursor, statement, parameters, context, many):
        sql = statement.lower()
        project_lock = "from studio_projects" in sql and "for update" in sql
        membership_delete = sql.lstrip().startswith("delete from studio_project_sources")
        if at_publication.is_set() and (project_lock if revoke == "project" else membership_delete):
            waiter_pids.append(connection.connection.driver_connection.info.backend_pid)
            waiter_started.set()

    # Listen on the engine that the request and worker sessions actually use.
    with session_scope() as observer:
        engine = observer.get_bind()
    event.listen(engine, "before_cursor_execute", capture_waiter)
    monkeypatch.setattr(named_render.meter, "record", hold)
    with ThreadPoolExecutor(2) as pool:
        render = pool.submit(execute, job_id, get_settings(), None, True)
        try:
            assert at_publication.wait(45)
            deletion = pool.submit(remove)
            assert waiter_started.wait(15)
            deadline = monotonic() + 15
            with session_scope() as db:
                while not db.scalar(
                    text("select :blocker=any(pg_blocking_pids(:waiter))"),
                    {"blocker": worker_pids[0], "waiter": waiter_pids[0]},
                ):
                    assert not deletion.done(), "revocation committed before the output transaction"
                    assert monotonic() < deadline
                    sleep(0.02)
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", capture_waiter)
        assert render.result(timeout=20) == JobStatus.SUCCEEDED
        deletion.result(timeout=20)
    assert client.get(f"/v1/jobs/{job_id}/files", headers=auth).status_code == 200


@pytest.mark.parametrize("retryable", [True, False])
def test_accepted_cancellation_wins_worker_fault(client, named_cuts, monkeypatch, retryable):
    from video_studio.render import RenderError
    from video_studio.studio import named_render

    auth, _, _, _, _, _, route = named_cuts
    accepted = client.post(route("Forward"), headers=auth)
    assert accepted.status_code == 202
    job_id = UUID(accepted.json()["id"])
    rendering, release = Event(), Event()

    def fault(*args, **kwargs):
        rendering.set()
        assert release.wait(30)
        if retryable:
            raise OSError("simulated retryable failure")
        raise RenderError("simulated terminal failure")

    monkeypatch.setattr(named_render, "render_composition", fault)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(execute, job_id, get_settings(), None, False)
        try:
            assert rendering.wait(45)
            stopped = client.post(f"/v1/jobs/{job_id}/cancel", headers=auth)
            assert stopped.status_code in (200, 202), stopped.text
        finally:
            release.set()
        assert worker.result(timeout=20) == JobStatus.CANCELLED
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.status == JobStatus.CANCELLED and job.finished_at and job.result is None
        assert db.scalar(select(StudioUsage.id).where(StudioUsage.job_id == job_id)) is None
