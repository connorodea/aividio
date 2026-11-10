"""GraphQL jobs slice and the endpoint's shared behaviour (auth, errors, limits)."""

import uuid

import pytest
from sqlalchemy import select

from video_studio.db import ApiKey, session_scope, utcnow
from video_studio.ratelimit import LIMITS, Limit, MemoryRateLimiter

pytestmark = pytest.mark.db

JOB_FIELDS = "id topic template kind status stage progress attempts createdAt"


@pytest.fixture
def no_enqueue(monkeypatch):
    """Keep new jobs queued so they can still be cancelled."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


def gql(client, headers, query, variables=None):
    return client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)


def _job(client, headers, topic="graphql test"):
    r = client.post("/v1/jobs", json={"topic": topic}, headers=headers)
    assert r.status_code == 202, r.text
    return r.json()


def test_no_key_is_401(client):
    r = client.post("/v1/graphql", json={"query": "{ jobs { id } }"})
    assert r.status_code == 401


def test_job_matches_rest(client, make_tenant):
    _, h = make_tenant()
    job = _job(client, h)
    r = gql(client, h, f"query($id: UUID!) {{ job(id: $id) {{ {JOB_FIELDS} }} }}", {"id": job["id"]})
    assert r.status_code == 200, r.text
    got = r.json()["data"]["job"]
    rest = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert got["id"] == rest["id"] and got["topic"] == rest["topic"] and got["status"] == rest["status"]
    assert got["kind"] == rest["kind"] and got["attempts"] == rest["attempts"]


def test_other_tenant_cannot_read_or_cancel_job(client, make_tenant, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    job = _job(client, ha)
    r = gql(client, hb, "query($id: UUID!) { job(id: $id) { id } }", {"id": job["id"]})
    err = r.json()["errors"][0]
    assert err["extensions"]["code"] == "NOT_FOUND"
    listed = gql(client, hb, "{ jobs { id } }").json()["data"]["jobs"]
    assert job["id"] not in [j["id"] for j in listed]
    cancel = gql(client, hb, "mutation($id: UUID!) { cancelJob(id: $id) { id } }", {"id": job["id"]})
    assert cancel.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"
    assert client.get(f"/v1/jobs/{job['id']}", headers=ha).json()["status"] == "queued"


def test_jobs_pagination(client, make_tenant):
    _, h = make_tenant()
    ids = [_job(client, h, f"topic {i}")["id"] for i in range(3)]
    first = gql(client, h, "{ jobs(limit: 2) { id createdAt } }").json()["data"]["jobs"]
    assert len(first) == 2
    rest = gql(
        client, h, "query($b: DateTime) { jobs(limit: 2, before: $b) { id } }", {"b": first[-1]["createdAt"]}
    ).json()["data"]["jobs"]
    assert {j["id"] for j in first} | {j["id"] for j in rest} == set(ids)


def test_bad_limit_is_a_clear_error(client, make_tenant):
    _, h = make_tenant()
    err = gql(client, h, "{ jobs(limit: 1000) { id } }").json()["errors"][0]
    assert "between 1 and 100" in err["message"]


def test_cancel_job(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    job = _job(client, h)
    r = gql(client, h, "mutation($id: UUID!) { cancelJob(id: $id) { id status } }", {"id": job["id"]})
    assert r.json()["data"]["cancelJob"]["status"] == "cancelled"
    again = gql(client, h, "mutation($id: UUID!) { cancelJob(id: $id) { id } }", {"id": job["id"]})
    assert again.json()["errors"][0]["extensions"]["code"] == "CONFLICT"


def test_depth_limit(client, make_tenant):
    _, h = make_tenant()
    # Strawberry's depth limiter skips introspection fields, so the deep query uses ordinary selections.
    deep = '{ job(id: "00000000-0000-0000-0000-000000000000") { a { b { c { d { e { f { g { h { i } } } } } } } } } }'
    r = gql(client, h, deep)
    assert "exceeds maximum operation depth" in r.json()["errors"][0]["message"]


def test_alias_limit(client, make_tenant):
    _, h = make_tenant()
    q = "{ " + " ".join(f"a{i}: jobs {{ id }}" for i in range(25)) + " }"
    assert "aliases" in gql(client, h, q).json()["errors"][0]["message"]


def test_get_query_and_mutation_refused_over_get(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    job = _job(client, h)
    read = client.get("/v1/graphql", params={"query": "{ jobs { id kind } }"}, headers=h)
    assert read.status_code == 200, read.text
    assert read.json()["data"]["jobs"] == [{"id": job["id"], "kind": "video"}]

    mut = client.get(
        "/v1/graphql",
        params={"query": f'mutation {{ cancelJob(id: "{job["id"]}") {{ id status }} }}'},
        headers=h,
    )
    assert mut.status_code == 400 and "mutation" in mut.text.lower()
    assert client.get(f"/v1/jobs/{job['id']}", headers=h).json()["status"] == "queued"


def test_revoked_key_is_401(client, make_tenant):
    tid, h = make_tenant()
    with session_scope() as db:
        key = db.execute(select(ApiKey).where(ApiKey.tenant_id == uuid.UUID(tid))).scalar_one()
        key.revoked_at = utcnow()
    assert gql(client, h, "{ jobs { id } }").status_code == 401
    assert client.get("/v1/graphql", params={"query": "{ jobs { id } }"}, headers=h).status_code == 401


def test_read_and_write_rate_limit_buckets(client, make_tenant, monkeypatch):
    _, h = make_tenant()
    limiter = MemoryRateLimiter(clock=lambda: 0.0)
    monkeypatch.setattr("video_studio.api._LIMITER", limiter)
    monkeypatch.setitem(LIMITS, "write", Limit(2, 0.0))
    monkeypatch.setitem(LIMITS, "read", Limit(2, 0.0))

    assert gql(client, h, "{ jobs { id } }").status_code == 200
    assert gql(client, h, "{ jobs { id } }").status_code == 200
    write_limited = gql(client, h, "{ jobs { id } }")
    assert write_limited.status_code == 429 and write_limited.headers.get("Retry-After")

    # Exhausting POST's write bucket leaves GET's read bucket available until read is also exhausted.
    assert client.get("/v1/graphql", params={"query": "{ jobs { id } }"}, headers=h).status_code == 200
    assert client.get("/v1/graphql", params={"query": "{ jobs { id } }"}, headers=h).status_code == 200
    read_limited = client.get("/v1/graphql", params={"query": "{ jobs { id } }"}, headers=h)
    assert read_limited.status_code == 429 and read_limited.headers.get("Retry-After")


def test_internal_value_error_is_masked(client, make_tenant, monkeypatch):
    _, h = make_tenant()

    def boom(*_args, **_kwargs):
        raise ValueError("secret internal parse detail")

    monkeypatch.setattr("video_studio.api.list_jobs", boom)
    r = gql(client, h, "{ jobs { id } }")
    assert r.status_code == 200
    err = r.json()["errors"][0]
    assert "secret internal" not in err["message"]
    assert err["message"] == "Unexpected error."
    assert "code" not in (err.get("extensions") or {})
