"""Integration and unit tests for VS-09-002: pulling YouTube, TikTok, and Instagram post analytics
into A/B experiments and stats over Postgres + FastAPI + GraphQL (all external HTTP mocked).
"""

from __future__ import annotations

import hashlib
import json
import socket
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from video_studio import channels, post_analytics, social
from video_studio.config import get_settings
from video_studio.db import (
    ChannelProfile,
    PostMetricSnapshot,
    Publication,
    PublicationState,
    session_scope,
    utcnow,
)
from video_studio.experiment_analytics_sync import (
    InstagramPostMetricsClient,
    PlatformMetricsAuthError,
    TikTokPostMetricsClient,
    YouTubePostMetricsClient,
    refresh_youtube_access_token,
)

pytestmark = pytest.mark.db


@pytest.fixture
def no_enqueue(monkeypatch):
    calls: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.fixture
def allow_public_dns(monkeypatch):
    """Avoid live DNS resolution in netguard.require_public_https during mocked-transport tests."""
    host_ips = {
        "youtubeanalytics.googleapis.com": "142.250.80.10",
        "www.googleapis.com": "142.250.80.11",
        "oauth2.googleapis.com": "142.250.80.12",
        "open.tiktokapis.com": "23.215.0.136",
        "graph.facebook.com": "157.240.22.35",
    }

    def _fake_resolve(host: str, port: int, proto: int = 0):
        ip = host_ips.get(host.lower(), "93.184.216.34")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    monkeypatch.setattr("video_studio.providers.netguard._resolve", _fake_resolve)


def _seed_channel_and_publication(
    tenant_id: str,
    *,
    platform: str = "youtube",
    external_video_id: str | None = "yt_vid_A",
    job_id: str | None = None,
    title: str = "Hook A",
    state: PublicationState = PublicationState.PUBLISHED,
    youtube_channel_id: str | None = "UC1234567890123456789012",
    bind_youtube_cred: dict | None = None,
    social_token: str | None = None,
    channel_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    tid = uuid.UUID(tenant_id)
    settings = get_settings()
    with session_scope() as db:
        if channel_id is not None:
            profile = db.get(ChannelProfile, channel_id)
            assert profile is not None
        else:
            slug = f"ch-{uuid.uuid4().hex[:8]}"
            profile = channels.create(
                db,
                tid,
                slug=slug,
                name=f"Channel {slug}",
                config=channels.ChannelConfig(),
                youtube_channel_id=youtube_channel_id,
            )
            if bind_youtube_cred is not None:
                channels.bind_credential(
                    db,
                    settings.signing_secret,
                    profile,
                    bind_youtube_cred,
                    lookup=lambda _cred: youtube_channel_id or "",
                )
        if social_token is not None and platform in ("tiktok", "instagram"):
            social.connect(
                db,
                settings.signing_secret,
                profile,
                platform,
                account_name=f"acct_{uuid.uuid4().hex[:6]}",
                account_id="17841400000000001" if platform == "instagram" else None,
                token=social_token,
            )

        sha = hashlib.sha256(f"{platform}:{external_video_id}:{uuid.uuid4().hex}".encode()).hexdigest()
        pub = Publication(
            tenant_id=tid,
            channel_profile_id=profile.id,
            platform=platform,
            job_id=uuid.UUID(job_id) if job_id else None,
            state=state,
            artifact_path=f"artifacts/{sha}.mp4",
            artifact_sha256=sha,
            meta={"title": title, "privacy": "public"},
            external_video_id=external_video_id,
            post_url=(
                f"https://www.tiktok.com/@creator/video/{external_video_id}"
                if platform == "tiktok" and external_video_id
                else None
            ),
        )
        db.add(pub)
        db.flush()
        return profile.id, pub.id


def test_youtube_oauth_refresh_and_secret_scrubbing(allow_public_dns):
    """refresh_youtube_access_token exchanges refresh_token over mocked HTTPS and scrubs secrets on errors."""
    secret_val = "GOCSPX-super-secret-client-value"
    refresh_val = "1//0refresh-token-value-XYZ"

    def ok_handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://oauth2.googleapis.com/token"
        assert "grant_type=refresh_token" in req.content.decode()
        return httpx.Response(200, json={"access_token": "ya29.fresh-access-token"})

    token = refresh_youtube_access_token(
        {"client_id": "cid.apps.googleusercontent.com", "client_secret": secret_val, "refresh_token": refresh_val},
        transport=httpx.MockTransport(ok_handler),
    )
    assert token == "ya29.fresh-access-token"

    def err_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad client_secret={secret_val} refresh_token={refresh_val}")

    with pytest.raises(PlatformMetricsAuthError) as exc_info:
        refresh_youtube_access_token(
            {"client_id": "cid", "client_secret": secret_val, "refresh_token": refresh_val},
            transport=httpx.MockTransport(err_handler),
        )
    assert secret_val not in str(exc_info.value)
    assert refresh_val not in str(exc_info.value)


def test_youtube_analytics_fills_experiment_observations_and_drives_winner(
    client, make_tenant, no_enqueue, allow_public_dns, monkeypatch
):
    """YouTube Analytics API views/watch time auto-fill A/B observations for published variants, converge to a
    significant winner, update recommendations, remain idempotent on re-sync, and coexist with manual entry."""
    tenant_id, headers = make_tenant("yt-sync", plan="business")

    exp_resp = client.post(
        "/v1/experiments",
        json={"topic": "Why bridges sway in wind", "templates": ["bold", "karaoke"]},
        headers=headers,
    )
    assert exp_resp.status_code == 202, exp_resp.text
    exp = exp_resp.json()
    exp_id = exp["id"]
    job_a = exp["variants"][0]["job_id"]
    job_b = exp["variants"][1]["job_id"]

    yt_cred = {
        "client_id": "cid-123.apps.googleusercontent.com",
        "client_secret": "GOCSPX-secret-abc",
        "refresh_token": "1//0refresh-abc",
    }
    ch_id, pub_a = _seed_channel_and_publication(
        tenant_id,
        platform="youtube",
        external_video_id="yt_vid_A",
        job_id=job_a,
        title="Variant A Bold",
        bind_youtube_cred=yt_cred,
    )
    _, pub_b = _seed_channel_and_publication(
        tenant_id,
        platform="youtube",
        external_video_id="yt_vid_B",
        job_id=job_b,
        title="Variant B Karaoke",
        channel_id=ch_id,
    )

    today = utcnow().date()
    day1 = (today - timedelta(days=2)).isoformat()
    day2 = (today - timedelta(days=1)).isoformat()

    # 1. Approval gate: refusing without approve_live_pull or dry_run makes ZERO HTTP calls.
    calls: list[str] = []

    def mock_http(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.mock-yt-token"})
        filters = req.url.params.get("filters", "")
        if "yt_vid_A" in filters:
            # Variant A: 300 views / 1000 impressions (30% view rate), 25 min watch (1500s)
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "day"},
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "likes"},
                        {"name": "comments"},
                        {"name": "shares"},
                        {"name": "impressions"},
                    ],
                    "rows": [
                        [day1, 180, 15.0, 20, 4, 2, 600],
                        [day2, 120, 10.0, 15, 2, 1, 400],
                    ],
                },
            )
        if "yt_vid_B" in filters:
            # Variant B: 140 views / 1000 impressions (14% view rate), 10 min watch (600s)
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "day"},
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "likes"},
                        {"name": "comments"},
                        {"name": "shares"},
                        {"name": "impressions"},
                    ],
                    "rows": [
                        [day1, 80, 6.0, 8, 1, 1, 600],
                        [day2, 60, 4.0, 6, 1, 0, 400],
                    ],
                },
            )
        return httpx.Response(404, json={"error": "unexpected filter"})

    transport = httpx.MockTransport(mock_http)
    monkeypatch.setattr(
        post_analytics,
        "default_providers",
        lambda: {
            "youtube": YouTubePostMetricsClient(transport=transport),
            "tiktok": TikTokPostMetricsClient(transport=transport),
            "instagram": InstagramPostMetricsClient(transport=transport),
        },
    )
    orig_refresh = post_analytics.refresh_youtube_access_token
    monkeypatch.setattr(
        post_analytics,
        "refresh_youtube_access_token",
        lambda cred, **kw: orig_refresh(cred, transport=transport),
    )

    unapproved = client.post(f"/v1/experiments/{exp_id}/sync-analytics", json={}, headers=headers)
    assert unapproved.status_code == 422
    assert calls == []

    # 2. Dry-run preview discovers both auto-linked published variants with zero HTTP calls.
    preview = client.post(
        f"/v1/experiments/{exp_id}/sync-analytics",
        json={"dry_run": True},
        headers=headers,
    )
    assert preview.status_code == 200, preview.text
    preview_data = preview.json()
    assert preview_data["dry_run"] is True
    assert preview_data["targeted_count"] == 2
    assert all(t["credential_configured"] is True for t in preview_data["targets"])
    assert calls == []

    # 3. Live approved sync pulls YouTube Analytics API metrics and converges winner to A.
    synced = client.post(
        f"/v1/experiments/{exp_id}/sync-analytics",
        json={"approve_live_pull": True, "days": 7},
        headers=headers,
    )
    assert synced.status_code == 200, synced.text
    sync_body = synced.json()
    assert sync_body["dry_run"] is False
    assert sync_body["synced_count"] == 2
    assert sync_body["failed_count"] == 0
    assert len(sync_body["outcomes"]) == 2
    assert all(o["ok"] and o["synced_days"] == 2 for o in sync_body["outcomes"])

    refreshed = sync_body["experiment"]
    assert refreshed["auto_sync_observation_count"] == 4
    assert refreshed["manual_observation_count"] == 0
    assert refreshed["results"]["winner"] == "A"
    assert refreshed["results"]["p"] < 0.05
    assert refreshed["results"]["variants"]["A"]["views"] == 300
    assert refreshed["results"]["variants"]["A"]["watch_seconds"] == pytest.approx(1500.0)
    assert refreshed["results"]["variants"]["B"]["views"] == 140
    assert refreshed["results"]["variants"]["B"]["watch_seconds"] == pytest.approx(600.0)

    # Recommendation engine now picks "bold" (variant A's template)!
    rec = client.get("/v1/recommendations", headers=headers).json()
    assert rec["template"] == "bold"
    assert rec["confidence"] == "low"

    # 4. Idempotent re-sync of overlapping dates does NOT double-count views or snapshots.
    resynced = client.post(
        f"/v1/experiments/{exp_id}/sync-analytics",
        json={"approve_live_pull": True, "days": 7},
        headers=headers,
    )
    assert resynced.status_code == 200
    assert resynced.json()["experiment"]["results"]["variants"]["A"]["views"] == 300
    with session_scope() as db:
        snap_count = len(
            db.execute(select(PostMetricSnapshot).where(PostMetricSnapshot.tenant_id == uuid.UUID(tenant_id)))
            .scalars()
            .all()
        )
    assert snap_count == 4

    # 5. Manual observation entry STILL works and adds cleanly on top of auto-synced data.
    manual = client.post(
        f"/v1/experiments/{exp_id}/observations",
        json={"variant": "B", "impressions": 200, "views": 40, "watch_seconds": 180.0, "likes": 5},
        headers=headers,
    )
    assert manual.status_code == 201, manual.text
    after_manual = manual.json()
    assert after_manual["manual_observation_count"] == 1
    assert after_manual["auto_sync_observation_count"] == 4
    assert after_manual["results"]["variants"]["B"]["views"] == 180
    assert after_manual["results"]["variants"]["B"]["watch_seconds"] == pytest.approx(780.0)

    # 6. Stats page endpoints (/v1/analytics, /v1/analytics/posts, /v1/analytics/posts/{id}) show per-post metrics.
    stats = client.get("/v1/analytics?days=7", headers=headers)
    assert stats.status_code == 200
    stats_data = stats.json()
    assert stats_data["post_totals"]["views"] == 440
    assert stats_data["post_totals"]["watch_seconds"] == pytest.approx(2100.0)
    assert stats_data["post_totals"]["ctr"] == pytest.approx(440 / 2000)
    assert stats_data["by_platform"]["youtube"]["views"] == 440
    assert len(stats_data["posts"]) == 2

    posts_only = client.get("/v1/analytics/posts?days=7&platform=youtube", headers=headers)
    assert posts_only.status_code == 200
    assert posts_only.json()["totals"]["views"] == 440

    item = client.get(f"/v1/analytics/posts/{pub_a}?days=7", headers=headers)
    assert item.status_code == 200
    item_data = item.json()
    assert item_data["publication_id"] == str(pub_a)
    assert item_data["totals"]["views"] == 300
    assert item_data["totals"]["engagement_rate"] == pytest.approx((35 + 6 + 3) / 300)
    assert len(item_data["daily"]) == 2


def test_tiktok_instagram_sync_honest_ctr_and_explicit_bind(
    client, make_tenant, no_enqueue, allow_public_dns, monkeypatch
):
    """TikTok and Instagram posts sync through ChannelPlatformAccount tokens, preserve honest ctr=None
    when impressions are absent, and support explicit experiment binding."""
    tenant_id, headers = make_tenant("social-sync", plan="business")
    exp = client.post(
        "/v1/experiments",
        json={"topic": "Coffee extraction science", "templates": ["bold", "calm"]},
        headers=headers,
    ).json()
    exp_id = exp["id"]

    ch_id, pub_tt = _seed_channel_and_publication(
        tenant_id,
        platform="tiktok",
        external_video_id="7412345678901234567",
        title="TikTok Cut",
        social_token="tt-sealed-token-secret-1",
    )
    _, pub_ig = _seed_channel_and_publication(
        tenant_id,
        platform="instagram",
        external_video_id="18000000000000001",
        title="Instagram Reel",
        social_token="ig-sealed-token-secret-2",
        channel_id=ch_id,
    )

    # Explicitly bind TikTok post to variant A and Instagram post to variant B.
    b1 = client.post(
        f"/v1/experiments/{exp_id}/publications",
        json={"publication_id": str(pub_tt), "variant": "A"},
        headers=headers,
    )
    assert b1.status_code == 201, b1.text
    assert b1.json()["variant_key"] == "A"

    b2 = client.post(
        f"/v1/experiments/{exp_id}/publications",
        json={"publication_id": str(pub_ig), "variant": "B"},
        headers=headers,
    )
    assert b2.status_code == 201, b2.text

    # Re-binding pub_tt to a different variant is rejected (422).
    conflict = client.post(
        f"/v1/experiments/{exp_id}/publications",
        json={"publication_id": str(pub_tt), "variant": "B"},
        headers=headers,
    )
    assert conflict.status_code == 422

    today_iso = utcnow().date().isoformat()

    def mock_social_http(req: httpx.Request) -> httpx.Response:
        if req.url.host == "open.tiktokapis.com":
            assert req.headers["Authorization"] == "Bearer tt-sealed-token-secret-1"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "videos": [
                            {
                                "id": "7412345678901234567",
                                "view_count": 500,
                                "like_count": 45,
                                "comment_count": 5,
                                "share_count": 10,
                                "total_time_watched": 3500.0,
                            }
                        ]
                    }
                },
            )
        if req.url.host == "graph.facebook.com":
            assert req.headers["Authorization"] == "Bearer ig-sealed-token-secret-2"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"name": "views", "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 400}]},
                        {"name": "likes", "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 30}]},
                        {"name": "comments", "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 4}]},
                        {"name": "shares", "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 6}]},
                        {
                            "name": "ig_reels_video_view_total_time",
                            "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 2400000}],
                        },
                        {"name": "impressions", "values": [{"end_time": f"{today_iso}T00:00:00+0000", "value": 1000}]},
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_social_http)
    monkeypatch.setattr(
        post_analytics,
        "default_providers",
        lambda: {
            "youtube": YouTubePostMetricsClient(transport=transport),
            "tiktok": TikTokPostMetricsClient(transport=transport),
            "instagram": InstagramPostMetricsClient(transport=transport),
        },
    )

    sync = client.post(
        "/v1/analytics/posts/sync",
        json={"approve_live_pull": True, "days": 7},
        headers=headers,
    )
    assert sync.status_code == 200, sync.text
    assert sync.json()["synced_count"] == 2

    posts = client.get("/v1/analytics/posts?days=7", headers=headers).json()
    by_id = {p["publication_id"]: p for p in posts["posts"]}
    # TikTok omitted impressions -> CTR MUST be None (honest CTR, never fabricated!).
    assert by_id[str(pub_tt)]["views"] == 500
    assert by_id[str(pub_tt)]["impressions"] is None
    assert by_id[str(pub_tt)]["ctr"] is None
    assert by_id[str(pub_tt)]["engagement_rate"] == pytest.approx(60 / 500)

    # Instagram included real impressions=1000 -> CTR is 400 / 1000 = 0.4, watch_seconds = 2400s (from ms).
    assert by_id[str(pub_ig)]["views"] == 400
    assert by_id[str(pub_ig)]["watch_seconds"] == pytest.approx(2400.0)
    assert by_id[str(pub_ig)]["impressions"] == 1000
    assert by_id[str(pub_ig)]["ctr"] == pytest.approx(0.4)

    # Overall totals CTR uses ONLY impression-backed views (400 / 1000 = 0.4), NOT (900 / 1000)!
    assert posts["totals"]["views"] == 900
    assert posts["totals"]["impressions"] == 1000
    assert posts["totals"]["ctr"] == pytest.approx(0.4)


def test_tenant_isolation_returns_404_for_every_post_analytics_resource(client, make_tenant, no_enqueue):
    """Tenant B gets 404 (never 403 or 200) for Tenant A's publications, experiments, bindings, and sync targets."""
    tenant_a, ha = make_tenant("iso-pa-a", plan="business")
    tenant_b, hb = make_tenant("iso-pa-b", plan="business")

    exp_a = client.post(
        "/v1/experiments", json={"topic": "Tenant A secret topic", "templates": ["bold", "calm"]}, headers=ha
    ).json()
    exp_b = client.post(
        "/v1/experiments", json={"topic": "Tenant B own topic", "templates": ["bold", "calm"]}, headers=hb
    ).json()
    _, pub_a = _seed_channel_and_publication(
        tenant_a, platform="youtube", external_video_id="yt_secret_A", title="Secret A Video"
    )
    _, pub_b = _seed_channel_and_publication(
        tenant_b, platform="youtube", external_video_id="yt_own_B", title="Own B Video"
    )

    for resp in (
        client.get(f"/v1/analytics/posts/{pub_a}", headers=hb),
        client.post(
            "/v1/analytics/posts/sync",
            json={"publication_id": str(pub_a), "dry_run": True},
            headers=hb,
        ),
        client.get(f"/v1/experiments/{exp_a['id']}/publications", headers=hb),
        client.post(
            f"/v1/experiments/{exp_a['id']}/publications",
            json={"publication_id": str(pub_b), "variant": "A"},
            headers=hb,
        ),
        client.post(
            f"/v1/experiments/{exp_b['id']}/publications",
            json={"publication_id": str(pub_a), "variant": "A"},
            headers=hb,
        ),
        client.post(
            f"/v1/experiments/{exp_a['id']}/sync-analytics",
            json={"dry_run": True},
            headers=hb,
        ),
    ):
        assert resp.status_code == 404, f"expected 404, got {resp.status_code}: {resp.text}"

    # Tenant B's list endpoints never expose Tenant A's publication.
    b_posts = client.get("/v1/analytics/posts", headers=hb).json()
    assert all(p["publication_id"] != str(pub_a) for p in b_posts["posts"])
    assert "Secret A Video" not in json.dumps(b_posts)


def test_partial_error_isolation_and_secret_scrubbing(client, make_tenant, no_enqueue, allow_public_dns, monkeypatch):
    """When one platform fails with auth error containing a secret token, partial_ok records a scrubbed error
    and fail-fast returns 502 with secrets redacted."""
    tenant_id, headers = make_tenant("err-iso", plan="business")
    leaked_secret = "tt-super-sensitive-bearer-999"
    _, pub_tt = _seed_channel_and_publication(
        tenant_id,
        platform="tiktok",
        external_video_id="7419999999999999999",
        title="Failing TikTok",
        social_token=leaked_secret,
    )

    def failing_http(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"invalid Authorization: Bearer {leaked_secret}")

    transport = httpx.MockTransport(failing_http)
    monkeypatch.setattr(
        post_analytics,
        "default_providers",
        lambda: {
            "youtube": YouTubePostMetricsClient(transport=transport),
            "tiktok": TikTokPostMetricsClient(transport=transport),
            "instagram": InstagramPostMetricsClient(transport=transport),
        },
    )

    # partial_ok=True succeeds with failed_count=1 and scrubbed error string.
    res = client.post(
        "/v1/analytics/posts/sync",
        json={"approve_live_pull": True, "partial_ok": True},
        headers=headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["failed_count"] == 1
    assert leaked_secret not in json.dumps(body)
    assert "[REDACTED]" in (body["outcomes"][0]["error"] or "")

    # partial_ok=False surfaces 502 with secret scrubbed.
    fail_fast = client.post(
        "/v1/analytics/posts/sync",
        json={"approve_live_pull": True, "partial_ok": False},
        headers=headers,
    )
    assert fail_fast.status_code == 502
    assert leaked_secret not in fail_fast.text

    # Unconfigured credentials return 501 when partial_ok=False.
    _, pub_unconf = _seed_channel_and_publication(
        tenant_id,
        platform="youtube",
        external_video_id="yt_unconf_1",
        title="No Creds YT",
        bind_youtube_cred=None,
    )
    unconf = client.post(
        "/v1/analytics/posts/sync",
        json={"publication_id": str(pub_unconf), "approve_live_pull": True, "partial_ok": False},
        headers=headers,
    )
    assert unconf.status_code == 501


def test_graphql_post_analytics_parity_and_tenant_isolation(client, make_tenant, no_enqueue):
    """GraphQL queries and mutations mirror REST post-analytics endpoints and enforce cross-tenant 404."""
    tenant_a, ha = make_tenant("gql-pa-a", plan="business")
    _, hb = make_tenant("gql-pa-b", plan="business")
    exp = client.post(
        "/v1/experiments", json={"topic": "GraphQL analytics test", "templates": ["bold", "calm"]}, headers=ha
    ).json()
    _, pub_id = _seed_channel_and_publication(
        tenant_a, platform="youtube", external_video_id="yt_gql_1", title="GQL Video"
    )

    bind_q = """
    mutation($exp: UUID!, $pub: UUID!) {
      bindExperimentPublication(experimentId: $exp, publicationId: $pub, variant: "A") {
        publicationId
        experimentId
        variantKey
        platform
      }
    }
    """
    r_bind = client.post(
        "/v1/graphql",
        json={"query": bind_q, "variables": {"exp": exp["id"], "pub": str(pub_id)}},
        headers=ha,
    )
    assert r_bind.status_code == 200 and not r_bind.json().get("errors"), r_bind.text
    assert r_bind.json()["data"]["bindExperimentPublication"]["variantKey"] == "A"

    query_q = """
    query($exp: UUID!, $pub: UUID!) {
      postAnalytics(days: 7) { windowDays totals { views } posts { publicationId platform variantKey } }
      publicationAnalytics(publicationId: $pub, days: 7) { publicationId totals { views } }
      experimentPublications(experimentId: $exp) { experimentId publications { publicationId variantKey } }
    }
    """
    r_q = client.post(
        "/v1/graphql",
        json={"query": query_q, "variables": {"exp": exp["id"], "pub": str(pub_id)}},
        headers=ha,
    )
    assert r_q.status_code == 200 and not r_q.json().get("errors"), r_q.text
    data = r_q.json()["data"]
    assert data["postAnalytics"]["windowDays"] == 7
    assert data["publicationAnalytics"]["publicationId"] == str(pub_id)
    assert data["experimentPublications"]["publications"][0]["variantKey"] == "A"

    # Dry-run sync mutation over GraphQL
    sync_q = """
    mutation($exp: UUID!) {
      syncExperimentAnalytics(experimentId: $exp, dryRun: true) {
        dryRun
        targetedCount
        experimentId
      }
    }
    """
    r_sync = client.post("/v1/graphql", json={"query": sync_q, "variables": {"exp": exp["id"]}}, headers=ha)
    assert r_sync.status_code == 200 and not r_sync.json().get("errors"), r_sync.text
    assert r_sync.json()["data"]["syncExperimentAnalytics"]["dryRun"] is True
    assert r_sync.json()["data"]["syncExperimentAnalytics"]["targetedCount"] == 1

    # Cross-tenant GraphQL lookup returns NOT_FOUND error (never data)
    other_q = "query($pub: UUID!) { publicationAnalytics(publicationId: $pub) { publicationId } }"
    r_other = client.post(
        "/v1/graphql",
        json={"query": other_q, "variables": {"pub": str(pub_id)}},
        headers=hb,
    )
    assert r_other.status_code == 200
    assert r_other.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"
