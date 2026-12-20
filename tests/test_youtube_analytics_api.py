"""Postgres-backed REST, GraphQL, and conversational agent integration tests for VS-12-007
(job-linked YouTube Analytics v2 ingestion, retention curves, idempotent re-ingestion,
strictly separated Shorts vs long-form summaries, and No-Fake-CTR enforcement).

All third-party YouTube Analytics v2 HTTP traffic is mocked via `httpx.MockTransport`; zero live network calls.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select

import video_studio.api  # noqa: F401
from video_studio import youtube_analytics as yta
from video_studio import youtube_analytics_api
from video_studio.agent import tools as agent_tools
from video_studio.config import get_settings
from video_studio.db import (
    ChannelProfile,
    Job,
    JobStatus,
    Publication,
    PublicationState,
    YouTubeVideoAnalytics,
    session_scope,
)
from video_studio.tenant_secrets import seal

pytestmark = pytest.mark.db

ACCESS_TOKEN = "ya29.test-youtube-analytics-secret-token"


def _seed_tenant_youtube_data(
    tenant_id: uuid.UUID,
    *,
    bind_credential: bool = True,
    yt_channel_id: str = "UC_YTA_12345678901234567",
) -> dict[str, uuid.UUID]:
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    settings = get_settings()
    with session_scope() as db:
        ch = ChannelProfile(
            tenant_id=tenant_id,
            slug=f"yt-{uuid.uuid4().hex[:8]}",
            name="YouTube Main",
            youtube_channel_id=yt_channel_id,
            created_at=now,
            updated_at=now,
        )
        if bind_credential:
            ch.credential_sealed = seal(
                settings.signing_secret,
                tenant_id,
                json.dumps(
                    {
                        "client_id": "cid",
                        "client_secret": "csec",
                        "refresh_token": "rtok",
                        "access_token": ACCESS_TOKEN,
                    }
                ),
            )
            ch.credential_channel_id = yt_channel_id
            ch.credential_bound_at = now
        db.add(ch)
        db.flush()

        short_job = Job(
            tenant_id=tenant_id,
            topic="58s vertical short",
            status=JobStatus.SUCCEEDED,
            result={"width": 1080, "height": 1920, "duration_ms": 58_000},
            created_at=now,
            finished_at=now,
        )
        long_job = Job(
            tenant_id=tenant_id,
            topic="12m long-form deep dive",
            status=JobStatus.SUCCEEDED,
            result={"width": 1920, "height": 1080, "duration_ms": 720_000},
            created_at=now,
            finished_at=now,
        )
        db.add_all([short_job, long_job])
        db.flush()

        pub_short = Publication(
            tenant_id=tenant_id,
            channel_profile_id=ch.id,
            platform="youtube",
            job_id=short_job.id,
            state=PublicationState.PUBLISHED,
            artifact_path="/data/short.mp4",
            artifact_sha256="a" * 64,
            meta={"title": "Vertical Short #Shorts", "kind": "short"},
            external_video_id="yt_short_v1",
            created_at=now,
            updated_at=now,
        )
        pub_long = Publication(
            tenant_id=tenant_id,
            channel_profile_id=ch.id,
            platform="youtube",
            job_id=long_job.id,
            state=PublicationState.PUBLISHED,
            artifact_path="/data/long.mp4",
            artifact_sha256="b" * 64,
            meta={"title": "Long Deep Dive", "kind": "video"},
            external_video_id="yt_long_v1",
            created_at=now,
            updated_at=now,
        )
        # Non-YouTube publication must be ignored during YouTube Analytics ingestion.
        pub_tiktok = Publication(
            tenant_id=tenant_id,
            channel_profile_id=ch.id,
            platform="tiktok",
            job_id=short_job.id,
            state=PublicationState.PUBLISHED,
            artifact_path="/data/tiktok.mp4",
            artifact_sha256="c" * 64,
            meta={"title": "TikTok mirror", "kind": "short"},
            external_video_id="tt_12345",
            created_at=now,
            updated_at=now,
        )
        db.add_all([pub_short, pub_long, pub_tiktok])
        db.flush()
        return {
            "channel_id": ch.id,
            "short_job_id": short_job.id,
            "long_job_id": long_job.id,
            "pub_short_id": pub_short.id,
            "pub_long_id": pub_long.id,
            "pub_tiktok_id": pub_tiktok.id,
        }


def _mock_youtube_transport(state: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "youtubeanalytics.googleapis.com"
        assert request.headers.get("Authorization") == f"Bearer {ACCESS_TOKEN}"
        params = dict(request.url.params)
        filt = params.get("filters", "")
        dims = params.get("dimensions", "")
        metrics = params.get("metrics", "")
        state.setdefault("calls", []).append(params)
        run = state.get("run", 1)

        if "video==yt_short_v1" in filt:
            if dims == "elapsedVideoTimeRatio":
                # Retention unavailable (<48h) on run 1, available on run 2.
                if run == 1:
                    return httpx.Response(200, json={"columnHeaders": [], "rows": []})
                return httpx.Response(
                    200,
                    json={
                        "columnHeaders": [
                            {"name": "elapsedVideoTimeRatio"},
                            {"name": "audienceWatchRatio"},
                            {"name": "relativeRetentionPerformance"},
                        ],
                        "rows": [[0.0, 1.0, 0.72], [0.5, 0.81, 0.79], [1.0, 0.65, 0.74]],
                    },
                )
            # Shorts must NEVER even ask for thumbnail impression metrics.
            assert "videoThumbnailImpressions" not in metrics
            views = 5000 if run == 1 else 8400
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "averageViewDuration"},
                        {"name": "averageViewPercentage"},
                        {"name": "subscribersGained"},
                        {"name": "subscribersLost"},
                        {"name": "likes"},
                        {"name": "comments"},
                        {"name": "shares"},
                    ],
                    "rows": [[views, 210.5 * run, 42.1, 88.5, 30 * run, 2, 410, 19, 27]],
                },
            )

        if "video==yt_long_v1" in filt:
            if dims == "elapsedVideoTimeRatio":
                return httpx.Response(
                    200,
                    json={
                        "columnHeaders": [
                            {"name": "elapsedVideoTimeRatio"},
                            {"name": "audienceWatchRatio"},
                            {"name": "relativeRetentionPerformance"},
                        ],
                        "rows": [[0.0, 1.0, 0.60], [0.5, 0.52, 0.58]],
                    },
                )
            assert "videoThumbnailImpressions" in metrics
            views = 1200 if run == 1 else 1900
            impressions = 20_000 if run == 1 else 25_000
            ctr = 6.25 if run == 1 else 7.1
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "averageViewDuration"},
                        {"name": "averageViewPercentage"},
                        {"name": "subscribersGained"},
                        {"name": "subscribersLost"},
                        {"name": "likes"},
                        {"name": "comments"},
                        {"name": "shares"},
                        {"name": "videoThumbnailImpressions"},
                        {"name": "videoThumbnailImpressionsClickRate"},
                    ],
                    "rows": [[views, 360.0 * run, 180.0, 45.0, 55 * run, 4, 150, 22, 11, impressions, ctr]],
                },
            )

        return httpx.Response(404, json={"error": {"message": f"unexpected filter {filt}"}})

    return httpx.MockTransport(handler)


def test_youtube_analytics_ingest_idempotent_separation_isolation_graphql_and_agent(client, make_tenant, monkeypatch):
    tid_a_str, auth_a = make_tenant(f"yta-a-{uuid.uuid4().hex[:8]}")
    tid_b_str, auth_b = make_tenant(f"yta-b-{uuid.uuid4().hex[:8]}")
    tid_a = uuid.UUID(tid_a_str)
    tid_b = uuid.UUID(tid_b_str)

    seeded_a = _seed_tenant_youtube_data(tid_a)
    _seed_tenant_youtube_data(tid_b, yt_channel_id="UC_YTA_99999999999999999")

    state: dict = {"run": 1, "calls": []}
    transport = _mock_youtube_transport(state)
    monkeypatch.setattr(
        youtube_analytics_api,
        "CLIENT_FACTORY",
        lambda token: yta.YouTubeAnalyticsClient(token, transport=transport),
    )

    # 1. Definitions endpoint exposes canonical schema and metric definitions.
    defs = client.get("/v1/analytics/youtube/definitions", headers=auth_a)
    assert defs.status_code == 200
    defs_json = defs.json()
    assert defs_json["schema_version"] == yta.SCHEMA_VERSION
    assert {"views", "watch_time_minutes", "avg_view_duration_seconds", "subscribers_gained", "impressions_ctr"} <= set(
        defs_json["metric_definitions"]
    )

    # 2. Live pull without approval or dry_run is rejected with 422 and zero HTTP calls.
    unapproved = client.post(
        "/v1/analytics/youtube/ingest",
        json={"start_date": "2026-11-01", "end_date": "2026-11-28"},
        headers=auth_a,
    )
    assert unapproved.status_code == 422
    assert state["calls"] == []

    # 3. Dry-run previews only YouTube publications (skips TikTok), reports short vs long_form & credential status.
    dry = client.post(
        "/v1/analytics/youtube/ingest",
        json={"start_date": "2026-11-01", "end_date": "2026-11-28", "dry_run": True},
        headers=auth_a,
    )
    assert dry.status_code == 200, dry.text
    dry_doc = dry.json()
    assert dry_doc["dry_run"] is True
    assert dry_doc["targeted_count"] == 2
    assert {t["external_video_id"]: t["video_format"] for t in dry_doc["targets"]} == {
        "yt_short_v1": "short",
        "yt_long_v1": "long_form",
    }
    assert all(t["credential_configured"] for t in dry_doc["targets"])
    assert state["calls"] == []

    # Targeting a TikTok publication explicitly is refused with 422.
    bad_plat = client.post(
        "/v1/analytics/youtube/ingest",
        json={
            "start_date": "2026-11-01",
            "end_date": "2026-11-28",
            "publication_id": str(seeded_a["pub_tiktok_id"]),
            "dry_run": True,
        },
        headers=auth_a,
    )
    assert bad_plat.status_code == 422

    # 4. Run 1 live ingestion: stores per-video metrics, retention where available, period, retrieved_at, definitions.
    ing1 = client.post(
        "/v1/analytics/youtube/ingest",
        json={"start_date": "2026-11-01", "end_date": "2026-11-28", "approve_live_pull": True},
        headers=auth_a,
    )
    assert ing1.status_code == 200, ing1.text
    doc1 = ing1.json()
    assert doc1["ingested_count"] == 2 and doc1["failed_count"] == 0
    by_vid_1 = {r["external_video_id"]: r for r in doc1["records"]}
    short_1 = by_vid_1["yt_short_v1"]
    long_1 = by_vid_1["yt_long_v1"]

    assert short_1["video_format"] == "short"
    assert short_1["job_id"] == str(seeded_a["short_job_id"])
    assert short_1["views"] == 5000
    assert short_1["subscribers_gained"] == 30
    assert short_1["impressions"] is None and short_1["impressions_ctr"] is None  # No fake CTR on Shorts
    assert short_1["retention_curve"] is None and short_1["retention_available"] is False
    assert short_1["period_start"] == "2026-11-01" and short_1["period_end"] == "2026-11-28"
    assert short_1["retrieved_at"] and short_1["metric_definitions"]["views"]["youtube_metric"] == "views"

    assert long_1["video_format"] == "long_form"
    assert long_1["job_id"] == str(seeded_a["long_job_id"])
    assert long_1["views"] == 1200
    assert long_1["impressions"] == 20_000 and long_1["impressions_ctr"] == 6.25
    assert long_1["retention_available"] is True and len(long_1["retention_curve"]) == 2

    # Strictly separated summary: Shorts CTR is None, Long-form CTR is 6.25.
    assert doc1["summary"]["shorts"]["total_views"] == 5000
    assert doc1["summary"]["shorts"]["total_impressions"] is None
    assert doc1["summary"]["shorts"]["weighted_impressions_ctr"] is None
    assert doc1["summary"]["long_form"]["total_views"] == 1200
    assert doc1["summary"]["long_form"]["total_impressions"] == 20_000
    assert doc1["summary"]["long_form"]["weighted_impressions_ctr"] == 6.25

    # 5. Run 2 idempotent re-ingestion of the exact same window updates metrics + retention while preserving record_id.
    state["run"] = 2
    ing2 = client.post(
        "/v1/analytics/youtube/ingest",
        json={"start_date": "2026-11-01", "end_date": "2026-11-28", "approve_live_pull": True},
        headers=auth_a,
    )
    assert ing2.status_code == 200, ing2.text
    by_vid_2 = {r["external_video_id"]: r for r in ing2.json()["records"]}
    assert by_vid_2["yt_short_v1"]["record_id"] == short_1["record_id"]
    assert by_vid_2["yt_short_v1"]["views"] == 8400
    assert by_vid_2["yt_short_v1"]["retention_available"] is True
    assert len(by_vid_2["yt_short_v1"]["retention_curve"]) == 3
    assert by_vid_2["yt_long_v1"]["record_id"] == long_1["record_id"]
    assert by_vid_2["yt_long_v1"]["views"] == 1900
    assert by_vid_2["yt_long_v1"]["impressions_ctr"] == 7.1

    # DB still has exactly 2 rows for tenant A (no duplicates).
    with session_scope() as db:
        rows_a = (
            db.execute(select(YouTubeVideoAnalytics).where(YouTubeVideoAnalytics.tenant_id == tid_a)).scalars().all()
        )
        assert len(rows_a) == 2

    # 6. Read endpoints: list, summary, job, record.
    listed = client.get("/v1/analytics/youtube?video_format=short", headers=auth_a)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1 and listed.json()["records"][0]["external_video_id"] == "yt_short_v1"

    summary = client.get("/v1/analytics/youtube/summary", headers=auth_a)
    assert summary.status_code == 200
    s_doc = summary.json()
    assert s_doc["shorts"]["total_views"] == 8400 and s_doc["shorts"]["weighted_impressions_ctr"] is None
    assert s_doc["long_form"]["total_views"] == 1900 and s_doc["long_form"]["weighted_impressions_ctr"] == 7.1

    job_resp = client.get(f"/v1/analytics/youtube/jobs/{seeded_a['long_job_id']}", headers=auth_a)
    assert job_resp.status_code == 200
    assert job_resp.json()["count"] == 1 and job_resp.json()["records"][0]["external_video_id"] == "yt_long_v1"

    rec_resp = client.get(f"/v1/analytics/youtube/records/{long_1['record_id']}", headers=auth_a)
    assert rec_resp.status_code == 200
    assert rec_resp.json()["external_video_id"] == "yt_long_v1"

    # 7. Strict tenant isolation: tenant B sees 0 rows and gets 404 (never 403) on tenant A's IDs.
    assert client.get("/v1/analytics/youtube", headers=auth_b).json()["count"] == 0
    assert client.get("/v1/analytics/youtube/summary", headers=auth_b).json()["shorts"]["video_count"] == 0
    assert client.get(f"/v1/analytics/youtube/jobs/{seeded_a['long_job_id']}", headers=auth_b).status_code == 404
    assert client.get(f"/v1/analytics/youtube/records/{long_1['record_id']}", headers=auth_b).status_code == 404
    assert (
        client.post(
            "/v1/analytics/youtube/ingest",
            json={"job_id": str(seeded_a["long_job_id"]), "dry_run": True},
            headers=auth_b,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/analytics/youtube/ingest",
            json={"publication_id": str(seeded_a["pub_long_id"]), "dry_run": True},
            headers=auth_b,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/analytics/youtube/ingest",
            json={"channel_profile_id": str(seeded_a["channel_id"]), "dry_run": True},
            headers=auth_b,
        ).status_code
        == 404
    )

    # 8. GraphQL parity: query + dry-run mutation return matching typed data and enforce tenant isolation.
    gql_q = """
    query($jobId: UUID!, $recId: UUID!) {
      youtubeAnalyticsSummary {
        schemaVersion
        shorts { videoFormat totalViews weightedImpressionsCtr }
        longForm { videoFormat totalViews totalImpressions weightedImpressionsCtr }
      }
      youtubeJobAnalytics(jobId: $jobId) {
        jobId
        count
        records { externalVideoId retentionAvailable views impressionsCtr }
      }
      youtubeAnalyticsRecord(recordId: $recId) {
        recordId
        externalVideoId
        retentionCurve { elapsedRatio audienceWatchRatio }
      }
      youtubeAnalyticsDefinitions { schemaVersion }
    }
    """
    gql_res = client.post(
        "/v1/graphql",
        json={
            "query": gql_q,
            "variables": {"jobId": str(seeded_a["long_job_id"]), "recId": long_1["record_id"]},
        },
        headers=auth_a,
    )
    assert gql_res.status_code == 200, gql_res.text
    gql_body = gql_res.json()
    assert "errors" not in gql_body, gql_body
    gdata = gql_body["data"]
    assert gdata["youtubeAnalyticsSummary"]["shorts"]["totalViews"] == 8400
    assert gdata["youtubeAnalyticsSummary"]["shorts"]["weightedImpressionsCtr"] is None
    assert gdata["youtubeAnalyticsSummary"]["longForm"]["weightedImpressionsCtr"] == 7.1
    assert gdata["youtubeJobAnalytics"]["records"][0]["views"] == 1900
    assert len(gdata["youtubeAnalyticsRecord"]["retentionCurve"]) == 2
    assert gdata["youtubeAnalyticsDefinitions"]["schemaVersion"] == yta.SCHEMA_VERSION

    gql_mut = """
    mutation {
      ingestYoutubeAnalytics(startDate: "2026-11-01", endDate: "2026-11-28", dryRun: true) {
        dryRun
        targetedCount
        ingestedCount
      }
    }
    """
    gql_m_res = client.post("/v1/graphql", json={"query": gql_mut}, headers=auth_a)
    assert gql_m_res.status_code == 200
    assert gql_m_res.json()["data"]["ingestYoutubeAnalytics"]["targetedCount"] == 2

    # 9. Conversational agent tools invoke real handlers with tenant scoping.
    with session_scope() as db:
        ctx_a = agent_tools.Context(tid_a, uuid.uuid4(), "tu_1", db, uuid.uuid4())
        ctx_b = agent_tools.Context(tid_b, uuid.uuid4(), "tu_2", db, uuid.uuid4())
        tool_map = {t.name: t for t in agent_tools.TOOLS}
        assert tool_map["get_youtube_analytics_definitions"].handler(ctx_a, agent_tools.Nothing())[
            "schema_version"
        ] == (yta.SCHEMA_VERSION)
        sum_a = tool_map["get_youtube_analytics_summary"].handler(ctx_a, agent_tools.YouTubeAnalyticsSummaryQuery())
        assert sum_a["shorts"]["total_views"] == 8400 and sum_a["long_form"]["weighted_impressions_ctr"] == 7.1
        list_a = tool_map["list_youtube_analytics"].handler(
            ctx_a, agent_tools.ListYouTubeAnalytics(video_format="long_form")
        )
        assert list_a["count"] == 1
        job_a = tool_map["get_youtube_job_analytics"].handler(ctx_a, agent_tools.JobRef(job_id=seeded_a["long_job_id"]))
        assert job_a["records"][0]["external_video_id"] == "yt_long_v1"
        rec_a = tool_map["get_youtube_analytics_record"].handler(
            ctx_a, agent_tools.YouTubeAnalyticsRecordRef(record_id=uuid.UUID(long_1["record_id"]))
        )
        assert rec_a["record_id"] == long_1["record_id"]
        # Cross-tenant agent lookup raises 404 HTTPException.
        with pytest.raises(Exception) as exc_info:
            tool_map["get_youtube_job_analytics"].handler(ctx_b, agent_tools.JobRef(job_id=seeded_a["long_job_id"]))
        assert getattr(exc_info.value, "status_code", None) == 404


def test_youtube_analytics_missing_credential_returns_501_and_scrubs_tokens(client, make_tenant, monkeypatch):
    tid_str, auth = make_tenant(f"yta-nocred-{uuid.uuid4().hex[:8]}")
    _seed_tenant_youtube_data(uuid.UUID(tid_str), bind_credential=False)

    # partial_ok=False returns 501 Not Implemented when no channel OAuth credential is bound.
    resp = client.post(
        "/v1/analytics/youtube/ingest",
        json={
            "start_date": "2026-11-01",
            "end_date": "2026-11-28",
            "approve_live_pull": True,
            "partial_ok": False,
        },
        headers=auth,
    )
    assert resp.status_code == 501

    # partial_ok=True records per-target failure without crashing the batch.
    resp_partial = client.post(
        "/v1/analytics/youtube/ingest",
        json={
            "start_date": "2026-11-01",
            "end_date": "2026-11-28",
            "approve_live_pull": True,
            "partial_ok": True,
        },
        headers=auth,
    )
    assert resp_partial.status_code == 200
    body = resp_partial.json()
    assert body["failed_count"] == 2 and body["ingested_count"] == 0

    # Upstream auth failure scrubs OAuth token from error detail.
    tid2_str, auth2 = make_tenant(f"yta-err-{uuid.uuid4().hex[:8]}")
    _seed_tenant_youtube_data(uuid.UUID(tid2_str), bind_credential=True, yt_channel_id="UC_YTA_ERR12345678901234")
    err_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            401,
            json={"error": {"message": f"Invalid credentials Bearer {ACCESS_TOKEN}"}},
        )
    )
    monkeypatch.setattr(
        youtube_analytics_api,
        "CLIENT_FACTORY",
        lambda token: yta.YouTubeAnalyticsClient(token, transport=err_transport),
    )
    resp_err = client.post(
        "/v1/analytics/youtube/ingest",
        json={
            "start_date": "2026-11-01",
            "end_date": "2026-11-28",
            "approve_live_pull": True,
            "partial_ok": False,
        },
        headers=auth2,
    )
    assert resp_err.status_code == 502
    assert ACCESS_TOKEN not in resp_err.text
