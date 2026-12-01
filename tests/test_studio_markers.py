from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from tests.test_studio_api import WORDS, project_from, run
from tests.upload_fixtures import make_video, needs_ffmpeg
from video_studio.db import Job, JobStatus, StudioProject, Upload, UploadStatus, session_scope, utcnow
from video_studio.edit_ops import Edl, Segment
from video_studio.studio.markers import output_markers


def marker(source_ms, label):
    return {"id": str(uuid4()), "source_ms": source_ms, "label": label}


def put(client, path, headers, revision, markers):
    return client.put(path, headers=headers, json={"expected_revision": revision, "markers": markers})


def project_points(project_id):
    with session_scope() as db:
        return output_markers(db.get(StudioProject, UUID(project_id)))


@pytest.fixture
def owned(make_tenant):
    tenant, headers = make_tenant()
    with session_scope() as db:
        upload = Upload(
            tenant_id=UUID(tenant), filename="source.wav", size_bytes=16, status=UploadStatus.READY, duration_ms=1000
        )
        db.add(upload)
        db.flush()
        project = StudioProject(tenant_id=UUID(tenant), name="Original", upload_id=upload.id, duration_ms=1000)
        db.add(project)
        db.flush()
        return f"/v1/studio/projects/{project.id}/markers", headers


def test_replay_order_clear_and_aba_conflict(client, owned):
    path, headers = owned
    initial = client.get(path, headers=headers).json()
    a = marker(999, "café 🎬"), marker(0, "Zulu"), marker(0, "Alpha")
    one = put(client, path, headers, initial["revision"], a).json()
    assert one["markers"] == [a[1], a[2], a[0]]
    assert one["revision"] != initial["revision"]
    replay = put(client, path, headers, initial["revision"], [a[1], a[0], a[2]])
    assert replay.status_code == 200 and replay.json() == one
    assert put(client, path, headers, initial["revision"], []).status_code == 409
    two = put(client, path, headers, one["revision"], []).json()
    assert two["markers"] == [] and two["revision"] not in (initial["revision"], one["revision"])
    assert put(client, path, headers, initial["revision"], a).status_code == 409
    assert put(client, path, headers, one["revision"], []).json() == two
    assert client.get(path, headers=headers).json() == two


def test_reject_bad_markers_without_changes(client, owned):
    path, headers = owned
    initial = client.get(path, headers=headers).json()
    mark = marker(0, "Hi")
    invalid = [[mark, dict(mark, label="different")]]
    invalid.extend([dict(mark, source_ms=t)] for t in (-1, 1000, 1001, True, "100", 1.5))
    invalid.extend([dict(mark, label=t)] for t in ("", "   ", "a\nb", "a\x00b", "X" * 513))
    invalid.extend(([dict(mark, id="x")], [dict(mark, unknown=True)], [marker(0, "X") for _ in range(257)]))
    for items in invalid:
        assert put(client, path, headers, initial["revision"], items).status_code == 422
    assert put(client, path, headers, "unknown", []).status_code == 422
    assert client.get(path, headers=headers).json() == initial


def test_ownership_deleted_project_and_ready_master(client, make_tenant, owned):
    path, headers = owned
    _, foreign = make_tenant()
    pid = UUID(path.split("/")[-2])
    revision = client.get(path, headers=headers).json()["revision"]
    notes = [marker(350, "Private note")]
    assert put(client, path, headers, revision, notes).status_code == 200
    for h, code in (({}, 401), (foreign, 404)):
        assert client.get(path, headers=h).status_code == code
        assert put(client, path, h, revision, notes).status_code == code
    with session_scope() as db:
        upload = db.get(Upload, db.get(StudioProject, pid).upload_id)
        upload.status = UploadStatus.PENDING
    assert client.get(path, headers=headers).status_code == 409
    assert put(client, path, headers, revision, []).status_code == 409
    with session_scope() as db:
        upload = db.get(Upload, db.get(StudioProject, pid).upload_id)
        upload.status = UploadStatus.READY
        upload.deleted_at = utcnow()
    assert client.get(path, headers=headers).status_code == 409
    assert client.delete(path.removesuffix("/markers"), headers=headers).status_code == 200
    assert client.get(path, headers=headers).status_code == 404
    assert put(client, path, headers, revision, []).status_code == 404
    with session_scope() as db:
        assert db.get(StudioProject, pid).editorial_markers is None


def test_concurrent_replacement_and_retry(client, owned):
    path, headers = owned
    rev = client.get(path, headers=headers).json()["revision"]
    participants = Barrier(2)

    def write(i):
        participants.wait(timeout=10)
        return put(client, path, headers, rev, [marker(10 * i, f"Writer {i}")])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, [0, 1]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json() for r in results if r.status_code == 200)
    assert client.get(path, headers=headers).json() == winner
    assert put(client, path, headers, rev, winner["markers"]).json() == winner


def test_projected_points_repeat_and_follow_playback_boundaries():
    markers = [marker(i, label) for i, label in [(0, "A"), (20, "Zulu"), (20, "Alpha"), (49, "Z"), (50, "Next")]]
    project = StudioProject(editorial_markers={"markers": markers})
    project.edl = Edl(100, (Segment(20, 50, 0), Segment(0, 20, 30), Segment(20, 50, 50)), ()).to_json()
    assert output_markers(project) == [
        (0, "Zulu"),
        (0, "Alpha"),
        (29, "Z"),
        (30, "A"),
        (50, "Zulu"),
        (50, "Alpha"),
        (79, "Z"),
    ]
    project.edl = Edl(100, (), ()).to_json()
    assert output_markers(project) == []


@needs_ffmpeg
def test_real_uploaded_project_asr_cut_undo_and_render_freshness(client, make_tenant, tmp_path, monkeypatch):
    _, headers = make_tenant()
    p = project_from(client, headers, make_video(tmp_path / "clip.mp4", 4, "240x160").read_bytes())
    project = f"/v1/studio/projects/{p['id']}"
    path = f"{project}/markers"
    original = client.get(path, headers=headers).json()
    source = [marker(i, label) for i, label in [(0, "Open"), (650, "Cut"), (900, "Return"), (3980, "Silent tail")]]
    stored = put(client, path, headers, original["revision"], source).json()
    assert p["status"] == "needs_transcript" and stored["markers"] == source
    assert client.get(project, headers=headers).json()["updated_at"] == p["updated_at"]
    monkeypatch.setattr(
        "video_studio.studio.jobs.make_transcriber",
        lambda settings, deadline, model: lambda wav, language, keep_fillers: (list(WORDS), "en"),
    )
    asr = run(client, headers, client.post(f"{project}/transcribe", json={}, headers=headers))
    assert asr["status"] == "succeeded" and asr["result"]["words"] == len(WORDS)
    assert client.get(path, headers=headers).json() == stored
    op = {"ops": [{"op": "delete_range", "start_ms": 650, "end_ms": 900}]}
    assert client.post(f"{project}/edits", json=op, headers=headers).status_code == 200
    assert client.get(path, headers=headers).json() == stored
    assert project_points(p["id"]) == [(0, "Open"), (650, "Return"), (3730, "Silent tail")]
    assert client.post(f"{project}/edits/undo", headers=headers).status_code == 200
    assert project_points(p["id"]) == [(m["source_ms"], m["label"]) for m in source]
    assert client.get(path, headers=headers).json() == stored


def test_job_backed_master_must_be_ready_owned_and_retained(client, make_tenant):
    owner, headers = make_tenant()
    foreign, _ = make_tenant()
    with session_scope() as db:
        job = Job(
            tenant_id=UUID(owner),
            kind="studio_render",
            topic="Sound",
            status=JobStatus.SUCCEEDED,
            result={"file": "output.m4a", "duration_ms": 150},
        )
        db.add(job)
        db.flush()
        p = StudioProject(tenant_id=UUID(owner), name="Sound", source_job_id=job.id)
        db.add(p)
        db.flush()
        path = f"/v1/studio/projects/{p.id}/markers"
        job_id = job.id
    revision = client.get(path, headers=headers).json()["revision"]
    assert put(client, path, headers, revision, [marker(149, "Last sample")]).status_code == 200
    assert put(client, path, headers, revision, [marker(150, "End")]).status_code == 422
    for attrs in ({"tenant_id": UUID(foreign)}, {"status": JobStatus.FAILED}, {"purged_at": utcnow()}):
        with session_scope() as db:
            job = db.get(Job, job_id)
            job.tenant_id, job.status = UUID(owner), JobStatus.SUCCEEDED
            for key, value in attrs.items():
                setattr(job, key, value)
        assert client.get(path, headers=headers).status_code == 409
