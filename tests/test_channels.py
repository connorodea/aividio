"""Channel profiles (VS-12-002): config validation, versioned snapshots into jobs, credential binding and isolation."""

import json
import uuid

import pytest
from pydantic import ValidationError

import video_studio.api  # noqa: F401  (loads the app before its routers)
from video_studio import channel_api, channels, tenant_secrets
from video_studio.config import get_settings
from video_studio.db import ChannelProfile, Job, session_scope
from video_studio.youtube import PublishError, channel_id_for

CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22
CRED = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "test-client-secret", "refresh_token": "rt-1"}


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    # Voice availability depends on the server's TTS install; these tests only check which voice a job records.
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    return calls


@pytest.fixture
def lookup(monkeypatch):
    """The channel YouTube reports for a credential, keyed by refresh token. Records every call."""
    owners: dict[str, str] = {}
    calls: list[dict] = []

    def fake(authorized_user: dict) -> str:
        calls.append(authorized_user)
        return owners[authorized_user["refresh_token"]]

    monkeypatch.setattr(channel_api, "_lookup", fake)
    return owners, calls


def _profile(client, headers, slug, channel_id, **config):
    r = client.post(
        "/v1/channels",
        json={"slug": slug, "name": slug.title(), "youtube_channel_id": channel_id, "config": config},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _job(client, headers, channel_id=None, **body):
    payload = {"topic": "Automate invoice reminders", **body}
    if channel_id is not None:
        payload["channel_id"] = channel_id
    r = client.post("/v1/jobs", json=payload, headers=headers)
    assert r.status_code == 202, r.text
    return r.json()


# --- config -----------------------------------------------------------------------------------------------------------


def test_config_defaults_and_validation():
    c = channels.ChannelConfig()
    assert c.timezone == "UTC" and c.format == "short" and c.disclosures.synthetic_media is True
    c = channels.ChannelConfig(
        timezone="America/Denver", cadence={"days": ["fri", "mon", "mon"], "times": ["17:00", "09:30"]}
    )
    assert c.cadence.days == ["mon", "fri"] and c.cadence.times == ["09:30", "17:00"]
    for bad in (
        {"timezone": "Mars/Base"},
        {"cadence": {"times": ["25:00"]}},
        {"spend": {"per_video_usd": 5, "per_period_usd": 1}},
        {"template": "nope"},
        {"caption_style": "nope"},
        {"voice": "Bad Voice"},
        {"series": [{"key": "a", "title": "A"}, {"key": "a", "title": "B"}]},
        {"research_sources": ["not a url"]},
        {"unknown_key": 1},
    ):
        with pytest.raises(ValidationError):
            channels.ChannelConfig(**bad)


def test_channel_id_shape():
    assert channels.check_channel_id(CH_A) == CH_A
    with pytest.raises(channels.ChannelError):
        channels.check_channel_id("UCshort")


# --- jobs ------------------------------------------------------------------------------------------------------------


def test_two_profiles_one_tenant_make_distinct_jobs(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    a = _profile(client, h, "operator-daily", CH_A, voice="am_adam", template="minimal", caption_style="pop")
    b = _profile(client, h, "calm-money", CH_B, voice="bf_emma", speed=0.9, template="calm", caption_style="classic")
    ja, jb = _job(client, h, a["id"]), _job(client, h, b["id"])

    assert ja["template"] == "minimal" and jb["template"] == "calm"
    assert ja["options"]["voice"] == "am_adam" and jb["options"]["voice"] == "bf_emma"
    assert "speed" not in ja["options"] and jb["options"]["speed"] == 0.9
    assert ja["options"]["caption_style"] == "pop" and jb["options"]["caption_style"] == "classic"
    assert ja["options"]["channel"] == {
        "id": a["id"],
        "slug": "operator-daily",
        "version": 1,
        "youtube_channel_id": CH_A,
    }
    assert jb["options"]["channel"]["youtube_channel_id"] == CH_B
    with session_scope() as db:
        assert db.get(Job, uuid.UUID(ja["id"])).channel_profile_id == uuid.UUID(a["id"])


def test_request_overrides_profile_defaults(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A, voice="am_adam", template="minimal")
    j = _job(client, h, a["id"], voice="bf_emma", template="bold")
    assert j["options"]["voice"] == "bf_emma" and j["template"] == "bold"


def test_job_without_channel_is_unchanged(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    _profile(client, h, "ops", CH_A, voice="am_adam")
    j = _job(client, h)
    assert j["options"] is None and j["template"] == "bold"


def test_edit_makes_new_version_and_leaves_jobs_alone(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A, voice="am_adam", niche="automation")
    first = _job(client, h, a["id"])

    r = client.patch(f"/v1/channels/{a['id']}", json={"config": {"voice": "bf_emma", "niche": "automation"}}, headers=h)
    assert r.status_code == 200 and r.json()["version"] == 2
    # Same config again: no new version.
    r = client.patch(f"/v1/channels/{a['id']}", json={"config": {"voice": "bf_emma", "niche": "automation"}}, headers=h)
    assert r.json()["version"] == 2

    again = client.get(f"/v1/jobs/{first['id']}", headers=h).json()
    assert again["options"]["voice"] == "am_adam" and again["options"]["channel"]["version"] == 1
    second = _job(client, h, a["id"])
    assert second["options"]["voice"] == "bf_emma" and second["options"]["channel"]["version"] == 2
    old = client.get(f"/v1/channels/{a['id']}/versions/1", headers=h).json()
    assert old["config"]["voice"] == "am_adam"
    assert client.get(f"/v1/channels/{a['id']}/versions/9", headers=h).status_code == 404


def test_idempotent_retry_after_profile_edit(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A, voice="am_adam")
    key = {**h, "Idempotency-Key": "k-1"}
    first = _job(client, key, a["id"])
    client.patch(f"/v1/channels/{a['id']}", json={"config": {"voice": "bf_emma"}}, headers=h)
    retry = _job(client, key, a["id"])
    assert retry["id"] == first["id"] and len(no_enqueue) == 1
    r = client.post("/v1/jobs", json={"topic": "Automate invoice reminders"}, headers=key)
    assert r.status_code == 409 and "channel" in r.json()["detail"]


def test_channel_rejected_for_upload_jobs(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A)
    r = client.post("/v1/jobs", json={"source_upload_id": str(uuid.uuid4()), "channel_id": a["id"]}, headers=h)
    assert r.status_code == 422


def test_slug_unique_per_tenant(client, make_tenant):
    _, h1 = make_tenant()
    _, h2 = make_tenant()
    _profile(client, h1, "ops", CH_A)
    assert client.post("/v1/channels", json={"slug": "ops", "name": "x"}, headers=h1).status_code == 409
    _profile(client, h2, "ops", CH_A)  # another tenant may use the same slug


# --- isolation -------------------------------------------------------------------------------------------------------


def test_tenant_isolation(client, make_tenant, no_enqueue):
    _, h1 = make_tenant()
    _, h2 = make_tenant()
    a = _profile(client, h1, "ops", CH_A)
    assert client.get(f"/v1/channels/{a['id']}", headers=h2).status_code == 404
    assert client.patch(f"/v1/channels/{a['id']}", json={"name": "x"}, headers=h2).status_code == 404
    assert client.get(f"/v1/channels/{a['id']}/versions/1", headers=h2).status_code == 404
    assert client.put(f"/v1/channels/{a['id']}/credential", json=CRED, headers=h2).status_code == 404
    assert client.delete(f"/v1/channels/{a['id']}/credential", headers=h2).status_code == 404
    r = client.post("/v1/jobs", json={"topic": "Automate invoice reminders", "channel_id": a["id"]}, headers=h2)
    assert r.status_code == 404 and no_enqueue == []
    assert client.get("/v1/channels", headers=h2).json() == []


# --- credentials -----------------------------------------------------------------------------------------------------


def test_credential_bound_only_to_its_own_channel(client, make_tenant, lookup):
    owners, calls = lookup
    owners["rt-a"], owners["rt-b"] = CH_A, CH_B
    tid, h = make_tenant()
    a = _profile(client, h, "ops", CH_A)
    b = _profile(client, h, "calm", CH_B)

    # B's credential offered to A: refused, nothing stored.
    r = client.put(f"/v1/channels/{a['id']}/credential", json={**CRED, "refresh_token": "rt-b"}, headers=h)
    assert r.status_code == 422 and CH_A in r.json()["detail"]
    assert client.get(f"/v1/channels/{a['id']}", headers=h).json()["credential"] == {"connected": False}

    r = client.put(f"/v1/channels/{a['id']}/credential", json={**CRED, "refresh_token": "rt-a"}, headers=h)
    assert r.status_code == 200 and r.json()["credential"]["connected"] is True
    assert "rt-a" not in r.text and "test-client-secret" not in r.text
    assert client.get(f"/v1/channels/{b['id']}", headers=h).json()["credential"] == {"connected": False}

    with session_scope() as db:
        pa = db.get(ChannelProfile, uuid.UUID(a["id"]))
        pb = db.get(ChannelProfile, uuid.UUID(b["id"]))
        assert "rt-a" not in pa.credential_sealed
        opened = channels.open_credential(get_settings().signing_secret, pa)
        assert opened["refresh_token"] == "rt-a" and opened["token_uri"] == "https://oauth2.googleapis.com/token"
        with pytest.raises(channels.ChannelError):
            channels.open_credential(get_settings().signing_secret, pb)
        # Sealed with the tenant as associated data: the ciphertext does not open for another tenant.
        with pytest.raises(tenant_secrets.SecretError):
            tenant_secrets.open_(get_settings().signing_secret, uuid.uuid4(), pa.credential_sealed)
    assert [c["refresh_token"] for c in calls] == ["rt-b", "rt-a"]


def test_changing_destination_disconnects_credential(client, make_tenant, lookup):
    owners, _ = lookup
    owners["rt-a"] = CH_A
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A)
    client.put(f"/v1/channels/{a['id']}/credential", json={**CRED, "refresh_token": "rt-a"}, headers=h)
    r = client.patch(f"/v1/channels/{a['id']}", json={"youtube_channel_id": CH_B}, headers=h)
    assert r.json()["youtube_channel_id"] == CH_B and r.json()["credential"] == {"connected": False}
    with session_scope() as db:
        assert db.get(ChannelProfile, uuid.UUID(a["id"])).credential_sealed is None


def test_credential_needs_destination_and_fields(client, make_tenant, lookup):
    _, h = make_tenant()
    a = _profile(client, h, "ops", None)
    r = client.put(f"/v1/channels/{a['id']}/credential", json=CRED, headers=h)
    assert r.status_code == 422 and "youtube_channel_id" in r.json()["detail"]
    r = client.put(f"/v1/channels/{a['id']}/credential", json={"client_id": "x"}, headers=h)
    assert r.status_code == 422
    # The token endpoint is fixed: the server would call it, so a caller cannot redirect it.
    r = client.put(f"/v1/channels/{a['id']}/credential", json={**CRED, "token_uri": "http://10.0.0.1/"}, headers=h)
    assert r.status_code == 422


def test_delete_credential(client, make_tenant, lookup):
    owners, _ = lookup
    owners["rt-a"] = CH_A
    _, h = make_tenant()
    a = _profile(client, h, "ops", CH_A)
    client.put(f"/v1/channels/{a['id']}/credential", json={**CRED, "refresh_token": "rt-a"}, headers=h)
    assert client.delete(f"/v1/channels/{a['id']}/credential", headers=h).status_code == 204
    assert client.get(f"/v1/channels/{a['id']}", headers=h).json()["credential"] == {"connected": False}


# --- YouTube channel lookup (google client objects, fake service) -----------------------------------------------------


class _Svc:
    def __init__(self, result):
        self.result = result
        self.kwargs = None

    def channels(self):
        return self

    def list(self, **kwargs):
        self.kwargs = kwargs
        return self

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_channel_id_for():
    svc = _Svc({"items": [{"id": CH_A}]})
    assert channel_id_for(CRED, service_factory=lambda c: svc) == CH_A
    assert svc.kwargs == {"part": "id", "mine": True}
    with pytest.raises(PublishError, match="expected exactly one"):
        channel_id_for(CRED, service_factory=lambda c: _Svc({"items": []}))
    with pytest.raises(PublishError) as exc:
        channel_id_for(CRED, service_factory=lambda c: _Svc(RuntimeError("rt-1 forbidden")))
    assert "rt-1" not in str(exc.value) and "test-client-secret" not in json.dumps(str(exc.value))
    with pytest.raises(PublishError, match="not a valid"):
        channel_id_for({"client_id": "x"})
