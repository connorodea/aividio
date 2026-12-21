from uuid import UUID

import pytest

from video_studio.db import Job, JobStatus, StudioProject, StudioProjectSource, Upload, UploadStatus, session_scope

pytestmark = pytest.mark.db


def test_two_named_compositions_from_existing_assets(client, make_tenant):
    tenant, auth = make_tenant()
    _, stranger = make_tenant()
    with session_scope() as db:
        uploads = [
            Upload(
                tenant_id=UUID(tenant),
                filename=name + ".mp4",
                size_bytes=128,
                duration_ms=1000,
                status=UploadStatus.READY,
                has_audio=True,
            )
            for name in ("first", "second")
        ]
        db.add_all(uploads)
        db.flush()
        project = StudioProject(
            tenant_id=UUID(tenant),
            name="Original",
            upload_id=uploads[0].id,
            duration_ms=1000,
            transcript={"words": [["alpha", 0, 450]]},
        )
        db.add(project)
        db.flush()
        for u in uploads:
            db.add(StudioProjectSource(project_id=project.id, upload_id=u.id, name=u.filename))
        second = uploads[1]
        db.add(
            Job(
                tenant_id=UUID(tenant),
                kind="studio_import",
                topic="Project media import",
                options={"reserved_project_id": str(project.id)},
                status=JobStatus.SUCCEEDED,
                result={
                    "project_id": str(project.id),
                    "source_asset_ids": {second.filename: str(second.id)},
                    "source_transcripts": {second.filename: {"words": [["beta", 50, 500]]}},
                },
            )
        )
        pid = str(project.id)
    route = "/v1/descript/jobs/import/project_media"
    names = ["Forward", "Reverse"]
    body = {
        "project_id": pid,
        "add_compositions": [
            {"name": n, "clips": [{"media": x + ".mp4"} for x in order]}
            for n, order in zip(names, [("first", "second"), ("second", "first")], strict=True)
        ],
    }
    headers = {**auth, "Idempotency-Key": "two-cuts"}
    create = client.post(route, json=body, headers=headers)
    assert create.status_code == 201, create.text
    assert client.post(route, json=body, headers=headers).json() == create.json()
    assert (
        client.post(route, json=body | {"add_compositions": body["add_compositions"][:1]}, headers=headers).status_code
        == 409
    )
    assert client.post(route, json=body, headers=stranger).status_code == 404
    detail = client.get("/v1/descript/projects/" + pid, headers=auth).json()
    cuts = {item["name"]: item["id"] for item in detail["compositions"]}
    assert set(cuts) == {"Original", *names}
    assert len(set(cuts.values())) == 3
    poll = client.get("/v1/descript/jobs/" + create.json()["job_id"], headers=auth)
    assert {c["name"]: c["id"] for c in poll.json()["result"]["created_compositions"]} == {n: cuts[n] for n in names}
    for name, expected in [("Original", "alpha"), ("Forward", "alpha beta"), ("Reverse", "beta alpha")]:
        payload = {"project_id": pid, "format": "txt", "composition_id": cuts[name]}
        result = client.post("/v1/descript/export/transcript", json=payload, headers=auth)
        assert result.headers["X-Composition-Id"] == cuts[name]
        assert result.text.strip() == expected
        assert client.post("/v1/descript/export/transcript", json=payload, headers=stranger).status_code == 403


def test_named_compositions_publish_atomically_and_keep_scope(client, make_tenant):
    tenant, headers = make_tenant()
    other_tenant, other_headers = make_tenant()
    projects = []
    for tid, filename in [(tenant, "owned.mp4"), (other_tenant, "foreign.mp4")]:
        with session_scope() as db:
            upload = Upload(
                tenant_id=UUID(tid),
                filename=filename,
                size_bytes=24,
                status=UploadStatus.READY,
                has_audio=False,
                duration_ms=1000,
            )
            db.add(upload)
            db.flush()
            project = StudioProject(tenant_id=UUID(tid), name="Default", upload_id=upload.id, duration_ms=1000)
            db.add(project)
            db.flush()
            projects.append(str(project.id))
    url = "/v1/descript/jobs/import/project_media"
    item = {"name": "Valid", "clips": [{"media": "owned.mp4"}]}
    body = {
        "project_id": projects[0],
        "add_compositions": [item, {"name": "Foreign", "clips": [{"media": "foreign.mp4"}]}],
    }
    assert client.post(url, json=body, headers=headers).status_code == 400
    assert len(client.get("/v1/descript/projects/" + projects[0], headers=headers).json()["compositions"]) == 1
    assert client.post(url, json=body | {"add_compositions": [item, item]}, headers=headers).status_code == 409
    assert (
        client.post(url, json=body | {"add_compositions": [item | {"name": "Default"}]}, headers=headers).status_code
        == 409
    )
    assert client.post(url, json=body | {"add_compositions": [item]}, headers=headers).status_code == 201
    detail = client.get("/v1/descript/projects/" + projects[0], headers=headers).json()
    named = next(c["id"] for c in detail["compositions"] if c["name"] == "Valid")
    wrong = {"project_id": projects[1], "composition_id": named, "format": "txt"}
    assert client.post("/v1/descript/export/transcript", json=wrong, headers=other_headers).status_code == 400
    for ref in (named[:5], f"http://testserver/projects/{projects[0]}?composition={named}"):
        local = client.post(
            "/v1/descript/export/transcript",
            json={**wrong, "project_id": projects[0], "composition_id": ref},
            headers=headers,
        )
        assert local.status_code == 200 and local.headers["X-Composition-Id"] == named


def test_snapshot_races_timing_and_deletion(client, make_tenant):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import select

    from video_studio.db import StudioNamedComposition

    tenant, auth = make_tenant()
    with session_scope() as db:
        asset = Upload(
            tenant_id=UUID(tenant),
            filename="speech.mp4",
            size_bytes=50,
            has_audio=True,
            duration_ms=1070,
            status=UploadStatus.READY,
        )
        db.add(asset)
        db.flush()
        project = StudioProject(tenant_id=UUID(tenant), name="Main", duration_ms=1070, upload_id=asset.id)
        db.add(project)
        db.flush()
        pid, aid = project.id, asset.id
    path = "/v1/descript/jobs/import/project_media"

    def body(name, **clip):
        return {
            "project_id": str(pid),
            "add_compositions": [{"name": name, "clips": [{"media": "speech.mp4", **clip}] * 2}],
        }

    missing = client.post(path, headers=auth, json=body("Two"))
    assert missing.status_code == 409 and "transcript" in missing.text
    mute = client.post(path, headers=auth, json=body("Mute", mute=True))
    assert mute.status_code == 201
    with session_scope() as db:
        db.get_one(StudioProject, pid).transcript = {"words": [["word", 100, 250]], "speaker_labels": [0]}

    def simultaneous(name, keys):
        barrier = Barrier(2)

        def post(key):
            barrier.wait(timeout=15)
            return client.post(path, headers={**auth, "Idempotency-Key": key}, json=body(name))

        with ThreadPoolExecutor(max_workers=2) as workers:
            return list(workers.map(post, keys))

    first, second = simultaneous("Two", ["same", "same"])
    assert first.status_code == second.status_code == 201 and first.json() == second.json()
    assert sorted(r.status_code for r in simultaneous("Three", ["different-A", "different-B"])) == [201, 409]
    with session_scope() as db:
        p = db.get_one(StudioProject, pid)
        p.transcript = {"words": [["changed", 0, 100]]}
        named = db.scalar(
            select(StudioNamedComposition).where(
                StudioNamedComposition.project_id == pid, StudioNamedComposition.name == "Two"
            )
        )
        cutid = str(named.id)
        assert named.transcript["words"] == [["word", 100, 250], ["word", 1167, 1317]]
        assert named.transcript["speaker_labels"] == [0, 0] and named.duration_ms == 2133
        assert (
            db.scalar(
                select(StudioNamedComposition).where(
                    StudioNamedComposition.project_id == pid, StudioNamedComposition.name == "Mute"
                )
            ).transcript["words"]
            == []
        )
        # Populate the limit without 97 API round trips. Admission and the conflict run against PostgreSQL.
        for i in range(97):
            db.add(
                StudioNamedComposition(
                    project_id=pid,
                    name=f"existing-{i}",
                    graph=named.graph,
                    duration_ms=2133,
                    transcript=named.transcript,
                )
            )
    full = client.post(path, headers=auth, json=body("One more"))
    assert full.status_code == 409 and "100" in full.text
    assert client.delete("/v1/uploads/" + str(aid), headers=auth).status_code == 200
    doc = client.post(
        "/v1/descript/export/transcript",
        json={"project_id": str(pid), "composition_id": cutid, "format": "srt"},
        headers=auth,
    )
    assert doc.status_code == 200 and "changed" not in doc.text and "00:00:01,167" in doc.text
    assert client.delete("/v1/studio/projects/" + str(pid), headers=auth).status_code == 200
    with session_scope() as db:
        assert db.scalar(select(StudioNamedComposition).where(StudioNamedComposition.project_id == pid)) is None
