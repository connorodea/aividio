"""GraphQL channels slice: channel profiles and publications through the REST handlers."""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

import video_studio.api  # noqa: F401  (loads the app before its routers)
from video_studio.config import get_settings
from video_studio.db import ChannelProfile, Job, JobStatus, session_scope
from video_studio.storage import job_dir

pytestmark = pytest.mark.db

CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22
CHANNEL_FIELDS = "id slug name version youtubeChannelId credential config createdAt updatedAt"
PUB_FIELDS = (
    "id channelId jobId platform state metadata metadataVersion artifactSha256 approvedMetadataVersion approvedAt"
    " publishAt publishAtLocal displayTimezone externalVideoId postUrl hasUploadSession attempts nextAttemptAt"
    " lastError lastErrorKind createdAt updatedAt"
)


def gql(client, headers, query, variables=None):
    return client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)


def _data(r, field):
    body = r.json()
    assert "errors" not in body, body
    return body["data"][field]


def _code(r):
    return r.json()["errors"][0]["extensions"]["code"]


def _channel(client, headers, slug=None, yt=CH_A):
    body = {"slug": slug or f"ch-{uuid.uuid4().hex[:6]}", "name": "Ops", "youtube_channel_id": yt}
    r = client.post("/v1/channels", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _passing_scorecard(directory, job_id):
    """A passing scorecard for this job's current file: the publish gate (VS-15-007) opens for it."""
    sha = hashlib.sha256((directory / "output.mp4").read_bytes()).hexdigest()
    card = {
        "schema": 1,
        "job_id": str(job_id),
        "status": "pass",
        "output_sha256": sha,
        "defects": [],
        "human_verdict": {"verdict": "pending", "note": "", "at": None},
    }
    (directory / "scorecard.json").write_text(json.dumps(card))


def _job(tenant_id, channel_id, *, scored=True):
    with session_scope() as db:
        job = Job(
            tenant_id=uuid.UUID(tenant_id),
            topic="Automate invoice reminders",
            status=JobStatus.SUCCEEDED,
            channel_profile_id=uuid.UUID(channel_id),
        )
        db.add(job)
        db.flush()
        job_id = job.id
    directory = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), job_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "output.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + uuid.uuid4().bytes * 64)
    if scored:
        _passing_scorecard(directory, job_id)
    return str(job_id)


def _publication(client, tenant_id, headers, channel_id, *, scored=True):
    r = client.post("/v1/publications", json={"job_id": _job(tenant_id, channel_id, scored=scored)}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _camel(name):
    head, *rest = name.split("_")
    return head + "".join(p.title() for p in rest)


def _same(got, rest):
    """GraphQL output equals the REST JSON, key by key (datetimes compared as instants)."""
    for key, value in rest.items():
        other = got[_camel(key)]
        if key.endswith("_at") and value is not None:
            assert datetime.fromisoformat(other) == datetime.fromisoformat(value), key
        else:
            assert other == value, key


# ---- channels ----


def test_channel_matches_rest(client, make_tenant):
    _, h = make_tenant()
    ch = _channel(client, h)
    got = _data(
        gql(client, h, f"query($id: UUID!) {{ channel(id: $id) {{ {CHANNEL_FIELDS} }} }}", {"id": ch["id"]}), "channel"
    )
    _same(got, client.get(f"/v1/channels/{ch['id']}", headers=h).json())


def test_connected_channel_matches_rest(client, make_tenant):
    _, h = make_tenant()
    ch = _channel(client, h)
    bound_at = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    with session_scope() as db:
        profile = db.get(ChannelProfile, uuid.UUID(ch["id"]))
        profile.credential_sealed = "sealed-test-token"
        profile.credential_channel_id = CH_A
        profile.credential_bound_at = bound_at
    rest = client.get(f"/v1/channels/{ch['id']}", headers=h).json()
    assert rest["credential"]["connected"] is True and "bound_at" in rest["credential"]

    r = gql(client, h, f"query($id: UUID!) {{ channel(id: $id) {{ {CHANNEL_FIELDS} }} }}", {"id": ch["id"]})
    assert r.status_code == 200, r.text
    _same(_data(r, "channel"), rest)

    listed = _data(gql(client, h, f"{{ channels {{ {CHANNEL_FIELDS} }} }}"), "channels")
    _same(listed[0], rest)


def test_data_error_returns_invalid_and_keeps_session_usable(client, make_tenant):
    from graphql import GraphQLError

    from video_studio import channel_api
    from video_studio.gql.context import rest

    tid, h = make_tenant()
    q = (
        'mutation { ok: createChannel(slug: "clean-slug", name: "Clean") { id slug }'
        ' bad: createChannel(slug: "nul-slug", name: "x\\u0000y") { id } }'
    )
    r = gql(client, h, q)
    assert r.status_code == 200, r.text
    body = r.json()
    err = body["errors"][0]
    assert err["extensions"] == {"code": "INVALID", "status": 422}
    assert "cannot be stored" in err["message"]
    assert [c["slug"] for c in _data(gql(client, h, "{ channels { slug } }"), "channels")] == ["clean-slug"]

    # Direct check on a shared Session: after rest() catches DataError, subsequent queries on db still work.
    with session_scope() as db:
        with pytest.raises(GraphQLError) as exc_info:
            rest(
                channel_api.create_channel,
                channel_api.ChannelCreate(slug="nul-two", name="a\x00b"),
                uuid.UUID(tid),
                db,
            )
        assert exc_info.value.extensions == {"code": "INVALID", "status": 422}
        assert [c.slug for c in rest(channel_api.list_channels, uuid.UUID(tid), db)] == ["clean-slug"]


def test_channels_lists_this_tenant(client, make_tenant):
    _, h = make_tenant()
    a = _channel(client, h, "alpha")
    b = _channel(client, h, "beta")
    got = _data(gql(client, h, "{ channels { id slug } }"), "channels")
    assert [c["id"] for c in got] == [a["id"], b["id"]]


def test_channel_version(client, make_tenant):
    _, h = make_tenant()
    ch = _channel(client, h)
    q = "query($id: UUID!, $v: Int!) { channelVersion(id: $id, version: $v) { version config createdAt } }"
    got = _data(gql(client, h, q, {"id": ch["id"], "v": 1}), "channelVersion")
    assert got["version"] == 1 and got["config"] == ch["config"]
    assert _code(gql(client, h, q, {"id": ch["id"], "v": 9})) == "NOT_FOUND"


def test_create_channel(client, make_tenant):
    _, h = make_tenant()
    q = (
        "mutation($slug: String!, $name: String!, $yt: String, $config: JSON) {"
        " createChannel(slug: $slug, name: $name, youtubeChannelId: $yt, config: $config) { id slug name version"
        " youtubeChannelId config } }"
    )
    v = {"slug": "made-here", "name": "Made", "yt": CH_A, "config": {"timezone": "America/New_York"}}
    got = _data(gql(client, h, q, v), "createChannel")
    assert got["slug"] == "made-here" and got["version"] == 1 and got["youtubeChannelId"] == CH_A
    assert got["config"]["timezone"] == "America/New_York"
    assert client.get(f"/v1/channels/{got['id']}", headers=h).json()["name"] == "Made"
    assert _code(gql(client, h, q, v)) == "CONFLICT"
    bad = gql(client, h, q, {**v, "slug": "Not A Slug"})
    assert bad.json()["errors"][0]["extensions"]["code"] == "INVALID"


def test_update_channel(client, make_tenant):
    _, h = make_tenant()
    ch = _channel(client, h)
    q = (
        "mutation($id: UUID!, $name: String, $config: JSON) {"
        " updateChannel(id: $id, name: $name, config: $config) { name version youtubeChannelId config } }"
    )
    renamed = _data(gql(client, h, q, {"id": ch["id"], "name": "Renamed"}), "updateChannel")
    assert renamed["name"] == "Renamed" and renamed["version"] == 1 and renamed["youtubeChannelId"] == CH_A
    reconf = _data(gql(client, h, q, {"id": ch["id"], "config": {"timezone": "Europe/Berlin"}}), "updateChannel")
    assert reconf["version"] == 2 and reconf["config"]["timezone"] == "Europe/Berlin"
    clear = "mutation($id: UUID!) { updateChannel(id: $id, youtubeChannelId: null) { youtubeChannelId } }"
    assert _data(gql(client, h, clear, {"id": ch["id"]}), "updateChannel")["youtubeChannelId"] is None


def test_other_tenant_cannot_read_or_change_channel(client, make_tenant):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    ch = _channel(client, ha)
    assert _code(gql(client, hb, "query($id: UUID!) { channel(id: $id) { id } }", {"id": ch["id"]})) == "NOT_FOUND"
    ver = "query($id: UUID!) { channelVersion(id: $id, version: 1) { version } }"
    assert _code(gql(client, hb, ver, {"id": ch["id"]})) == "NOT_FOUND"
    assert ch["id"] not in [c["id"] for c in _data(gql(client, hb, "{ channels { id } }"), "channels")]
    q = 'mutation($id: UUID!) { updateChannel(id: $id, name: "stolen") { id } }'
    assert _code(gql(client, hb, q, {"id": ch["id"]})) == "NOT_FOUND"
    assert client.get(f"/v1/channels/{ch['id']}", headers=ha).json()["name"] == "Ops"


# ---- publications ----


def test_publication_matches_rest(client, make_tenant):
    tid, h = make_tenant()
    pub = _publication(client, tid, h, _channel(client, h)["id"])
    q = f"query($id: UUID!) {{ publication(id: $id) {{ {PUB_FIELDS} }} }}"
    got = _data(gql(client, h, q, {"id": pub["id"]}), "publication")
    _same(got, client.get(f"/v1/publications/{pub['id']}", headers=h).json())


def test_publications_filter(client, make_tenant):
    tid, h = make_tenant()
    a = _channel(client, h)
    b = _channel(client, h, yt=CH_B)
    pa = _publication(client, tid, h, a["id"])
    pb = _publication(client, tid, h, b["id"])
    every = _data(gql(client, h, "{ publications { id } }"), "publications")
    assert {p["id"] for p in every} == {pa["id"], pb["id"]}
    q = 'query($c: UUID) { publications(channelId: $c, state: "draft", platform: "youtube") { id platform } }'
    assert _data(gql(client, h, q, {"c": a["id"]}), "publications") == [{"id": pa["id"], "platform": "youtube"}]
    assert _data(gql(client, h, '{ publications(platform: "tiktok") { id } }'), "publications") == []
    assert _data(gql(client, h, '{ publications(platform: "x") { id } }'), "publications") == []
    assert _data(gql(client, h, '{ publications(platform: "linkedin") { id } }'), "publications") == []
    bad = gql(client, h, '{ publications(platform: "vimeo") { id } }').json()
    assert "unknown publication platform" in bad["errors"][0]["message"]
    none = _data(gql(client, h, '{ publications(state: "approved") { id } }'), "publications")
    assert none == []


def test_submit_and_approve_publication(client, make_tenant):
    tid, h = make_tenant()
    ch_id = _channel(client, h)["id"]
    pub = _publication(client, tid, h, ch_id)
    approve = (
        "mutation($id: UUID!, $v: Int!, $sha: String!) {"
        " approvePublication(id: $id, metadataVersion: $v, artifactSha256: $sha) { state approvedMetadataVersion } }"
    )
    v = {"id": pub["id"], "v": 1, "sha": pub["artifact_sha256"]}
    assert _code(gql(client, h, approve, v)) == "CONFLICT"
    submit = "mutation($id: UUID!) { submitPublication(id: $id) { state } }"
    assert _data(gql(client, h, submit, {"id": pub["id"]}), "submitPublication")["state"] == "awaiting_review"
    got = _data(gql(client, h, approve, v), "approvePublication")
    assert got == {"state": "approved", "approvedMetadataVersion": 1}

    # Publish gate (VS-15-007): without a passing scorecard, GraphQL approval returns CONFLICT just like REST.
    unscored = _publication(client, tid, h, ch_id, scored=False)
    assert _data(gql(client, h, submit, {"id": unscored["id"]}), "submitPublication")["state"] == "awaiting_review"
    blocked = gql(client, h, approve, {"id": unscored["id"], "v": 1, "sha": unscored["artifact_sha256"]})
    assert _code(blocked) == "CONFLICT"
    assert "scorecard" in blocked.json()["errors"][0]["message"]


def test_schedule_publication(client, make_tenant):
    tid, h = make_tenant()
    pub = _publication(client, tid, h, _channel(client, h)["id"])
    when = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0)
    q = (
        "mutation($id: UUID!, $at: DateTime) {"
        " schedulePublication(id: $id, publishAt: $at) { publishAt metadataVersion } }"
    )
    got = _data(gql(client, h, q, {"id": pub["id"], "at": when.isoformat()}), "schedulePublication")
    assert datetime.fromisoformat(got["publishAt"]) == when
    cleared = _data(gql(client, h, q, {"id": pub["id"], "at": None}), "schedulePublication")
    assert cleared["publishAt"] is None
    past = gql(client, h, q, {"id": pub["id"], "at": (when - timedelta(days=9)).isoformat()})
    assert "errors" in past.json()


def test_other_tenant_cannot_read_or_change_publication(client, make_tenant):
    tid, ha = make_tenant("a")
    _, hb = make_tenant("b")
    pub = _publication(client, tid, ha, _channel(client, ha)["id"])
    read = gql(client, hb, "query($id: UUID!) { publication(id: $id) { id } }", {"id": pub["id"]})
    assert _code(read) == "NOT_FOUND"
    assert _data(gql(client, hb, "{ publications { id } }"), "publications") == []
    submit = gql(client, hb, "mutation($id: UUID!) { submitPublication(id: $id) { id } }", {"id": pub["id"]})
    assert _code(submit) == "NOT_FOUND"
    assert client.get(f"/v1/publications/{pub['id']}", headers=ha).json()["state"] == "draft"

    assert client.post(f"/v1/publications/{pub['id']}/submit", headers=ha).status_code == 200
    approve = gql(
        client,
        hb,
        "mutation($id: UUID!, $sha: String!) {"
        " approvePublication(id: $id, metadataVersion: 1, artifactSha256: $sha) { id } }",
        {"id": pub["id"], "sha": pub["artifact_sha256"]},
    )
    assert _code(approve) == "NOT_FOUND"
    when = (datetime.now(UTC) + timedelta(days=3)).replace(microsecond=0).isoformat()
    sched = gql(
        client,
        hb,
        "mutation($id: UUID!, $at: DateTime) { schedulePublication(id: $id, publishAt: $at) { id } }",
        {"id": pub["id"], "at": when},
    )
    assert _code(sched) == "NOT_FOUND"
    after = client.get(f"/v1/publications/{pub['id']}", headers=ha).json()
    assert after["state"] == "awaiting_review" and after["publish_at"] is None
