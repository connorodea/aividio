"""Adversarial security tests for the public HTTP surface (VS-05-005).

Covers tenant isolation, API key revocation, signed media token integrity,
path traversal resistance, request validation, SQL injection resistance and
response hygiene. Jobs are created through the HTTP API; the db module is
used only to arrange state (revoking a key, marking a job SUCCEEDED).
"""

import base64
import hashlib
import hmac
import json
import time
import uuid

import pytest
from sqlalchemy import select

from video_studio.config import get_settings
from video_studio.db import ApiKey, Job, JobStatus, hash_key, session_scope, utcnow
from video_studio.storage import job_dir, sign

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _no_enqueue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


def _tenant(make_tenant, label):
    return make_tenant(f"sec-{label}-{uuid.uuid4().hex[:8]}")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _encode(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


def _mint(secret: str, payload: dict) -> str:
    """Sign an arbitrary payload: what an attacker holding the secret could forge."""
    raw = _encode(payload)
    return f"{_b64(raw)}.{_b64(hmac.new(secret.encode(), raw, hashlib.sha256).digest())}"


def _tamper(token: str, **changes) -> str:
    """Rewrite a genuine token's payload while keeping its original MAC."""
    p64, m64 = token.split(".", 1)
    payload = json.loads(_unb64(p64))
    payload.update(changes)
    return f"{_b64(_encode(payload))}.{m64}"


def _create_job(client, auth, topic):
    resp = client.post("/v1/jobs", json={"topic": topic}, headers=auth)
    assert resp.status_code == 202, resp.text
    return resp.json()["id"]


def _mark_succeeded(job_id):
    with session_scope() as db:
        db.get(Job, uuid.UUID(job_id)).status = JobStatus.SUCCEEDED


def test_tenant_b_gets_404_never_403_for_tenant_a_job(client, make_tenant):
    _, auth_a = _tenant(make_tenant, "iso-a")
    _, auth_b = _tenant(make_tenant, "iso-b")
    job_id = _create_job(client, auth_a, "acme confidential launch roadmap")

    for resp in (
        client.get(f"/v1/jobs/{job_id}", headers=auth_b),
        client.post(f"/v1/jobs/{job_id}/cancel", headers=auth_b),
        client.get(f"/v1/jobs/{job_id}/files", headers=auth_b),
    ):
        assert resp.status_code == 404
        assert resp.json()["detail"] == "job not found"
        assert resp.json()["error"]["code"] == "not_found"

    listing = client.get("/v1/jobs", headers=auth_b)
    assert listing.status_code == 200
    assert listing.json() == []
    assert job_id not in listing.text and "acme confidential" not in listing.text

    mine = client.get(f"/v1/jobs/{job_id}", headers=auth_a)
    assert mine.status_code == 200
    assert mine.json()["topic"] == "acme confidential launch roadmap"
    assert mine.json()["status"] == JobStatus.QUEUED.value  # B's cancel was a no-op
    assert client.post(f"/v1/jobs/{job_id}/cancel", headers=auth_a).status_code == 200


def test_revoked_api_key_is_rejected(client, make_tenant):
    _, auth = _tenant(make_tenant, "revoked")
    assert client.get("/v1/jobs", headers=auth).status_code == 200
    raw_key = auth["Authorization"].removeprefix("Bearer ")
    with session_scope() as db:
        key = db.execute(select(ApiKey).where(ApiKey.key_hash == hash_key(raw_key))).scalar_one()
        key.revoked_at = utcnow()
    for resp in (
        client.get("/v1/jobs", headers=auth),
        client.post("/v1/jobs", json={"topic": "after revocation"}, headers=auth),
        client.get("/v1/templates", headers=auth),
        client.get(f"/v1/jobs/{uuid.uuid4()}", headers=auth),
    ):
        assert resp.status_code == 401
        assert resp.headers.get("WWW-Authenticate") == "Bearer"
        assert raw_key not in resp.text


def test_missing_or_malformed_credentials_are_rejected(client):
    for headers in (
        {},
        {"Authorization": "Bearer not-a-real-key"},
        {"Authorization": "Token abc"},
        {"Authorization": "Bearer "},
    ):
        resp = client.get("/v1/jobs", headers=headers)
        assert resp.status_code == 401
        assert resp.headers.get("WWW-Authenticate") == "Bearer"


def test_media_token_cannot_be_repointed(client, make_tenant, data_dir):
    tenant_a, auth_a = _tenant(make_tenant, "forge-a")
    tenant_b, _ = _tenant(make_tenant, "forge-b")
    job_id = _create_job(client, auth_a, "signed download integrity")
    _mark_succeeded(job_id)

    links = client.get(f"/v1/jobs/{job_id}/files", headers=auth_a)
    assert links.status_code == 200
    token = links.json()["files"]["output.mp4"].rsplit("/v1/media/", 1)[-1]

    media = job_dir(data_dir, uuid.UUID(tenant_a), uuid.UUID(job_id)) / "output.mp4"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"video-payload")
    assert client.get(f"/v1/media/{token}").status_code == 200  # positive control
    assert _tamper(token) == token  # canonical re-encode round-trips

    for forged in (
        _tamper(token, j=str(uuid.uuid4())),  # other job
        _tamper(token, t=tenant_b),  # other tenant
        _tamper(token, n="captions.srt"),  # other file, same job
        _tamper(token, e=int(time.time()) + 10**9),  # extended expiry
        token.rsplit(".", 1)[0],  # MAC stripped
        token + "AAAA",
    ):  # MAC mangled
        assert client.get(f"/v1/media/{forged}").status_code == 403, forged


def test_expired_media_token_is_rejected(client, make_tenant):
    tenant, auth = _tenant(make_tenant, "expiry")
    job_id = _create_job(client, auth, "token expiry")
    secret = get_settings().signing_secret
    t, j = uuid.UUID(tenant), uuid.UUID(job_id)
    expired = sign(secret, t, j, "output.mp4", ttl_s=3600, now=time.time() - 7200)
    fresh = sign(secret, t, j, "output.mp4", ttl_s=3600)
    assert client.get(f"/v1/media/{expired}").status_code == 403
    assert client.get(f"/v1/media/{fresh}").status_code == 404  # verified, file absent


def test_traversal_never_reaches_the_filesystem(client, make_tenant, data_dir):
    secret = get_settings().signing_secret
    tenant, auth = _tenant(make_tenant, "traversal")
    job_id = _create_job(client, auth, "traversal attempts")
    base = {"t": tenant, "j": job_id, "e": int(time.time()) + 3600}
    canary = data_dir / "canary.txt"
    canary.write_text("top-secret-canary")
    valid = _mint(secret, {**base, "n": "output.mp4"})
    assert client.get(f"/v1/media/{valid}").status_code == 404  # minting is correct

    for name in (
        "../x",
        "%2e%2e/",
        "../../../canary.txt",
        "..%2f..%2f..%2fcanary.txt",
        "output.mp4/../../../canary.txt",
        "./output.mp4",
        "output.mp4%00",
    ):
        resp = client.get(f"/v1/media/{_mint(secret, {**base, 'n': name})}")
        assert resp.status_code == 403, name
        assert "top-secret-canary" not in resp.text

    for url in ("/v1/media/..%2f..%2f..%2fcanary.txt", "/v1/media/%2e%2e%2fcanary.txt", "/v1/media/.."):
        resp = client.get(url)
        assert resp.status_code in {403, 404}, url
        assert "top-secret-canary" not in resp.text

    # RFC 3986 dot-segment normalization turns `/v1/media/.` into `/v1/media/`, which redirects to the
    # authenticated tenant media library list endpoint (`GET /v1/media`, VS-08-006) and returns 401 without a key.
    dot_resp = client.get("/v1/media/.")
    assert dot_resp.status_code in {401, 403, 404}
    assert "top-secret-canary" not in dot_resp.text

    assert canary.read_text() == "top-secret-canary"


def test_invalid_requests_are_rejected_without_side_effects(client, make_tenant):
    _, auth = _tenant(make_tenant, "validation")
    rejects = [
        client.post("/v1/jobs", json={"topic": "a" * 501}, headers=auth),
        client.post("/v1/jobs", content=b"this is not json", headers={**auth, "Content-Type": "application/json"}),
        client.post("/v1/jobs", content=b"plain text", headers={**auth, "Content-Type": "text/plain"}),
        client.post("/v1/jobs", json=[{"topic": "array body"}], headers=auth),
        client.post("/v1/jobs", json={"topic": "idempotency key"}, headers={**auth, "Idempotency-Key": "k" * 129}),
    ]
    for resp in rejects:
        assert resp.status_code == 422, resp.text
    assert client.get("/v1/jobs", headers=auth).json() == []

    accepted = client.post("/v1/jobs", json={"topic": "b" * 500}, headers={**auth, "Idempotency-Key": "k" * 128})
    assert accepted.status_code == 202
    assert len(client.get("/v1/jobs", headers=auth).json()) == 1


def test_sqlish_topic_is_stored_verbatim(client, make_tenant):
    _, auth = _tenant(make_tenant, "sqli")
    topics = ["'; DROP TABLE jobs;--", "1' OR '1'='1", "x'); UPDATE jobs SET tenant_id = NULL;--"]
    ids = [_create_job(client, auth, topic) for topic in topics]
    for topic, job_id in zip(topics, ids, strict=False):
        resp = client.get(f"/v1/jobs/{job_id}", headers=auth)
        assert resp.status_code == 200
        assert resp.json()["topic"] == topic
    listing = client.get("/v1/jobs", headers=auth).json()
    assert sorted(j["topic"] for j in listing) == sorted(topics)
    _create_job(client, auth, "table still intact")  # the jobs table survived
    assert len(client.get("/v1/jobs", headers=auth).json()) == 4


def test_responses_never_expose_api_key_material(client, make_tenant):
    _, auth = _tenant(make_tenant, "leak")
    raw_key = auth["Authorization"].removeprefix("Bearer ")
    key_hash = hash_key(raw_key)
    job_id = _create_job(client, auth, "key material hygiene")
    probes = [
        client.post("/v1/jobs", json={"topic": "second probe"}, headers=auth),
        client.get(f"/v1/jobs/{job_id}", headers=auth),
        client.get("/v1/jobs", headers=auth),
        client.get("/v1/templates", headers=auth),
        client.post(f"/v1/jobs/{job_id}/cancel", headers=auth),
        client.get(f"/v1/jobs/{job_id}/files", headers=auth),
        client.get("/v1/jobs", headers={"Authorization": f"Bearer {raw_key}x"}),
        client.get("/health"),
    ]
    for resp in probes:
        assert raw_key not in resp.text
        assert key_hash not in resp.text
