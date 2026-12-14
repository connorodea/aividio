"""HTTP API integration tests for trend/idea research and YouTube intel (VS-09-008).

Covers:
- Official-source topic suggestions (POST/GET/DELETE /v1/intel/trends) with source attribution shown
- Channel-scoped forbidden-topic filtering and cross-tenant channel_id 404 isolation
- YouTube outlier discovery (POST/GET/DELETE /v1/intel/outliers)
- Reference video inspection (GET /v1/intel/reference)
- Daily per-plan quota accounting and tenant sealed YouTube API key precedence
- Strict 404 cross-tenant isolation for every resource, 401/422/429/503 errors
"""

from __future__ import annotations

import uuid
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests._youtube_research import VIDEO_ID, YOUTUBE_KEY
from tests._youtube_research import install_youtube as install_youtube
from video_studio.api import app
from video_studio.config import get_settings
from video_studio.db import ApiKey, Base, ChannelProfile, ChannelProfileVersion, Tenant, create_tenant, get_session

TRENDS = "/v1/intel/trends"
OUTLIERS = "/v1/intel/outliers"
REFERENCE = "/v1/intel/reference"
QUOTA = "/v1/intel/quota"
KEY = "/v1/intel/youtube-key"


@pytest.fixture
def research_api(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", YOUTUBE_KEY)
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'research.sqlite'}")
    Base.metadata.create_all(
        engine, tables=[Tenant.__table__, ApiKey.__table__, ChannelProfile.__table__, ChannelProfileVersion.__table__]
    )

    def request_db():
        with Session(engine) as db:
            yield db

    def tenant(plan: str = "free"):
        with Session(engine) as db:
            row, api_key = create_tenant(db, "Research", plan)
            tenant_id = row.id
            db.commit()
        return tenant_id, {"Authorization": f"Bearer {api_key}"}

    monkeypatch.setitem(app.dependency_overrides, get_session, request_db)
    with TestClient(app) as client:
        yield client, engine, tenant
    engine.dispose()


def test_trends_full_lifecycle_source_attribution_and_tenant_isolation(research_api, install_youtube):
    client, _, tenant = research_api
    _, headers = tenant()
    _, other_headers = tenant()
    youtube = install_youtube()

    created = client.post(TRENDS, headers=headers, json={"queries": ["workshop"], "per_query": 2, "max_topics": 5})
    assert created.status_code == 201, created.text
    report = created.json()
    assert report["source_provider"] == "youtube_data_api_v3"
    assert report["source_license"] == "official_api"
    assert report["quota_units_used"] == 104
    assert report["channel_id"] is None
    assert len(report["suggestions"]) == 1  # both fixture videos share identical title -> deduplicated cleanly
    suggestion = report["suggestions"][0]
    assert suggestion["topic"] == "Workshop storage"
    assert suggestion["score"] == 100.0
    assert "500.0x" in suggestion["angle"]
    assert suggestion["source"]["provider"] == "youtube_data_api_v3"
    assert suggestion["source"]["license_type"] == "official_api"
    assert suggestion["source"]["video_id"] == VIDEO_ID
    assert suggestion["source"]["video_url"] == f"https://www.youtube.com/watch?v={VIDEO_ID}"
    assert suggestion["source"]["channel_title"] == "Workshop Channel"
    assert suggestion["source"]["views"] == 250000
    assert suggestion["source"]["outlier_score"] == 500.0

    # Owner can list and inspect; another tenant gets empty list and 404 on get/delete.
    listed = client.get(TRENDS, headers=headers)
    assert listed.status_code == 200
    assert listed.json() == [
        {
            "id": report["id"],
            "created_at": report["created_at"],
            "source_provider": "youtube_data_api_v3",
            "source_license": "official_api",
            "queries": ["workshop"],
            "channel_id": None,
            "suggestion_count": 1,
            "quota_units_used": 104,
        }
    ]
    url = f"{TRENDS}/{report['id']}"
    assert client.get(url, headers=headers).json() == report
    assert client.get(url, headers=other_headers).status_code == 404
    assert client.delete(url, headers=other_headers).status_code == 404
    assert client.get(TRENDS, headers=other_headers).json() == []

    # Owner delete succeeds and subsequent get returns 404.
    assert client.delete(url, headers=headers).status_code == 204
    assert client.get(url, headers=headers).status_code == 404
    assert client.delete(url, headers=headers).status_code == 404
    assert len(youtube.calls) == 5
    assert YOUTUBE_KEY not in created.text


def test_trends_channel_filtering_and_cross_tenant_channel_404(research_api, install_youtube):
    client, engine, tenant = research_api
    tenant_a, headers_a = tenant()
    _, headers_b = tenant()
    youtube = install_youtube()

    with Session(engine) as db:
        ch = ChannelProfile(
            tenant_id=tenant_a,
            slug="woodshop",
            name="Woodshop",
            version=1,
        )
        db.add(ch)
        db.flush()
        db.add(
            ChannelProfileVersion(
                profile_id=ch.id,
                version=1,
                config={"content": {"forbidden_topics": ["storage"]}},
            )
        )
        db.commit()
        channel_id = str(ch.id)

    # Tenant B trying to pass Tenant A's channel_id gets 404 before any YouTube call!
    cross = client.post(
        TRENDS,
        headers=headers_b,
        json={"queries": ["workshop"], "per_query": 2, "channel_id": channel_id},
    )
    assert cross.status_code == 404
    assert youtube.calls == []

    # Tenant A filters out its forbidden topic ("storage" matches "Workshop storage").
    own = client.post(
        TRENDS,
        headers=headers_a,
        json={"queries": ["workshop"], "per_query": 2, "channel_id": channel_id},
    )
    assert own.status_code == 201, own.text
    assert own.json()["channel_id"] == channel_id
    assert own.json()["suggestions"] == []


def test_outliers_reference_quota_and_tenant_isolation(research_api, install_youtube):
    client, _, tenant = research_api
    _, headers = tenant()
    _, other_headers = tenant()
    youtube = install_youtube()

    created = client.post(OUTLIERS, headers=headers, json={"queries": ["workshop"], "per_query": 2})
    assert created.status_code == 201, created.text
    report = created.json()
    assert report["quota_units_used"] == 104 and len(report["candidates"]) == 2
    assert report["candidates"][0]["outlier_score"] == 500

    listed = client.get(OUTLIERS, headers=headers)
    assert listed.status_code == 200
    assert listed.json() == [
        {
            "id": report["id"],
            "created_at": report["created_at"],
            "queries": ["workshop"],
            "candidate_count": 2,
            "quota_units_used": 104,
        }
    ]
    url = f"{OUTLIERS}/{report['id']}"
    assert client.get(url, headers=headers).json() == report
    assert client.get(url, headers=other_headers).status_code == 404
    assert client.delete(url, headers=other_headers).status_code == 404
    assert client.get(OUTLIERS, headers=other_headers).json() == []

    reference = client.get(REFERENCE, params={"url": f"https://www.youtube.com/watch?v={VIDEO_ID}"}, headers=headers)
    assert reference.status_code == 200, reference.text
    assert reference.json()["chapters"] == [{"start_s": 0, "title": "Intro"}, {"start_s": 754, "title": "Tools"}]
    assert reference.json()["quota_units_used"] == 2

    quota = client.get(QUOTA, headers=headers)
    assert quota.status_code == 200
    usage = quota.json()
    date.fromisoformat(usage.pop("utc_day"))
    assert usage == {
        "key_source": "server",
        "units_used": 106,
        "units_reserved": 0,
        "units_left": 194,
        "daily_limit": 300,
    }
    assert client.get(QUOTA, headers=other_headers).json()["units_left"] == 300
    assert client.delete(url, headers=headers).status_code == 204
    assert client.get(url, headers=headers).status_code == 404
    assert len(youtube.calls) == 7
    assert all(YOUTUBE_KEY not in r.text for r in (created, listed, reference, quota))


def test_tenant_key_management_precedence_and_secret_hygiene(research_api, install_youtube, monkeypatch):
    client, _, tenant = research_api
    _, headers = tenant()
    _, other_headers = tenant()
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", "")
    monkeypatch.setenv("VS_YOUTUBE_DAILY_QUOTA_FREE", "0")
    get_settings.cache_clear()
    youtube = install_youtube()

    tenant_key = "tenant-sealed-youtube-api-key-99"
    # Invalid key rejected with 422 and never echoed in response
    bad = client.put(KEY, headers=headers, json={"api_key": "bad key with spaces"})
    assert bad.status_code == 422
    assert "bad key with spaces" not in bad.text

    # Store tenant key
    stored = client.put(KEY, headers=headers, json={"api_key": tenant_key})
    assert stored.status_code == 204
    assert client.get(QUOTA, headers=headers).json()["key_source"] == "tenant"
    assert client.get(QUOTA, headers=other_headers).json()["key_source"] is None

    # Tenant with own key succeeds even with free quota 0; other tenant gets 503
    ok = client.post(TRENDS, headers=headers, json={"queries": ["workshop"], "per_query": 1})
    assert ok.status_code == 201
    assert tenant_key not in ok.text
    assert all(key == tenant_key for _, key in youtube.calls)
    assert client.post(TRENDS, headers=other_headers, json={"queries": ["workshop"], "per_query": 1}).status_code == 503

    # Clear tenant key
    cleared = client.put(KEY, headers=headers, json={"api_key": None})
    assert cleared.status_code == 204
    assert client.get(QUOTA, headers=headers).json()["key_source"] is None


def test_validation_authentication_quota_and_not_configured(research_api, install_youtube, monkeypatch):
    client, _, tenant = research_api
    _, headers = tenant()
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", "")
    get_settings.cache_clear()

    # Unauthenticated requests -> 401 on every single route
    for method, path in [
        ("POST", TRENDS),
        ("GET", TRENDS),
        ("GET", f"{TRENDS}/{uuid.uuid4()}"),
        ("DELETE", f"{TRENDS}/{uuid.uuid4()}"),
        ("POST", OUTLIERS),
        ("GET", OUTLIERS),
        ("GET", f"{OUTLIERS}/{uuid.uuid4()}"),
        ("DELETE", f"{OUTLIERS}/{uuid.uuid4()}"),
        ("GET", REFERENCE),
        ("GET", QUOTA),
        ("PUT", KEY),
    ]:
        assert client.request(method, path).status_code == 401

    # Validation errors -> 422
    for body in (
        {},
        {"queries": []},
        {"queries": [" "]},
        {"queries": ["x"] * 6},
        {"queries": ["x" * 201]},
        {"queries": ["x"], "per_query": 0},
        {"queries": ["x"], "per_query": 51},
        {"queries": ["x"], "min_views": -1},
        {"queries": ["x"], "shorts": "all"},
        {"queries": ["x"], "max_topics": 0},
        {"queries": ["x"], "max_topics": 51},
        {"queries": ["x"], "tenant_id": "other"},
    ):
        assert client.post(TRENDS, headers=headers, json=body).status_code == 422

    assert client.get(f"{TRENDS}/invalid", headers=headers).status_code == 422
    assert client.get(f"{OUTLIERS}/invalid", headers=headers).status_code == 422
    assert client.get(REFERENCE, headers=headers).status_code == 422
    assert (
        client.get(REFERENCE, params={"url": "https://evil.example/watch?v=12345678901"}, headers=headers).status_code
        == 422
    )

    # Unconfigured key -> 503
    assert client.post(TRENDS, headers=headers, json={"queries": ["workshop"]}).status_code == 503
    assert client.post(OUTLIERS, headers=headers, json={"queries": ["workshop"]}).status_code == 503
    assert client.get(REFERENCE, params={"url": VIDEO_ID}, headers=headers).status_code == 503

    # Server key with insufficient quota -> 429 with Retry-After
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", YOUTUBE_KEY)
    monkeypatch.setenv("VS_YOUTUBE_DAILY_QUOTA_FREE", "50")
    get_settings.cache_clear()
    quota_err = client.post(TRENDS, headers=headers, json={"queries": ["workshop"], "per_query": 2})
    assert quota_err.status_code == 429
    assert int(quota_err.headers["Retry-After"]) > 0

    # Upstream 403 quotaExceeded -> 429
    monkeypatch.setenv("VS_YOUTUBE_DAILY_QUOTA_FREE", "300")
    get_settings.cache_clear()
    install_youtube(lambda _req: httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}}))
    assert client.get(REFERENCE, params={"url": VIDEO_ID}, headers=headers).status_code == 429


ENVELOPES = "/v1/intel/format-envelopes"
OPPORTUNITIES = "/v1/intel/opportunities"


def test_format_envelopes_and_opportunity_ranker_lifecycle_and_tenant_isolation(research_api):
    client, engine, tenant = research_api
    tenant_a, headers_a = tenant()
    _, headers_b = tenant()

    # Unauthenticated requests -> 401 on every new route
    for method, path in [
        ("PUT", f"{ENVELOPES}/illustrated-explainer"),
        ("GET", ENVELOPES),
        ("GET", f"{ENVELOPES}/illustrated-explainer"),
        ("DELETE", f"{ENVELOPES}/illustrated-explainer"),
        ("POST", f"{OPPORTUNITIES}/rank"),
        ("GET", OPPORTUNITIES),
        ("GET", f"{OPPORTUNITIES}/{uuid.uuid4()}"),
        ("DELETE", f"{OPPORTUNITIES}/{uuid.uuid4()}"),
    ]:
        assert client.request(method, path).status_code == 401

    # Invalid bounds -> 422
    bad_env = client.put(
        f"{ENVELOPES}/illustrated-explainer",
        headers=headers_a,
        json={
            "programmatic_min_usd": 30.0,
            "programmatic_max_usd": 10.0,
            "generative_min_usd": 40.0,
            "generative_max_usd": 100.0,
        },
    )
    assert bad_env.status_code == 422

    # Tenant A declares a format cost envelope
    put = client.put(
        f"{ENVELOPES}/illustrated-explainer",
        headers=headers_a,
        json={
            "programmatic_min_usd": 5.0,
            "programmatic_max_usd": 25.0,
            "generative_min_usd": 40.0,
            "generative_max_usd": 120.0,
            "preferred_mode": "programmatic",
            "max_budget_usd": 90.0,
        },
    )
    assert put.status_code == 200, put.text
    assert put.json()["format"] == "illustrated-explainer"

    # Tenant A can list and read; Tenant B gets [] and 404 on get/delete
    assert len(client.get(ENVELOPES, headers=headers_a).json()) == 1
    assert client.get(f"{ENVELOPES}/illustrated-explainer", headers=headers_a).status_code == 200
    assert client.get(ENVELOPES, headers=headers_b).json() == []
    assert client.get(f"{ENVELOPES}/illustrated-explainer", headers=headers_b).status_code == 404
    assert client.delete(f"{ENVELOPES}/illustrated-explainer", headers=headers_b).status_code == 404

    # Create a channel profile for Tenant A with a default audience
    with Session(engine) as db:
        ch = ChannelProfile(tenant_id=tenant_a, slug="explainers", name="Explainers", version=1)
        db.add(ch)
        db.flush()
        db.add(ChannelProfileVersion(profile_id=ch.id, version=1, config={"audience": "Curious STEM learners"}))
        db.commit()
        channel_id = str(ch.id)

    rank_payload = {
        "channel_id": channel_id,
        "comparable_videos": [
            {
                "video_id": "comp-1",
                "format": "illustrated-explainer",
                "views": 40_000,
                "age_days": 10,
                "channel_subscribers": 200_000,
            },
            {
                "video_id": "comp-2",
                "format": "illustrated-explainer",
                "views": 60_000,
                "age_days": 18,
                "channel_subscribers": 300_000,
            },
            {
                "video_id": "comp-3",
                "format": "illustrated-explainer",
                "views": 80_000,
                "age_days": 22,
                "channel_subscribers": 400_000,
            },
            {
                "video_id": "noenv-1",
                "format": "unconfigured-format",
                "views": 50_000,
                "age_days": 14,
                "channel_subscribers": 250_000,
            },
        ],
        "candidates": [
            {
                "topic": "How Panama Canal locks lift ships",
                "original_angle": "Mechanical cutaway of water volume per chamber",
                "format": "illustrated-explainer",
                "views": 300_000,
                "age_days": 14,
                "channel_subscribers": 250_000,
                "production_mode": "programmatic",
                "estimated_programmatic_cost_usd": 12.0,
                "demand_series": [
                    {"date": "2026-01-01", "value": 40.0},
                    {"date": "2026-02-01", "value": 55.0},
                    {"date": "2026-03-01", "value": 75.0},
                ],
            },
            {
                "topic": "Unconfigured format candidate",
                "audience": "Engineers",
                "original_angle": "Must stay unranked without format envelope",
                "format": "unconfigured-format",
                "views": 900_000,
                "age_days": 14,
                "channel_subscribers": 250_000,
                "demand_series": [
                    {"date": "2026-01-01", "value": 50.0},
                    {"date": "2026-02-01", "value": 60.0},
                ],
            },
        ],
    }

    # Tenant B using Tenant A's channel_id gets 404
    assert client.post(f"{OPPORTUNITIES}/rank", headers=headers_b, json=rank_payload).status_code == 404

    # Tenant B without channel_id also does NOT see Tenant A's format envelope -> both left unranked!
    b_payload = {k: v for k, v in rank_payload.items() if k != "channel_id"}
    b_payload["candidates"] = [{**c, "audience": "Engineers"} for c in b_payload["candidates"]]
    b_resp = client.post(f"{OPPORTUNITIES}/rank", headers=headers_b, json=b_payload)
    assert b_resp.status_code == 201, b_resp.text
    assert b_resp.json()["ranked"] == []
    assert len(b_resp.json()["unranked"]) == 2
    assert all(item["reason"] == "format declares no cost envelope" for item in b_resp.json()["unranked"])

    # Tenant A ranks candidate using its declared envelope and channel default audience
    a_resp = client.post(f"{OPPORTUNITIES}/rank", headers=headers_a, json=rank_payload)
    assert a_resp.status_code == 201, a_resp.text
    report = a_resp.json()
    assert len(report["ranked"]) == 1
    assert len(report["unranked"]) == 1

    rec = report["ranked"][0]
    assert rec["topic"] == "How Panama Canal locks lift ships"
    assert rec["audience"] == "Curious STEM learners"
    assert rec["outlier_score"] == 5.0
    assert rec["comparable_median_views"] == 60_000.0
    assert rec["comparable_count"] == 3
    assert rec["comparable_evidence_ids"] == ["comp-1", "comp-2", "comp-3"]
    assert rec["confidence"]["basis"]
    assert rec["rationale"]
    assert report["unranked"][0]["reason"] == "format declares no cost envelope"

    # Tenant isolation on opportunity reports
    rid = report["id"]
    assert client.get(f"{OPPORTUNITIES}/{rid}", headers=headers_a).json() == report
    assert [r["id"] for r in client.get(OPPORTUNITIES, headers=headers_a).json()] == [rid]
    assert client.get(f"{OPPORTUNITIES}/{rid}", headers=headers_b).status_code == 404
    assert client.delete(f"{OPPORTUNITIES}/{rid}", headers=headers_b).status_code == 404
    assert rid not in [r["id"] for r in client.get(OPPORTUNITIES, headers=headers_b).json()]

    # Offline provider determinism via HTTP
    offline_body = {
        "use_offline_provider": True,
        "candidates": [
            {
                "topic": "Hydrothermal vents",
                "audience": "Science learners",
                "original_angle": "Fluid plume cutaway",
                "format": "illustrated-explainer",
                "views": 250_000,
                "age_days": 14,
                "channel_subscribers": 200_000,
            }
        ],
    }
    r1 = client.post(f"{OPPORTUNITIES}/rank", headers=headers_a, json=offline_body).json()
    r2 = client.post(f"{OPPORTUNITIES}/rank", headers=headers_a, json=offline_body).json()
    assert r1["input_hash"] == r2["input_hash"]
    assert r1["ranked"] == r2["ranked"]

    # Owner delete succeeds and subsequent get returns 404
    assert client.delete(f"{OPPORTUNITIES}/{rid}", headers=headers_a).status_code == 204
    assert client.get(f"{OPPORTUNITIES}/{rid}", headers=headers_a).status_code == 404
    assert client.delete(f"{ENVELOPES}/illustrated-explainer", headers=headers_a).status_code == 204
    assert client.get(f"{ENVELOPES}/illustrated-explainer", headers=headers_a).status_code == 404
