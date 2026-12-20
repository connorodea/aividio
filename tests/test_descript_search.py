"""Mounted compatibility search against real PostgreSQL projects, cuts, and uploads."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from video_studio.db import Job, JobStatus, StudioProject, StudioProjectSource, Upload, UploadStatus, session_scope
from video_studio.edit_ops import Edl, Segment

PATH = "/v1/descript/search"
DAY = datetime(2026, 8, 1, tzinfo=UTC)
END = DAY + timedelta(days=1, microseconds=-1)


def test_served_search_contract(client):
    spec = client.get("/openapi.json").json()
    operation = spec["paths"][PATH]["get"]
    assert operation["operationId"] == "search"
    assert set(operation["responses"]) == {"200", "400", "401", "403", "429"}
    assert {p["name"] for p in operation["parameters"] if p["in"] == "query"} == {
        "query",
        "updated_after",
        "updated_before",
        "owner",
        "type",
        "match",
        "sort",
        "limit",
    }
    schemas = spec["components"]["schemas"]
    assert set(schemas["ProjectHit"]["required"]) == {"type", "project_id", "name", "updated_at", "url"}
    assert {"type", "asset_id", "location", "name", "updated_at", "url"} <= set(schemas["MediaHit"]["required"])
    assert schemas["MediaHit"]["properties"]["url"]["format"] == "uri"
    assert set(schemas["ProjectFolderHit"]["required"]) == {"type", "folder_id", "name", "updated_at", "url"}
    assert set(schemas["LibraryFolderHit"]["required"]) == {
        "type",
        "folder_id",
        "name",
        "location",
        "updated_at",
        "url",
    }


def project(owner, name, updated=DAY, **fields):
    project_id = uuid4()
    with session_scope() as db:
        db.add(StudioProject(id=project_id, tenant_id=UUID(owner), name=name, updated_at=updated, **fields))
    return str(project_id)


def upload(owner, name, status=UploadStatus.READY, completed=DAY, **fields):
    asset_id = uuid4()
    with session_scope() as db:
        db.add(
            Upload(
                id=asset_id,
                tenant_id=UUID(owner),
                filename=name,
                status=status,
                size_bytes=100,
                created_at=DAY,
                completed_at=completed,
                **fields,
            )
        )
    return asset_id


def results(client, headers, term, **params):
    response = client.get(PATH, params={"query": term, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["results"]


def test_project_folder_search_uses_live_leaf_names_and_structural_dates(client, make_tenant):
    owner, headers = make_tenant()
    foreign, other = make_tenant()
    project(owner, "Opening", folder="/Pocket File Lab/ZIP/Audio")
    project(owner, "Audio interview", folder="/Pocket File Lab/JPEG/Audio")
    project(foreign, "Foreign recording", folder="/Audio")
    hits = results(client, headers, "aUdio", type="project_folder")
    assert len(hits) == 2 and len({hit["folder_id"] for hit in hits}) == 2
    for hit in hits:
        assert hit["name"] == "Audio"
        assert set(hit) == {"type", "folder_id", "name", "url", "updated_at"}
        assert hit["url"] == f"http://testserver/project-folders/{hit['folder_id']}"
        same_time = results(client, headers, "audio", updated_after=hit["updated_at"], updated_before=hit["updated_at"])
        assert hit in same_time
    assert len(results(client, other, "audio", type="project_folder")) == 1
    assert {hit["type"] for hit in results(client, headers, "audio")} == {"project", "project_folder"}
    assert [h["name"] for h in results(client, headers, "pocket", type="project_folder")] == ["Pocket File Lab"]
    assert results(client, headers, "audio", type="project_folder", match="content") == []


def test_project_folder_opener_pages_direct_members_and_keeps_identity(client, make_tenant):
    owner, headers = make_tenant()
    _, foreign = make_tenant()
    first = project(owner, "First", folder="/Film")
    second = project(owner, "Second", folder="/Film")
    nested = project(owner, "Nested", folder="/Film/Audio/Final")
    project(owner, "Different", folder="/Filmstrip")
    hit = results(client, headers, "Film", type="project_folder")[0]
    endpoint = "/v1/studio/project-folders/" + hit["folder_id"]
    page = client.get(endpoint, headers=headers, params={"limit": 2}).json()
    assert page["name"] == "Film" and page["path"] == "/Film" and page["id"] == hit["folder_id"]
    (child,) = page["folders"]
    assert (child["name"], child["path"]) == ("Audio", "/Film/Audio")
    assert page["projects"] == [{"id": first, "name": "First"}]
    cursor = page["next_cursor"]
    rest = client.get(endpoint, headers=headers, params={"limit": 2, "cursor": cursor}).json()
    assert rest["folders"] == [] and rest["projects"] == [{"id": second, "name": "Second"}]
    assert rest["next_cursor"] is None
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint, headers=foreign).status_code == 404
    child_endpoint = "/v1/studio/project-folders/" + child["id"]
    assert client.get(child_endpoint, headers=headers, params={"cursor": cursor}).status_code == 400
    assert client.get(endpoint, headers=headers, params={"cursor": "invalid"}).status_code == 400
    assert (
        client.patch(f"/v1/studio/projects/{nested}", headers=headers, json={"folder": "/Elsewhere"}).status_code == 200
    )
    assert client.get(child_endpoint, headers=headers).status_code == 404
    assert (
        client.patch(f"/v1/studio/projects/{nested}", headers=headers, json={"folder": "/Film/Audio"}).status_code
        == 200
    )
    assert client.get(child_endpoint, headers=headers).json()["projects"] == [{"id": nested, "name": "Nested"}]


def test_rank_current_content_and_scope(client, make_tenant):
    owner, headers = make_tenant()
    outsider, other = make_tenant()
    exact = project(owner, "Cut")
    prefix = project(owner, "Cut list")
    interior = project(owner, "First cut")
    words = {"words": [["Outtake", 0, 100], ["Cut", 200, 300], ["together.", 300, 450]], "model": "private-marker"}
    content = project(owner, "Transcript", transcript=words, edl=Edl(500, (Segment(200, 500, 0),), ()).to_json())
    foreign = project(outsider, "Cut")
    project(owner, "Cut removed", deleted_at=DAY)
    assert [r["project_id"] for r in results(client, headers, "cuT")] == [exact, prefix, interior, content]
    assert [r["project_id"] for r in results(client, other, "cut")] == [foreign]
    assert results(client, headers, "CUT together", match="content") == [
        {
            "type": "project",
            "project_id": content,
            "name": "Transcript",
            "updated_at": "2026-08-01T00:00:00Z",
            "url": f"http://testserver/projects/{content}",
        }
    ]
    for word in ("outtake", "private-marker", "words", "450"):
        assert results(client, headers, word, match="content") == []
    assert [r["project_id"] for r in results(client, headers, "cut", match=["name", "content"], limit=2)] == [
        exact,
        prefix,
    ]
    assert client.get(PATH, params={"query": "cut"}).status_code == 401


def test_ready_attached_source_ids_dates_and_mixed_media_filters(client, make_tenant):
    owner, headers = make_tenant()
    outsider, _ = make_tenant()
    assets = [
        upload(owner, "Day-audio.WAV", completed=END, duration_ms=1250),
        upload(owner, "Day-video.mp4", completed=None, duration_ms=4000),
        upload(owner, "Day-still.jpg", duration_ms=0),
    ]
    ids = [project(owner, "Takes", updated=END + timedelta(days=2), upload_id=a) for a in assets]
    project(owner, "Unready", upload_id=upload(owner, "Day-pending.wav", status=UploadStatus.PENDING))
    project(owner, "Removed source", upload_id=upload(owner, "Day-deleted.wav", deleted_at=DAY))
    project(owner, "Foreign source", upload_id=upload(outsider, "Day-foreign.wav"))
    project(outsider, "Foreign project", upload_id=assets[0])
    project(owner, "Removed project", upload_id=assets[0], deleted_at=DAY)
    upload(owner, "Day-unattached.wav")
    hit = results(client, headers, "Day", type="audio", updated_after="2026-08-01", updated_before="2026-08-01")
    assert hit == [
        {
            "type": "audio",
            "asset_id": str(assets[0]),
            "project_id": ids[0],
            "name": "Day-audio.WAV",
            "location": "project",
            "duration": 1.25,
            "updated_at": "2026-08-01T23:59:59.999999Z",
            "url": f"http://testserver/projects/{ids[0]}?asset={assets[0]}",
        }
    ]
    mixed = results(client, headers, "Day", type=["image", "video", "video"], match="name")
    assert {r["asset_id"] for r in mixed} == {str(assets[1]), str(assets[2])}
    assert "duration" not in next(r for r in mixed if r["type"] == "image")
    assert len(results(client, headers, "Day")) == 3


def test_retained_originals_link_to_the_exact_owned_source(client, make_tenant):
    owner, headers = make_tenant()
    outsider, foreign_headers = make_tenant()
    master = upload(owner, "generated-master.mp4")
    first = upload(owner, "source-A.mov", duration_ms=1750)
    second = upload(owner, "source-B.wav", duration_ms=2500)
    pending = upload(owner, "not-ready.wav", status=UploadStatus.PENDING)
    deleted = upload(owner, "deleted.wav", deleted_at=DAY)
    foreign = upload(outsider, "foreign.wav")
    reserved = upload(owner, "reserved.wav")
    combined = project(owner, "Assembly", upload_id=master)
    reused = project(owner, "Alternate")
    removed = project(owner, "Discarded", deleted_at=DAY)
    deleted_only = project(owner, "Lost original")
    first_name, second_name = "Reels/Take 01.mov", "Field/Take 02.wav"
    with session_scope() as db:
        job = Job(tenant_id=UUID(owner), kind="owned_composition", topic="qualification")
        db.add(job)
        db.flush()
        fallback = Job(
            tenant_id=UUID(owner),
            kind="video",
            topic="Older import",
            status=JobStatus.SUCCEEDED,
            result={"duration_ms": 3000},
        )
        db.add(fallback)
        db.flush()
        db.get(StudioProject, UUID(deleted_only)).source_job_id = fallback.id
        for pid, uid, name, reservation in (
            (combined, first, first_name, None),
            (combined, second, second_name, None),
            (combined, foreign, "Take foreign.wav", None),
            (combined, deleted, "Take deleted.wav", None),
            (combined, pending, "Take pending.wav", None),
            (combined, reserved, "Take reserved.wav", job.id),
            (removed, second, "Take hidden.wav", None),
            (deleted_only, deleted, "Take erased.wav", None),
            (reused, first, "Other alias.mov", None),
        ):
            db.add(StudioProjectSource(project_id=UUID(pid), upload_id=uid, name=name, pending_job_id=reservation))

    def source(pid, uid, auth=headers):
        return client.get(f"/v1/studio/projects/{pid}/sources/{uid}", headers=auth)

    hits = results(client, headers, "Take", type=["audio", "video"])
    detail = client.get(f"/v1/descript/projects/{combined}", headers=headers).json()
    assert set(detail["media_files"]) == {first_name, second_name} == {hit["name"] for hit in hits}
    assert len(hits) == 2
    for uid, name, kind, duration in [(first, first_name, "video", 1.75), (second, second_name, "audio", 2.5)]:
        hit = next(hit for hit in hits if hit["asset_id"] == str(uid))
        assert (hit["name"], hit["type"], hit["project_id"], hit["duration"]) == (name, kind, combined, duration)
        assert hit["url"] == f"http://testserver/projects/{combined}?asset={uid}"
        assert source(combined, uid).json() == {"asset_id": str(uid), "name": name, "type": kind, "duration": duration}
    assert source(reused, first).json()["name"] == "Other alias.mov"
    assert source(reused, second).status_code == 404
    assert source(removed, second).status_code == 404
    assert client.get(f"/v1/descript/projects/{deleted_only}", headers=headers).json()["media_files"] == {}
    assert source(combined, first, foreign_headers).status_code == 404
    assert source(combined, first, {}).status_code == 401
    for uid in [master, foreign, deleted, pending, reserved]:
        assert source(combined, uid).status_code == 404
    for hidden in ("source-A", "source-B", "generated-master"):
        assert results(client, headers, hidden) == []
    assert results(client, foreign_headers, "Take") == []


def test_no_recovered_originals_never_turn_the_rendered_master_into_a_search_hit(client, make_tenant):
    owner, headers = make_tenant()
    master = upload(owner, "composition.mp4")
    compiled = project(owner, "Assembly", upload_id=master)
    original = upload(owner, "composition.mp4")
    ordinary = project(owner, "Untouched", upload_id=original)
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=UUID(owner),
                topic="historic assembly",
                kind="owned_composition",
                status=JobStatus.SUCCEEDED,
                options={"project_id": compiled},
                result={"project_id": compiled, "master_upload_id": str(master)},
            )
        )
    assert client.get(f"/v1/descript/projects/{compiled}", headers=headers).json()["media_files"] == {}
    assert client.get(f"/v1/studio/projects/{compiled}/sources/{master}", headers=headers).status_code == 404
    hits = results(client, headers, "composition.mp4", type="video")
    assert [(r["asset_id"], r["project_id"]) for r in hits] == [(str(original), ordinary)]


def test_inclusive_utc_dates_sort_limit_and_ties(client, make_tenant):
    owner, headers = make_tenant()
    before = project(owner, "Episode", updated=DAY - timedelta(microseconds=1))
    ties = sorted(project(owner, "Episode", updated=DAY) for _ in range(2))
    end = project(owner, "Episode", updated=END)
    after = project(owner, "Episode", updated=END + timedelta(microseconds=1))
    window = {"updated_after": "2026-08-01", "updated_before": "2026-08-01"}
    assert [r["project_id"] for r in results(client, headers, "Episode", **window, sort="oldest")] == [*ties, end]
    assert [r["project_id"] for r in results(client, headers, "Episode", sort="newest")] == [after, end, *ties, before]
    for stamp in ("2026-08-01T00:00:00", "2026-07-31T19:00:00-05:00", "2026-08-01T00:00:00Z"):
        hits = results(client, headers, "Episode", updated_after=stamp, updated_before=stamp, limit=1)
        assert [r["project_id"] for r in hits] == ties[:1]
    with session_scope() as db:
        db.add_all(StudioProject(tenant_id=UUID(owner), name="Bulk hit") for _ in range(105))
    assert len(results(client, headers, "Bulk hit")) == 30
    assert len(results(client, headers, "Bulk hit", limit=100)) == 100


def test_literal_characters_and_different_match_kinds(client, make_tenant):
    owner, headers = make_tenant()
    project(owner, "50%_off")
    project(owner, "50XXoff", transcript={"words": [["50%_off", 0, 100], [r"A\B", 110, 200]]})
    for kind in ("name", "content"):
        assert len(results(client, headers, "%_", match=kind)) == 1
    assert len(results(client, headers, r"A\B", match="content")) == 1
    assert results(client, headers, "missing") == []


def test_ascii_query_matches_unicode_lowercase_on_c_locale_postgres(client, make_tenant):
    owner, headers = make_tenant()
    kit = project(owner, "Kit")
    dotted = project(owner, "İstanbul")
    assert [r["project_id"] for r in results(client, headers, "kit")] == [kit]
    assert {r["project_id"] for r in results(client, headers, "i")} == {kit, dotted}
    assert results(client, headers, "istanbul") == []


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({}, 400),
        ({"query": "   "}, 400),
        ({"query": "a\0"}, 400),
        ({"type": "layout_pack"}, 400),
        ({"owner": [str(uuid4()), str(uuid4())]}, 400),
        ({"owner": "bad-id"}, 400),
        ({"match": "visual"}, 403),
        ({"match": ["name", "visual"]}, 400),
        ({"updated_before": "2026-02-30"}, 400),
        ({"updated_after": "2026-08-01X10:00:00"}, 400),
        ({"updated_after": "2026-08-02", "updated_before": "2026-08-01"}, 400),
        ({"updated_after": "0001-01-01T00:00:00+01:00"}, 400),
        ({"limit": 101}, 400),
        ({"limit": 0}, 400),
        ({"type": "other"}, 400),
        ({"sort": "unknown"}, 400),
    ],
)
def test_bad_or_unavailable_filters(client, make_tenant, params, code):
    _, headers = make_tenant()
    response = client.get(PATH, params={"query": "x", **params} if params else {}, headers=headers)
    assert response.status_code == code
    assert response.json()["error"] == ("forbidden" if code == 403 else "invalid_input")


@pytest.mark.parametrize("kinds", [["media_library_folder"], ["audio", "video"]])
def test_content_only_search_skips_types_without_composition_text(client, make_tenant, kinds):
    _, headers = make_tenant()
    assert results(client, headers, "anything", type=kinds, match="content") == []


def test_ready_library_media_share_the_project_search_order_and_visibility(client, make_tenant):
    from tests.test_descript_drive_media import image_bytes
    from video_studio.config import get_settings
    from video_studio.media_library import RightsAttestation, delete_media_item, upload_library_media

    owner, auth = make_tenant()
    outsider, other = make_tenant()
    settings = get_settings()
    name = "Été 100%_blue.png"

    def store(tenant, when):
        return upload_library_media(
            settings.data_dir,
            tenant_id=tenant,
            category="image",
            filename=name,
            data=image_bytes(),
            attestation=RightsAttestation(True, "Studio editor", DAY),
            now=when,
        )

    library = store(owner, DAY)
    foreign = store(outsider, DAY)
    removed = store(owner, END)
    delete_media_item(settings.data_dir, owner, removed.media_id)
    attached = upload(owner, name)
    project_id = project(owner, "Story", upload_id=attached)
    hits = results(client, auth, "été 100%_b", type="image")
    assert len(hits) == 2
    assert hits[0] == {
        "type": "image",
        "asset_id": str(library.media_id),
        "name": name,
        "location": "media_library",
        "updated_at": "2026-08-01T00:00:00Z",
        "url": f"{settings.web_origin}/library/{library.media_id}",
    }
    assert hits[1]["project_id"] == project_id and hits[1]["asset_id"] == str(attached)
    assert results(client, auth, "été", type="audio") == []
    assert results(client, auth, "été", updated_after="2026-08-02") == []
    assert results(client, auth, "été", updated_before="2026-08-01", limit=1) == [hits[0]]
    assert results(client, auth, "été", match="content") == []
    spoken = project(owner, "City", transcript={"words": [["Été", 0, 100]]})
    named = project(owner, "Été diaries")
    assert {r["project_id"] for r in results(client, auth, "été", type="project")} == {spoken, named}
    assert [r["asset_id"] for r in results(client, other, "%_b")] == [str(foreign.media_id)]
    assert (
        client.get(f"/v1/studio/drive-media/assets/{library.media_id}/content", headers=auth).content == image_bytes()
    )
    assert client.get(f"/v1/studio/drive-media/assets/{library.media_id}/content", headers=other).status_code == 404
