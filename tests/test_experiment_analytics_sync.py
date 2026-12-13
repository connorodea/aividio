"""Tests for multi-platform post analytics sync into A/B experiments and unified stats."""

from __future__ import annotations

import socket
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio.analytics import JobRow
from video_studio.experiment_analytics_sync import (
    DailyPostMetrics,
    ExperimentAnalyticsSyncStore,
    ExperimentSyncError,
    ExperimentSyncNotFoundError,
    InstagramPostMetricsClient,
    PlatformMetricsAuthError,
    PlatformNotConfiguredError,
    SyncPostOutcome,
    TikTokPostMetricsClient,
    YouTubePostMetricsClient,
)
from video_studio.experiments import Observation
from video_studio.providers import netguard


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve allowlisted analytics hosts to public IPs without live network DNS."""
    host_ips = {
        "youtubeanalytics.googleapis.com": "142.250.80.10",
        "www.googleapis.com": "142.250.80.11",
        "open.tiktokapis.com": "34.120.50.20",
        "graph.facebook.com": "157.240.22.35",
    }

    def fake_resolve(host: str, port: int, proto: int = 0) -> list[tuple[Any, ...]]:
        ip = host_ips.get(host)
        if ip is None:
            raise socket.gaierror(f"unmapped host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    monkeypatch.setattr(netguard, "_resolve", fake_resolve)


def test_youtube_client_dynamic_columns_fallback_ssrf_redirect_and_token_scrubbing(
    public_dns: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_token = "ya29.super-secret-oauth-token-value-999"

    # 1. Dynamic columnHeaders order + estimatedMinutesWatched * 60 -> watch_seconds + impressions.
    def handler_with_impressions(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {secret_token}"
        assert request.url.params["dimensions"] == "day"
        assert request.url.params["filters"] == "video==yt_vid_01"
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "likes"},
                    {"name": "day"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "views"},
                    {"name": "impressions"},
                    {"name": "comments"},
                    {"name": "shares"},
                ],
                "rows": [
                    [45, "2026-10-02", 12.5, 400, 2500, 9, 6],
                    [30, "2026-10-01", 8.0, 250, 1500, 4, 2],
                ],
            },
        )

    yt_client = YouTubePostMetricsClient(transport=httpx.MockTransport(handler_with_impressions))
    rows = yt_client.fetch_daily_metrics(
        "yt_vid_01",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 2),
        credentials={"access_token": secret_token},
    )
    assert [r.metric_date for r in rows] == [date(2026, 10, 1), date(2026, 10, 2)]
    assert rows[0] == DailyPostMetrics(
        metric_date=date(2026, 10, 1),
        views=250,
        watch_seconds=480.0,
        likes=30,
        comments=4,
        shares=2,
        impressions=1500,
    )
    assert rows[0].ctr == pytest.approx(250 / 1500)
    assert rows[1].watch_seconds == pytest.approx(750.0)

    # 2. Fallback when impressions metric returns 400 -> retries without impressions, ctr is None (never faked).
    calls: list[str] = []

    def handler_fallback(request: httpx.Request) -> httpx.Response:
        metrics_param = request.url.params["metrics"]
        calls.append(metrics_param)
        if "impressions" in metrics_param:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown metric impressions for day dimension"}},
            )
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
                ],
                "rows": [["2026-10-03", 180, 6.25, 22, 3, 1]],
            },
        )

    yt_fallback = YouTubePostMetricsClient(transport=httpx.MockTransport(handler_fallback))
    fb_rows = yt_fallback.fetch_daily_metrics(
        "yt_vid_02",
        start_date=date(2026, 10, 3),
        end_date=date(2026, 10, 3),
        credentials={"access_token": secret_token},
    )
    assert len(calls) == 2
    assert len(fb_rows) == 1
    assert fb_rows[0].impressions is None
    assert fb_rows[0].ctr is None
    assert fb_rows[0].watch_seconds == pytest.approx(375.0)

    # 3. Missing credentials -> PlatformNotConfiguredError (501).
    with pytest.raises(PlatformNotConfiguredError) as exc_unconf:
        yt_client.fetch_daily_metrics(
            "yt_vid_01",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 2),
            credentials={},
        )
    assert exc_unconf.value.status_code == 501

    # 4. Untrusted host -> rejected BEFORE transport runs.
    yt_evil = YouTubePostMetricsClient(
        base_url="https://evil.example.com/v2/reports",
        transport=httpx.MockTransport(lambda _r: pytest.fail("transport must not be called")),
    )
    with pytest.raises(ExperimentSyncError) as exc_host:
        yt_evil.fetch_daily_metrics(
            "yt_vid_01",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 2),
            credentials={"access_token": secret_token},
        )
    assert secret_token not in str(exc_host.value)

    # 5. 302 redirect -> refused (follow_redirects=False) so Bearer token never leaks.
    yt_redir = YouTubePostMetricsClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        )
    )
    with pytest.raises(PlatformMetricsAuthError) as exc_redir:
        yt_redir.fetch_daily_metrics(
            "yt_vid_01",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 2),
            credentials={"access_token": secret_token},
        )
    assert exc_redir.value.status_code == 502
    assert secret_token not in str(exc_redir.value)

    # 6. 401 / 403 / 500 echoing Bearer & access_token in body -> PlatformMetricsAuthError with full scrubbing.
    for status in (401, 403, 500):
        yt_err = YouTubePostMetricsClient(
            transport=httpx.MockTransport(
                lambda _r, sc=status: httpx.Response(
                    sc,
                    text=f"Auth failed for Bearer {secret_token} and access_token={secret_token}",
                )
            )
        )
        with pytest.raises(PlatformMetricsAuthError) as exc_auth:
            yt_err.fetch_daily_metrics(
                "yt_vid_01",
                start_date=date(2026, 10, 1),
                end_date=date(2026, 10, 2),
                credentials={"access_token": secret_token},
            )
        assert exc_auth.value.status_code == 502
        assert secret_token not in str(exc_auth.value)

    # 7. SSRF private/link-local IP rejection via netguard.
    for private_ip in ("127.0.0.1", "169.254.169.254"):
        monkeypatch.setattr(
            netguard,
            "_resolve",
            lambda _h, p, proto=0, ip=private_ip: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, p))
            ],
        )
        yt_ssrf = YouTubePostMetricsClient(
            transport=httpx.MockTransport(lambda _r: pytest.fail("SSRF request must be blocked"))
        )
        with pytest.raises(ExperimentSyncError):
            yt_ssrf.fetch_daily_metrics(
                "yt_vid_01",
                start_date=date(2026, 10, 1),
                end_date=date(2026, 10, 2),
                credentials={"access_token": secret_token},
            )


def test_tiktok_and_instagram_adapters_and_security_guards(
    public_dns: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tt_secret = "tt_live_token_abc123456"
    ig_secret = "EAABsbCS1iHgBO_secret_meta_token"

    tt_client = TikTokPostMetricsClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "data": {
                        "daily_metrics": [
                            {
                                "date": "2026-10-05",
                                "view_count": 900,
                                "total_time_watched": 14500.0,
                                "like_count": 110,
                                "comment_count": 14,
                                "share_count": 19,
                            }
                        ]
                    }
                },
            )
        )
    )
    with pytest.raises(PlatformNotConfiguredError) as exc_tt_501:
        tt_client.fetch_daily_metrics(
            "tt_99",
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 5),
            credentials=None,
        )
    assert exc_tt_501.value.status_code == 501

    tt_rows = tt_client.fetch_daily_metrics(
        "tt_99",
        start_date=date(2026, 10, 5),
        end_date=date(2026, 10, 5),
        credentials={"access_token": tt_secret},
    )
    assert len(tt_rows) == 1
    assert tt_rows[0].views == 900
    assert tt_rows[0].watch_seconds == pytest.approx(14500.0)
    assert tt_rows[0].impressions is None
    assert tt_rows[0].ctr is None

    ig_client = InstagramPostMetricsClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "data": [
                        {"name": "views", "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 620}]},
                        {
                            "name": "ig_reels_video_view_total_time",
                            "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 9_300_000}],
                        },
                        {"name": "likes", "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 74}]},
                        {"name": "comments", "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 11}]},
                        {"name": "shares", "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 8}]},
                        {"name": "impressions", "values": [{"end_time": "2026-10-05T07:00:00+0000", "value": 2480}]},
                    ]
                },
            )
        )
    )
    with pytest.raises(PlatformNotConfiguredError) as exc_ig_501:
        ig_client.fetch_daily_metrics(
            "ig_media_7",
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 5),
            credentials={},
        )
    assert exc_ig_501.value.status_code == 501

    ig_rows = ig_client.fetch_daily_metrics(
        "ig_media_7",
        start_date=date(2026, 10, 5),
        end_date=date(2026, 10, 5),
        credentials={"access_token": ig_secret},
    )
    assert len(ig_rows) == 1
    assert ig_rows[0].views == 620
    assert ig_rows[0].watch_seconds == pytest.approx(9300.0)
    assert ig_rows[0].impressions == 2480
    assert ig_rows[0].ctr == pytest.approx(620 / 2480)

    # Host allowlist + redirect + token scrub checks on TikTok & Instagram.
    tt_bad_host = TikTokPostMetricsClient(
        endpoint_url="https://youtubeanalytics.googleapis.com/v2/video/query/",
        transport=httpx.MockTransport(lambda _r: pytest.fail("must block wrong host")),
    )
    with pytest.raises(ExperimentSyncError):
        tt_bad_host.fetch_daily_metrics(
            "tt_99",
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 5),
            credentials={"access_token": tt_secret},
        )

    ig_err = InstagramPostMetricsClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(403, text=f"OAuth token {ig_secret} expired"))
    )
    with pytest.raises(PlatformMetricsAuthError) as exc_ig_err:
        ig_err.fetch_daily_metrics(
            "ig_media_7",
            start_date=date(2026, 10, 5),
            end_date=date(2026, 10, 5),
            credentials={"access_token": ig_secret},
        )
    assert ig_secret not in str(exc_ig_err.value)


def test_store_idempotent_sync_manual_coexistence_winner_and_clamping(
    tmp_path: Path,
    public_dns: None,
) -> None:
    yt_batches: dict[str, list[list[Any]]] = {
        "yt_var_a": [
            ["2026-10-10", 1000, 120, 18.0, 15, 2, 1],
            ["2026-10-11", 1000, 130, 20.0, 18, 3, 2],
        ],
        "yt_var_b": [
            ["2026-10-10", 1000, 320, 55.0, 62, 11, 9],
            # Day 2 simulates platform eventual-consistency lag: views (340) > impressions (310)!
            ["2026-10-11", 310, 340, 58.0, 70, 12, 10],
        ],
    }

    def yt_handler(req: httpx.Request) -> httpx.Response:
        vid = req.url.params["filters"].split("==", 1)[1]
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "day"},
                    {"name": "impressions"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "shares"},
                ],
                "rows": yt_batches[vid],
            },
        )

    tt_handler = httpx.MockTransport(
        lambda _r: httpx.Response(
            200,
            json={
                "data": {
                    "daily_metrics": [
                        {
                            "date": "2026-10-10",
                            "view_count": 500,
                            "total_time_watched": 4200.0,
                            "like_count": 55,
                            "comment_count": 6,
                            "share_count": 8,
                        }
                    ]
                }
            },
        )
    )

    store = ExperimentAnalyticsSyncStore(
        tmp_path / "sync.sqlite3",
        providers={
            "youtube": YouTubePostMetricsClient(transport=httpx.MockTransport(yt_handler)),
            "tiktok": TikTokPostMetricsClient(transport=tt_handler),
            "instagram": InstagramPostMetricsClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="Bearer secret_ig_tok_99"))
            ),
        },
    )

    tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
    exp = store.create_experiment(
        tenant_a,
        name="Hook Pacing Experiment",
        templates=["bold", "karaoke"],
    )
    assert [v.key for v in exp.variants] == ["A", "B"]

    store.bind_variant_publication(
        tenant_a,
        exp.experiment_id,
        variant_key="A",
        publication_id="pub-yt-a",
        platform="youtube",
        external_post_id="yt_var_a",
        job_id="job-a1",
        title="Bold Hook Variant A",
    )
    store.bind_variant_publication(
        tenant_a,
        exp.experiment_id,
        variant_key="B",
        publication_id="pub-yt-b",
        platform="youtube",
        external_post_id="yt_var_b",
        job_id="job-b1",
        title="Karaoke Hook Variant B",
    )
    # TikTok variant B post without thumbnail impressions: still tracked in synced_post_totals!
    store.bind_variant_publication(
        tenant_a,
        exp.experiment_id,
        variant_key="B",
        publication_id="pub-tt-b",
        platform="tiktok",
        external_post_id="tt_var_b",
        job_id="job-b2",
        title="Karaoke Hook TikTok B",
    )

    # Manual observation recorded BEFORE auto-sync must never be deleted or overwritten.
    store.record_manual_observation(
        tenant_a,
        exp.experiment_id,
        Observation(variant="A", impressions=500, views=60, watch_seconds=450.0, likes=8),
        note="Initial newsletter seed traffic",
    )

    creds = {
        "youtube": {"access_token": "yt_tok_123"},
        "tiktok": {"access_token": "tt_tok_456"},
    }
    outcomes_1 = store.sync_experiment_metrics(
        tenant_a,
        exp.experiment_id,
        start_date=date(2026, 10, 10),
        end_date=date(2026, 10, 11),
        credentials_by_platform=creds,
    )
    assert all(isinstance(o, SyncPostOutcome) and o.ok for o in outcomes_1)

    # Mutate Day 1 views in upstream YouTube response and re-sync overlapping dates -> zero double-counting!
    yt_batches["yt_var_a"][0] = ["2026-10-10", 1000, 125, 19.0, 16, 2, 1]
    outcomes_2 = store.sync_experiment_metrics(
        tenant_a,
        exp.experiment_id,
        start_date=date(2026, 10, 10),
        end_date=date(2026, 10, 11),
        credentials_by_platform=creds,
    )
    assert all(o.ok for o in outcomes_2)

    summary = store.summarize_experiment(tenant_a, exp.experiment_id)
    assert summary["winner"] == "B"
    assert summary["p"] < 0.05
    assert summary["z"] > 1.96
    assert summary["manual_observation_count"] == 1
    assert summary["auto_sync_observation_count"] == 4
    assert summary["clamped_anomalies_count"] == 1

    # Variant A combines manual (500/60) + updated Day 1 (1000/125) + Day 2 (1000/130) = 2500 imp / 315 views.
    assert summary["variants"]["A"]["impressions"] == 2500
    assert summary["variants"]["A"]["views"] == 315

    # Raw synced_post_totals keeps un-clamped raw YouTube impressions (1000+1000+1000+310 = 3310)
    # AND includes TikTok's 500 views (125+130+320+340+500 = 1415)!
    assert summary["synced_post_totals"]["views"] == 1415
    assert summary["synced_post_totals"]["impressions"] == 3310

    # Partial failure isolation: bind an Instagram post whose provider returns 500 with a secret token.
    store.register_published_post(
        tenant_a,
        publication_id="pub-ig-standalone",
        platform="instagram",
        external_post_id="ig_broken",
        title="Standalone IG Reel",
    )
    creds_with_ig = {**creds, "instagram": {"access_token": "secret_ig_tok_99"}}
    partial_outcomes = store.sync_tenant_posts(
        tenant_a,
        start_date=date(2026, 10, 10),
        end_date=date(2026, 10, 11),
        credentials_by_platform=creds_with_ig,
        partial_ok=True,
    )
    by_pub = {o.publication_id: o for o in partial_outcomes}
    assert by_pub["pub-yt-a"].ok is True
    assert by_pub["pub-ig-standalone"].ok is False
    assert "secret_ig_tok_99" not in (by_pub["pub-ig-standalone"].error or "")

    with pytest.raises(PlatformMetricsAuthError) as exc_strict:
        store.sync_tenant_posts(
            tenant_a,
            start_date=date(2026, 10, 10),
            end_date=date(2026, 10, 11),
            credentials_by_platform=creds_with_ig,
            partial_ok=False,
        )
    assert "secret_ig_tok_99" not in str(exc_strict.value)


def test_unified_post_stats_rollup_and_404_tenant_isolation(
    tmp_path: Path,
    public_dns: None,
) -> None:
    store = ExperimentAnalyticsSyncStore(
        tmp_path / "stats.sqlite3",
        providers={
            "youtube": YouTubePostMetricsClient(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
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
                            "rows": [["2026-10-28", 400, 30.0, 50, 10, 20, 2000]],
                        },
                    )
                )
            ),
            "tiktok": TikTokPostMetricsClient(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        200,
                        json={
                            "data": {
                                "daily_metrics": [
                                    {
                                        "date": "2026-10-29",
                                        "view_count": 600,
                                        "total_time_watched": 7200.0,
                                        "like_count": 90,
                                        "comment_count": 15,
                                        "share_count": 15,
                                    }
                                ]
                            }
                        },
                    )
                )
            ),
        },
    )

    tenant_a = "tenant-alpha"
    tenant_b = "tenant-bravo"

    exp_a = store.create_experiment(tenant_a, name="Alpha Exp", templates=["bold", "minimal"])
    store.bind_variant_publication(
        tenant_a,
        exp_a.experiment_id,
        variant_key="A",
        publication_id="pub-alpha-yt",
        platform="youtube",
        external_post_id="yt_alpha_1",
        job_id="job-101",
        title="Alpha YouTube Short",
    )
    store.register_published_post(
        tenant_a,
        publication_id="pub-alpha-tt",
        platform="tiktok",
        external_post_id="tt_alpha_1",
        job_id="job-102",
        title="Alpha TikTok Clip",
    )

    store.sync_tenant_posts(
        tenant_a,
        start_date=date(2026, 10, 25),
        end_date=date(2026, 10, 30),
        credentials_by_platform={
            "youtube": {"access_token": "yt_a"},
            "tiktok": {"access_token": "tt_a"},
        },
    )

    now = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    job_rows = [
        JobRow(
            status="succeeded",
            template="bold",
            created_at=now - timedelta(days=2),
            started_at=now - timedelta(days=2) + timedelta(seconds=2),
            finished_at=now - timedelta(days=2) + timedelta(seconds=18),
            duration_ms=15000,
            attempts=1,
            batch_id=None,
            source_job_id=None,
        )
    ]

    stats = store.summarize_post_stats(tenant_a, now=now, days=7, job_rows=job_rows)
    assert stats["jobs"] is not None and stats["jobs"]["jobs_total"] == 1
    assert len(stats["daily"]) == 7
    posts_by_id = {p["publication_id"]: p for p in stats["posts"]}

    yt_post = posts_by_id["pub-alpha-yt"]
    assert yt_post["views"] == 400
    assert yt_post["watch_seconds"] == pytest.approx(1800.0)
    assert yt_post["avg_watch_s"] == pytest.approx(4.5)
    assert yt_post["impressions"] == 2000
    assert yt_post["ctr"] == pytest.approx(0.20)
    assert yt_post["engagement_rate"] == pytest.approx((50 + 10 + 20) / 400)

    tt_post = posts_by_id["pub-alpha-tt"]
    assert tt_post["views"] == 600
    assert tt_post["impressions"] is None
    assert tt_post["ctr"] is None
    assert tt_post["engagement_rate"] == pytest.approx((90 + 15 + 15) / 600)

    assert stats["totals"]["views"] == 1000
    assert stats["totals"]["watch_seconds"] == pytest.approx(9000.0)
    assert stats["totals"]["ctr"] == pytest.approx(0.20)
    assert stats["by_platform"]["tiktok"]["ctr"] is None
    assert stats["by_platform"]["youtube"]["ctr"] == pytest.approx(0.20)

    # Naive datetime rejected with 422.
    with pytest.raises(ExperimentSyncError) as exc_naive:
        store.summarize_post_stats(tenant_a, now=datetime(2026, 10, 30, 12, 0), days=7)
    assert exc_naive.value.status_code == 422

    # Invalid tenant_id rejected with 422.
    for bad_tenant in ("", "  ", "../escape", "bad/tenant", "bad\x00tenant"):
        with pytest.raises(ExperimentSyncError) as exc_bt:
            store.create_experiment(bad_tenant, name="Bad", templates=["bold", "minimal"])
        assert exc_bt.value.status_code == 422

    # Cross-tenant & missing resource calls MUST raise ExperimentSyncNotFoundError (404, NEVER 403).
    for call in (
        lambda: store.get_experiment(tenant_b, exp_a.experiment_id),
        lambda: store.get_experiment(tenant_a, "missing-exp-id"),
        lambda: store.get_publication(tenant_b, "pub-alpha-yt"),
        lambda: store.get_publication(tenant_a, "missing-pub-id"),
        lambda: store.bind_variant_publication(
            tenant_b,
            exp_a.experiment_id,
            variant_key="B",
            publication_id="pub-hijack",
            platform="youtube",
            external_post_id="vid_x",
        ),
        lambda: store.register_published_post(
            tenant_b,
            publication_id="pub-alpha-yt",
            platform="youtube",
            external_post_id="vid_x",
        ),
        lambda: store.record_manual_observation(
            tenant_b,
            exp_a.experiment_id,
            Observation(variant="A", impressions=100, views=10, watch_seconds=30.0, likes=1),
        ),
        lambda: store.sync_experiment_metrics(
            tenant_b,
            exp_a.experiment_id,
            start_date=date(2026, 10, 25),
            end_date=date(2026, 10, 30),
            credentials_by_platform={},
        ),
        lambda: store.summarize_experiment(tenant_b, exp_a.experiment_id),
    ):
        with pytest.raises(ExperimentSyncNotFoundError) as exc_404:
            call()
        assert exc_404.value.status_code == 404


def test_variant_binding_validation_negative_metrics_and_redirects(
    tmp_path: Path,
    public_dns: None,
) -> None:
    # Negative DailyPostMetrics rejected with 422.
    with pytest.raises(ExperimentSyncError) as exc_neg:
        DailyPostMetrics(metric_date=date(2026, 10, 1), views=-5, watch_seconds=10.0, likes=0)
    assert exc_neg.value.status_code == 422

    # 302 redirects refused on TikTok & Instagram with 502.
    tt_redir = TikTokPostMetricsClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(302, headers={"Location": "https://evil.example.com"}))
    )
    with pytest.raises(PlatformMetricsAuthError) as exc_tt_r:
        tt_redir.fetch_daily_metrics(
            "tt_1",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 1),
            credentials={"access_token": "tt_secret_val"},
        )
    assert exc_tt_r.value.status_code == 502

    ig_redir = InstagramPostMetricsClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(301, headers={"Location": "https://evil.example.com"}))
    )
    with pytest.raises(PlatformMetricsAuthError) as exc_ig_r:
        ig_redir.fetch_daily_metrics(
            "ig_1",
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 1),
            credentials={"access_token": "ig_secret_val"},
        )
    assert exc_ig_r.value.status_code == 502

    # Unknown variant key & duplicate cross-variant binding rejected with 422.
    store = ExperimentAnalyticsSyncStore(tmp_path / "bind.sqlite3")
    tenant_id = "tenant-bind-check"
    exp = store.create_experiment(tenant_id, name="Bind Check", templates=["bold", "karaoke"])

    with pytest.raises(ExperimentSyncError) as exc_uk:
        store.bind_variant_publication(
            tenant_id,
            exp.experiment_id,
            variant_key="C",
            publication_id="pub-1",
            platform="youtube",
            external_post_id="yt_1",
        )
    assert exc_uk.value.status_code == 422

    store.bind_variant_publication(
        tenant_id,
        exp.experiment_id,
        variant_key="A",
        publication_id="pub-1",
        platform="youtube",
        external_post_id="yt_1",
    )
    with pytest.raises(ExperimentSyncError) as exc_dup:
        store.bind_variant_publication(
            tenant_id,
            exp.experiment_id,
            variant_key="B",
            publication_id="pub-1",
            platform="youtube",
            external_post_id="yt_2",
        )
    assert exc_dup.value.status_code == 422
