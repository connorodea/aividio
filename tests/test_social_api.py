"""Social publishing over HTTP (VS-07-010): platform accounts per channel, posts with a platform, the review flow, the
schedule, and tenant isolation (another tenant's key gets 404 on every new resource)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

import video_studio.api  # noqa: F401  (loads the app before its routers)
from tests.test_publication_api import _channel, _job
from video_studio import social
from video_studio.db import Publication, session_scope

TOKEN = "tt-access-token-api-value"
IG_ACCOUNT = "17841400000000001"


@pytest.fixture
def tenants(make_tenant):
    tenant_a, headers_a = make_tenant("alpha")
    tenant_b, headers_b = make_tenant("beta")
    channel_a = str(_channel(tenant_a, f"ch-{uuid.uuid4().hex[:6]}", yt=None))
    return {"a": (tenant_a, headers_a, channel_a), "b": (tenant_b, headers_b, None)}


def _account_path(channel, platform="tiktok"):
    return f"/v1/channels/{channel}/platforms/{platform}"


def _connect(client, headers, channel, platform="tiktok", **body):
    payload = {"account_name": "creator", "access_token": TOKEN, **body}
    return client.put(_account_path(channel, platform), json=payload, headers=headers)


def _post(client, headers, job_id, **body):
    return client.post("/v1/publications", json={"job_id": job_id, **body}, headers=headers)


def test_connect_list_show_and_disconnect_an_account_without_ever_returning_the_token(client, tenants):
    _, h, ch = tenants["a"]
    r = _connect(client, h, ch)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["platform"] == "tiktok" and out["account_name"] == "creator" and out["connected"] is True
    assert TOKEN not in r.text and "access_token" not in out
    listed = client.get(f"/v1/channels/{ch}/platforms", headers=h).json()
    assert [a["platform"] for a in listed] == ["tiktok"] and TOKEN not in str(listed)
    assert client.get(_account_path(ch), headers=h).status_code == 200
    d = client.delete(_account_path(ch), headers=h)
    assert d.status_code == 200 and d.json()["disconnected"] is True
    assert client.get(_account_path(ch), headers=h).status_code == 404


def test_instagram_needs_the_numeric_account_id(client, tenants):
    _, h, ch = tenants["a"]
    r = _connect(client, h, ch, platform="instagram", account_name="reelcreator")
    assert r.status_code == 422 and "account id" in r.text
    ok = _connect(client, h, ch, platform="instagram", account_name="reelcreator", account_id=IG_ACCOUNT)
    assert ok.status_code == 200 and ok.json()["account_id"] == IG_ACCOUNT


@pytest.mark.parametrize(
    "body",
    [
        {"account_name": "a b", "access_token": TOKEN},
        {"account_name": "creator", "account_id": "123", "access_token": TOKEN},
        {"account_name": "creator", "access_token": "has spaces " + TOKEN},
        {"account_name": "creator", "access_token": "t" * 5000},
        {"account_name": "creator", "access_token": TOKEN, "unexpected": 1},
    ],
)
def test_bad_accounts_are_refused_and_the_token_is_never_echoed(client, tenants, body):
    _, h, ch = tenants["a"]
    r = client.put(_account_path(ch), json=body, headers=h)
    assert r.status_code == 422
    assert TOKEN not in r.text and "t" * 200 not in r.text


def test_an_unsupported_platform_path_is_a_validation_error(client, tenants):
    _, h, ch = tenants["a"]
    assert (
        client.put(
            _account_path(ch, "myspace"), json={"account_name": "x", "access_token": TOKEN}, headers=h
        ).status_code
        == 422
    )
    assert client.get(_account_path(ch, "youtube"), headers=h).status_code == 422


def test_a_tiktok_draft_is_created_with_the_platform_and_its_destination(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    job = _job(tenant_a, uuid.UUID(ch))
    r = _post(client, h, job, platform="tiktok", privacy="private")
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["platform"] == "tiktok" and pub["state"] == "draft" and pub["post_url"] is None
    assert pub["metadata"]["destination_account"] == "creator"


def test_a_tiktok_draft_without_an_account_is_refused_with_the_reason(client, tenants):
    tenant_a, h, ch = tenants["a"]
    job = _job(tenant_a, uuid.UUID(ch))
    r = _post(client, h, job, platform="tiktok")
    assert r.status_code == 422 and "connect TikTok" in r.text


def test_instagram_refuses_private_posts_through_the_api(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch, platform="instagram", account_name="reelcreator", account_id=IG_ACCOUNT)
    job = _job(tenant_a, uuid.UUID(ch))
    r = _post(client, h, job, platform="instagram", privacy="private")
    assert r.status_code == 422 and "through the API" in r.text
    assert _post(client, h, job, platform="instagram", privacy="public").status_code == 201


def test_an_unknown_post_platform_is_a_validation_error(client, tenants):
    tenant_a, h, ch = tenants["a"]
    job = _job(tenant_a, uuid.UUID(ch))
    assert _post(client, h, job, platform="myspace").status_code == 422


def test_the_same_video_cannot_be_drafted_twice_for_one_platform(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    job = _job(tenant_a, uuid.UUID(ch))
    assert _post(client, h, job, platform="tiktok").status_code == 201
    again = _post(client, h, job, platform="tiktok")
    assert again.status_code == 409 and "existing_id" in again.text


def test_review_then_schedule_then_approve_a_tiktok_post(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    job = _job(tenant_a, uuid.UUID(ch))
    pub = _post(client, h, job, platform="tiktok").json()
    pid = pub["id"]
    when = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0).isoformat()
    scheduled = client.patch(f"/v1/publications/{pid}", json={"publish_at": when}, headers=h)
    assert scheduled.status_code == 200 and scheduled.json()["publish_at"] is not None
    assert client.post(f"/v1/publications/{pid}/submit", headers=h).json()["state"] == "awaiting_review"
    fresh = client.get(f"/v1/publications/{pid}", headers=h).json()
    approved = client.post(
        f"/v1/publications/{pid}/approve",
        json={"metadata_version": fresh["metadata_version"], "artifact_sha256": fresh["artifact_sha256"]},
        headers=h,
    )
    assert approved.status_code == 200 and approved.json()["state"] == "approved"


def test_a_post_can_be_listed_by_platform(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    _connect(client, h, ch, platform="instagram", account_name="reelcreator", account_id=IG_ACCOUNT)
    _post(client, h, _job(tenant_a, uuid.UUID(ch)), platform="tiktok")
    _post(client, h, _job(tenant_a, uuid.UUID(ch)), platform="instagram", privacy="public")
    tiktok = client.get("/v1/publications?platform=tiktok", headers=h).json()
    insta = client.get("/v1/publications?platform=instagram", headers=h).json()
    assert {p["platform"] for p in tiktok} == {"tiktok"} and len(tiktok) == 1
    assert {p["platform"] for p in insta} == {"instagram"} and len(insta) == 1


def test_a_post_with_a_stored_post_url_shows_it(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    pid = _post(client, h, _job(tenant_a, uuid.UUID(ch)), platform="tiktok").json()["id"]
    with session_scope() as db:
        db.get(Publication, uuid.UUID(pid)).post_url = "https://www.tiktok.com/@creator/video/7301"
    assert client.get(f"/v1/publications/{pid}", headers=h).json()["post_url"].endswith("/video/7301")


# --- tenant isolation -----------------------------------------------------------------------------------------------


def test_another_tenants_key_gets_404_on_every_account_route(client, tenants):
    _, ha, ch = tenants["a"]
    _, hb, _ = tenants["b"]
    _connect(client, ha, ch)
    assert client.get(f"/v1/channels/{ch}/platforms", headers=hb).status_code == 404
    assert client.get(_account_path(ch), headers=hb).status_code == 404
    assert _connect(client, hb, ch).status_code == 404
    assert client.delete(_account_path(ch), headers=hb).status_code == 404
    # The owner still has it: the other tenant's attempts changed nothing.
    assert client.get(_account_path(ch), headers=ha).json()["account_name"] == "creator"


def test_another_tenants_key_gets_404_on_every_post_route(client, tenants):
    tenant_a, ha, ch = tenants["a"]
    _, hb, _ = tenants["b"]
    _connect(client, ha, ch)
    job_a = _job(tenant_a, uuid.UUID(ch))
    pid = _post(client, ha, job_a, platform="tiktok").json()["id"]
    tenant_b = tenants["b"][0]
    job_b = _job(tenant_b, None)
    assert _post(client, hb, job_b, channel_id=ch, platform="tiktok").status_code == 404
    assert client.get(f"/v1/publications/{pid}", headers=hb).status_code == 404
    assert client.patch(f"/v1/publications/{pid}", json={"title": "x"}, headers=hb).status_code == 404
    assert client.post(f"/v1/publications/{pid}/submit", headers=hb).status_code == 404
    assert client.post(f"/v1/publications/{pid}/cancel", headers=hb).status_code == 404
    assert client.get("/v1/publications?platform=tiktok", headers=hb).json() == []
    assert client.get(f"/v1/publications?channel_id={ch}", headers=hb).json() == []


def test_the_api_names_the_platform_on_a_post(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch)
    pid = _post(client, h, _job(tenant_a, uuid.UUID(ch)), platform="tiktok").json()["id"]
    with session_scope() as db:
        assert db.get(Publication, uuid.UUID(pid)).platform == "tiktok"
    assert social.ALL_PLATFORMS >= {"tiktok", "instagram", "x", "linkedin"}


# --- X and LinkedIn over HTTP + tenant isolation (VS-09-001) --------------------------------------------------------

LI_ORG = "urn:li:organization:987654321"
LI_PERSON = "urn:li:person:AbCdEf1234"


def test_x_and_linkedin_account_connect_show_list_and_disconnect(client, tenants):
    _, h, ch = tenants["a"]
    # X rejects account_id and accepts valid handle
    bad_x = _connect(client, h, ch, platform="x", account_name="studio_x", account_id="123")
    assert bad_x.status_code == 422 and TOKEN not in bad_x.text
    ok_x = _connect(client, h, ch, platform="x", account_name="studio_x")
    assert ok_x.status_code == 200 and ok_x.json()["platform"] == "x" and TOKEN not in ok_x.text

    # LinkedIn requires valid author URN
    bad_li = _connect(client, h, ch, platform="linkedin", account_name="acme-video")
    assert bad_li.status_code == 422 and "author URN" in bad_li.text and TOKEN not in bad_li.text
    bad_li2 = _connect(client, h, ch, platform="linkedin", account_name="acme-video", account_id="12345")
    assert bad_li2.status_code == 422 and TOKEN not in bad_li2.text
    ok_li = _connect(client, h, ch, platform="linkedin", account_name="acme-video", account_id=LI_ORG)
    assert ok_li.status_code == 200 and ok_li.json()["account_id"] == LI_ORG and TOKEN not in ok_li.text

    # Show + list return both without tokens
    assert client.get(_account_path(ch, "x"), headers=h).json()["account_name"] == "studio_x"
    assert client.get(_account_path(ch, "linkedin"), headers=h).json()["account_id"] == LI_ORG
    listed = client.get(f"/v1/channels/{ch}/platforms", headers=h).json()
    assert [a["platform"] for a in listed] == ["linkedin", "x"] and TOKEN not in str(listed)

    assert client.delete(_account_path(ch, "x"), headers=h).json()["disconnected"] is True
    assert client.get(_account_path(ch, "x"), headers=h).status_code == 404


def test_x_and_linkedin_posts_draft_privacy_patch_filter_and_approve(client, tenants):
    tenant_a, h, ch = tenants["a"]
    _connect(client, h, ch, platform="x", account_name="studio_x")
    _connect(client, h, ch, platform="linkedin", account_name="acme-video", account_id=LI_PERSON)

    job = _job(tenant_a, uuid.UUID(ch))
    # Private posts are refused for both X and LinkedIn
    assert _post(client, h, job, platform="x", privacy="private").status_code == 422
    assert _post(client, h, job, platform="linkedin", privacy="private").status_code == 422

    x_pub = _post(client, h, job, platform="x", privacy="public", title="Ship day").json()
    li_pub = _post(client, h, job, platform="linkedin", privacy="public", title="Ship day").json()
    assert x_pub["platform"] == "x" and x_pub["metadata"]["destination_account"] == "studio_x"
    assert li_pub["platform"] == "linkedin" and li_pub["metadata"]["destination_account_id"] == LI_PERSON

    # PATCH changing privacy to private is refused
    assert client.patch(f"/v1/publications/{x_pub['id']}", json={"privacy": "private"}, headers=h).status_code == 409
    assert client.patch(f"/v1/publications/{li_pub['id']}", json={"privacy": "unlisted"}, headers=h).status_code == 409

    # Platform filters return only matching posts
    assert [p["id"] for p in client.get("/v1/publications?platform=x", headers=h).json()] == [x_pub["id"]]
    assert [p["id"] for p in client.get("/v1/publications?platform=linkedin", headers=h).json()] == [li_pub["id"]]

    # Submit + approve both
    for pub in (x_pub, li_pub):
        assert client.post(f"/v1/publications/{pub['id']}/submit", headers=h).json()["state"] == "awaiting_review"
        approved = client.post(
            f"/v1/publications/{pub['id']}/approve",
            json={"metadata_version": pub["metadata_version"], "artifact_sha256": pub["artifact_sha256"]},
            headers=h,
        )
        assert approved.status_code == 200 and approved.json()["state"] == "approved"


@pytest.mark.parametrize(
    ("platform", "account_name", "account_id"), [("x", "studio_x", None), ("linkedin", "acme", LI_ORG)]
)
def test_another_tenants_key_gets_404_for_x_and_linkedin_resources(client, tenants, platform, account_name, account_id):
    tenant_a, ha, ch = tenants["a"]
    tenant_b, hb, _ = tenants["b"]
    assert (
        _connect(client, ha, ch, platform=platform, account_name=account_name, account_id=account_id).status_code == 200
    )
    job_a = _job(tenant_a, uuid.UUID(ch))
    pub = _post(client, ha, job_a, platform=platform, privacy="public").json()
    pid = pub["id"]

    # Account routes -> 404 for tenant B
    assert client.get(f"/v1/channels/{ch}/platforms", headers=hb).status_code == 404
    assert client.get(_account_path(ch, platform), headers=hb).status_code == 404
    assert (
        _connect(client, hb, ch, platform=platform, account_name=account_name, account_id=account_id).status_code == 404
    )
    assert client.delete(_account_path(ch, platform), headers=hb).status_code == 404

    # Publication routes -> 404 (or empty list) for tenant B
    job_b = _job(tenant_b, None)
    assert _post(client, hb, job_b, channel_id=ch, platform=platform, privacy="public").status_code == 404
    assert client.get(f"/v1/publications/{pid}", headers=hb).status_code == 404
    assert client.patch(f"/v1/publications/{pid}", json={"title": "hijack"}, headers=hb).status_code == 404
    assert client.post(f"/v1/publications/{pid}/submit", headers=hb).status_code == 404
    assert (
        client.post(
            f"/v1/publications/{pid}/approve",
            json={"metadata_version": pub["metadata_version"], "artifact_sha256": pub["artifact_sha256"]},
            headers=hb,
        ).status_code
        == 404
    )
    assert client.post(f"/v1/publications/{pid}/cancel", headers=hb).status_code == 404
    assert client.get(f"/v1/publications?platform={platform}", headers=hb).json() == []
    # Owner's account and post are completely intact
    assert client.get(_account_path(ch, platform), headers=ha).json()["account_name"] == account_name
    assert client.get(f"/v1/publications/{pid}", headers=ha).json()["state"] == "draft"
