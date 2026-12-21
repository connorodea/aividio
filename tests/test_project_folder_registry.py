from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from uuid import UUID
from wave import open as open_wave

from sqlalchemy import delete, select, text, update

from video_studio.db import StudioProject, StudioProjectFolder, Tenant, session_scope, utcnow


def folder_state(tenant):
    with session_scope() as db:
        rows = db.scalars(select(StudioProjectFolder).where(StudioProjectFolder.tenant_id == tenant))
        return {
            r.path: (r.id, r.parent_path, r.direct_project_count, r.subtree_project_count, r.updated_at) for r in rows
        }


def create(tenant, path):
    with session_scope() as db:
        p = StudioProject(tenant_id=tenant, folder=path, name="Sample")
        db.add(p)
        db.flush()
        return p.id


def test_native_membership_identity_and_immediate_contents_timestamps(client, make_tenant):
    tid, h = make_tenant()
    tenant = UUID(tid)
    clip = BytesIO()
    with open_wave(clip, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(64000))
    source = client.post(
        "/v1/studio/media",
        headers=h,
        files={"file": ("clip.wav", clip.getvalue(), "audio/wav")},
        data={"folder": "/Film/Day/Audio"},
    )
    assert source.status_code == 201, source.text
    pid = source.json()["id"]
    url = "/v1/studio/projects/" + pid
    before = folder_state(tenant)
    assert {path: state[1:4] for path, state in before.items()} == {
        "/Film": ("/", 0, 1),
        "/Film/Day": ("/Film", 0, 1),
        "/Film/Day/Audio": ("/Film/Day", 1, 1),
    }
    assert client.patch(url, headers=h, json={"name": "New title"}).status_code == 200
    assert folder_state(tenant) == before
    other = client.post(
        "/v1/studio/projects",
        headers=h,
        json={"upload_id": source.json()["upload_id"], "folder": "/Film/Day/Audio"},
    )
    assert other.status_code == 201, other.text
    two = folder_state(tenant)
    assert two["/Film/Day/Audio"][4] > before["/Film/Day/Audio"][4]
    assert two["/Film/Day"][4] == before["/Film/Day"][4]
    assert two["/Film"][4] == before["/Film"][4]
    assert client.patch(url, headers=h, json={"folder": "/Film/Day/Art"}).status_code == 200
    split = folder_state(tenant)
    assert split["/Film/Day"][4] > two["/Film/Day"][4]
    assert split["/Film"][4] == two["/Film"][4]
    # Both child folders are already visible. Moving between them without hiding either
    # changes their direct contents; the parent keeps the same set of child folders.
    another = create(tenant, "/Film/Day/Art")
    assert client.patch(url, headers=h, json={"folder": "/Film/Day/Audio"}).status_code == 200
    same_children = folder_state(tenant)
    assert same_children["/Film/Day"][4] == split["/Film/Day"][4]
    with session_scope() as db:
        db.delete(db.get(StudioProject, another))
    merged = folder_state(tenant)
    assert merged["/Film/Day/Art"][2:4] == (0, 0) and merged["/Film/Day"][4] > same_children["/Film/Day"][4]
    assert client.delete(url, headers=h).status_code == 200
    assert client.delete("/v1/studio/projects/" + other.json()["id"], headers=h).status_code == 200
    empty = folder_state(tenant)
    assert all(row[2:4] == (0, 0) for row in empty.values())
    assert empty["/Film"][4] > before["/Film"][4]
    assert (
        client.post(
            "/v1/studio/projects",
            headers=h,
            json={"upload_id": source.json()["upload_id"], "folder": "/Film/Day/Audio"},
        ).status_code
        == 201
    )
    restored = folder_state(tenant)
    for path in before:
        assert restored[path][0] == before[path][0] and restored[path][2:4] == before[path][2:4]
        assert restored[path][4] > empty[path][4]


def test_raw_writes_rollback_tenant_cascade_and_archive_restore(make_tenant):
    a, b = (UUID(make_tenant()[0]) for _ in range(2))
    p = create(a, "/Cut_1/Mix")
    create(b, "/Cut_1/Mix")
    original = folder_state(a)
    other = folder_state(b)
    assert original["/Cut_1"][0] != other["/Cut_1"][0]
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(folder="/Never/Committed"))
        db.rollback()
    assert folder_state(a) == original
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(transcript={"words": []}, edl=None))
    assert folder_state(a) == original
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(deleted_at=utcnow()))
    archived = folder_state(a)
    assert archived["/Cut_1"][2:4] == (0, 0)
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(folder="/Else/Hidden"))
    assert folder_state(a) == archived
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(folder="/Cut_1", deleted_at=None))
    full = folder_state(a)
    assert full["/Cut_1"][0] == original["/Cut_1"][0] and full["/Cut_1"][2:4] == (1, 1)
    with session_scope() as db:
        db.execute(update(StudioProject).where(StudioProject.id == p).values(tenant_id=b))
    assert folder_state(a)["/Cut_1"][2:4] == (0, 0)
    combined = folder_state(b)
    assert combined["/Cut_1"][2:4] == (1, 2) and combined["/Cut_1"][4] > other["/Cut_1"][4]
    with session_scope() as db:
        db.execute(delete(Tenant).where(Tenant.id == b))
    assert folder_state(b) == {} and folder_state(a)["/Cut_1"][0] == original["/Cut_1"][0]


def test_concurrent_creations_opposite_moves_and_archives(make_tenant):
    owner = UUID(make_tenant()[0])
    party = 8
    left, right = "/Play/Left/A", "/Play/Right/B"

    def together(write):
        barrier = Barrier(party)

        def operate(i):
            with session_scope() as db:
                db.execute(text("SET LOCAL lock_timeout = '6s'"))
                db.execute(text("SET LOCAL statement_timeout = '12s'"))
                barrier.wait(timeout=15)
                return write(db, i)

        with ThreadPoolExecutor(max_workers=party) as pool:
            return list(pool.map(operate, range(party)))

    def insert(db, i):
        project = StudioProject(tenant_id=owner, name=f"Project {i}", folder=left)
        db.add(project)
        db.flush()
        return project.id

    def move(db, i, path):
        db.execute(update(StudioProject).where(StudioProject.id == ids[i]).values(folder=path))

    ids = together(insert)
    first = folder_state(owner)
    assert first[left][2:4] == (8, 8) and first["/Play"][2:4] == (0, 8)
    together(lambda db, i: move(db, i, right if i % 2 else left))
    split = folder_state(owner)
    names = {path: row[0] for path, row in split.items()}
    assert len(set(names.values())) == 5
    assert split[left][2:4] == split[right][2:4] == (4, 4)
    for turn in range(3):
        together(lambda db, i, turn=turn: move(db, i, right if (turn + i) % 2 == 0 else left))
        state = folder_state(owner)
        assert {p: v[0] for p, v in state.items()} == names
        assert state["/Play"][2:4] == (0, 8)
        assert state[left][2:4] == state[right][2:4] == (4, 4)
        assert state["/Play/Left"][2:4] == state["/Play/Right"][2:4] == (0, 4)
    together(
        lambda db, i: db.execute(update(StudioProject).where(StudioProject.id == ids[i]).values(deleted_at=utcnow()))
    )
    assert all(row[2:4] == (0, 0) for row in folder_state(owner).values())
    create(owner, right)
    restored = folder_state(owner)
    assert {p: v[0] for p, v in restored.items()} == names
    assert restored[right][2:4] == (1, 1) and restored["/Play"][2:4] == (0, 1)
