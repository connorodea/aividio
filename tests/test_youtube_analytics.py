"""Hermetic TDD suite for job-linked YouTube Analytics v2 ingestion, store, and summaries (VS-12-007).

Zero live network calls and zero Postgres load:
- YouTube Analytics v2 HTTP calls use `httpx.MockTransport`.
- Production `Tenant` / `ChannelProfile` / `Job` / `Publication` ORM resolution uses SQLite `:memory:`.
- Durable analytics persistence uses `YouTubeAnalyticsStore` over `tmp_path / "yt_analytics.sqlite3"`.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio.db import (
    Base,
    Batch,
    ChannelProfile,
    Job,
    JobStatus,
    Publication,
    PublicationState,
    Tenant,
    Upload,
)


def _yta() -> Any:
    return importlib.import_module("video_studio.youtube_analytics")


def _make_orm_session() -> Session:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            Tenant.__table__,
            Batch.__table__,
            Upload.__table__,
            ChannelProfile.__table__,
            Job.__table__,
            Publication.__table__,
        ],
    )
    return Session(engine)


def _seed_publications(session: Session) -> dict[str, Any]:
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    t1 = Tenant(name="Alpha Media", plan="pro", created_at=now)
    t2 = Tenant(name="Beta Rival", plan="pro", created_at=now)
    session.add_all([t1, t2])
    session.flush()

    ch1 = ChannelProfile(
        tenant_id=t1.id,
        slug="alpha-main",
        name="Alpha Main",
        youtube_channel_id="UC_ALPHA_123",
        created_at=now,
        updated_at=now,
    )
    ch2 = ChannelProfile(
        tenant_id=t2.id,
        slug="beta-main",
        name="Beta Main",
        youtube_channel_id="UC_BETA_999",
        created_at=now,
        updated_at=now,
    )
    session.add_all([ch1, ch2])
    session.flush()

    short_job = Job(
        tenant_id=t1.id,
        topic="60s vertical short",
        status=JobStatus.SUCCEEDED,
        result={"width": 1080, "height": 1920, "duration_ms": 58_000},
        created_at=now,
        finished_at=now,
    )
    long_job = Job(
        tenant_id=t1.id,
        topic="10m deep dive",
        status=JobStatus.SUCCEEDED,
        result={"width": 1920, "height": 1080, "duration_ms": 600_000},
        created_at=now,
        finished_at=now,
    )
    rival_job = Job(
        tenant_id=t2.id,
        topic="Rival video",
        status=JobStatus.SUCCEEDED,
        result={"width": 1920, "height": 1080, "duration_ms": 300_000},
        created_at=now,
        finished_at=now,
    )
    session.add_all([short_job, long_job, rival_job])
    session.flush()

    pub_short = Publication(
        tenant_id=t1.id,
        channel_profile_id=ch1.id,
        job_id=short_job.id,
        state=PublicationState.PUBLISHED,
        artifact_path="/data/short.mp4",
        artifact_sha256="1" * 64,
        meta={"title": "Short #Shorts", "kind": "short"},
        external_video_id="yt_short_01",
        created_at=now,
        updated_at=now,
    )
    pub_long = Publication(
        tenant_id=t1.id,
        channel_profile_id=ch1.id,
        job_id=long_job.id,
        state=PublicationState.SCHEDULED,
        artifact_path="/data/long.mp4",
        artifact_sha256="2" * 64,
        meta={"title": "Long Deep Dive", "kind": "video"},
        external_video_id="yt_long_01",
        created_at=now,
        updated_at=now,
    )
    # Unpublished draft and failed rows must be skipped automatically.
    pub_draft = Publication(
        tenant_id=t1.id,
        channel_profile_id=ch1.id,
        job_id=None,
        state=PublicationState.DRAFT,
        artifact_path="/data/draft.mp4",
        artifact_sha256="3" * 64,
        meta={"title": "Draft", "kind": "short"},
        external_video_id=None,
        created_at=now,
        updated_at=now,
    )
    pub_failed = Publication(
        tenant_id=t1.id,
        channel_profile_id=ch1.id,
        job_id=None,
        state=PublicationState.FAILED,
        artifact_path="/data/failed.mp4",
        artifact_sha256="4" * 64,
        meta={"title": "Failed", "kind": "video"},
        external_video_id="yt_failed_skip",
        created_at=now,
        updated_at=now,
    )
    pub_rival = Publication(
        tenant_id=t2.id,
        channel_profile_id=ch2.id,
        job_id=rival_job.id,
        state=PublicationState.PUBLISHED,
        artifact_path="/data/rival.mp4",
        artifact_sha256="5" * 64,
        meta={"title": "Rival", "kind": "video"},
        external_video_id="yt_rival_01",
        created_at=now,
        updated_at=now,
    )
    session.add_all([pub_short, pub_long, pub_draft, pub_failed, pub_rival])
    session.commit()
    return {
        "t1": t1,
        "t2": t2,
        "ch1": ch1,
        "short_job": short_job,
        "long_job": long_job,
        "rival_job": rival_job,
        "pub_short": pub_short,
        "pub_long": pub_long,
        "pub_rival": pub_rival,
    }


# ---------------------------------------------------------------------------
# 1. Target Resolution, Format Classification & Strict Tenant Isolation
# ---------------------------------------------------------------------------


def test_resolve_publication_targets_links_jobs_classifies_formats_and_skips_drafts() -> None:
    yta = _yta()
    with _make_orm_session() as session:
        seeded = _seed_publications(session)
        targets = yta.resolve_publication_targets(session, tenant_id=seeded["t1"].id)

        assert len(targets) == 2
        by_vid = {t.external_video_id: t for t in targets}
        assert set(by_vid) == {"yt_short_01", "yt_long_01"}

        short_target = by_vid["yt_short_01"]
        assert short_target.video_format == "short"
        assert short_target.job_id == seeded["short_job"].id
        assert short_target.publication_id == seeded["pub_short"].id
        assert short_target.youtube_channel_id == "UC_ALPHA_123"

        long_target = by_vid["yt_long_01"]
        assert long_target.video_format == "long_form"
        assert long_target.job_id == seeded["long_job"].id
        assert long_target.publication_id == seeded["pub_long"].id


def test_resolve_publication_targets_enforces_cross_tenant_404_isolation() -> None:
    yta = _yta()
    with _make_orm_session() as session:
        seeded = _seed_publications(session)

        with pytest.raises(yta.PublicationTargetNotFoundError):
            yta.resolve_publication_targets(
                session,
                tenant_id=seeded["t1"].id,
                publication_id=seeded["pub_rival"].id,
            )

        with pytest.raises(yta.PublicationTargetNotFoundError):
            yta.resolve_publication_targets(
                session,
                tenant_id=seeded["t1"].id,
                job_id=seeded["rival_job"].id,
            )

        with pytest.raises(yta.PublicationTargetNotFoundError):
            yta.resolve_publication_targets(
                session,
                tenant_id=seeded["t1"].id,
                publication_id=uuid.uuid4(),
            )


def test_classify_publication_format_cross_checks_dimensions_and_metadata() -> None:
    yta = _yta()
    assert (
        yta.classify_publication_format({"kind": "short"}, {"width": 1080, "height": 1920, "duration_ms": 45_000})
        == "short"
    )
    # Landscape video > 180s is always long_form even if metadata was mislabeled.
    assert (
        yta.classify_publication_format({"kind": "short"}, {"width": 1920, "height": 1080, "duration_ms": 240_000})
        == "long_form"
    )
    # Metadata fallback when job_result is absent.
    assert yta.classify_publication_format({"kind": "short"}, None) == "short"
    assert yta.classify_publication_format({"kind": "video"}, None) == "long_form"


# ---------------------------------------------------------------------------
# 2. YouTube Analytics v2 Client: Dynamic Headers, Retention & Token Scrubbing
# ---------------------------------------------------------------------------


def test_client_parses_scrambled_column_headers_and_retention_curve() -> None:
    yta = _yta()

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ya29.super-secret-token"
        assert request.url.params["ids"] == "channel==UC_ALPHA_123"
        dims = request.url.params["dimensions"]
        if dims == "video":
            # Deliberately scrambled header order to prove dynamic name-based parsing.
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "subscribersLost"},
                        {"name": "video"},
                        {"name": "videoThumbnailImpressionsClickRate"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "views"},
                        {"name": "averageViewDuration"},
                        {"name": "videoThumbnailImpressions"},
                        {"name": "subscribersGained"},
                        {"name": "likes"},
                    ],
                    "rows": [[3, "yt_long_01", 6.25, 1420.5, 500, 170.4, 8000, 25, 42]],
                },
            )
        assert dims == "elapsedVideoTimeRatio"
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "relativeRetentionPerformance"},
                    {"name": "audienceWatchRatio"},
                    {"name": "elapsedVideoTimeRatio"},
                ],
                "rows": [
                    [0.61, 0.48, 0.50],
                    [0.92, 0.98, 0.01],
                    [None, 0.31, 1.00],
                ],
            },
        )

    client = yta.YouTubeAnalyticsClient(
        lambda: "ya29.super-secret-token",
        transport=httpx.MockTransport(_handler),
    )
    raw = client.fetch_video_metrics(
        "yt_long_01",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        channel_id="UC_ALPHA_123",
    )
    assert raw.views == 500
    assert raw.watch_time_minutes == 1420.5
    assert raw.avg_view_duration_seconds == 170.4
    assert raw.subscribers_gained == 25
    assert raw.subscribers_lost == 3
    assert raw.likes == 42
    assert raw.comments is None
    assert raw.impressions == 8000
    assert raw.impressions_ctr == 6.25

    curve = client.fetch_retention_curve(
        "yt_long_01",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
        channel_id="UC_ALPHA_123",
    )
    assert curve is not None
    # Sorted ascending by elapsed_ratio!
    assert [pt.elapsed_ratio for pt in curve] == [0.01, 0.50, 1.00]
    assert curve[0].audience_watch_ratio == 0.98
    assert curve[0].relative_retention_performance == 0.92
    assert curve[2].relative_retention_performance is None

    # Credentials-like `.token` object + HTTP 400 fallback to core metrics + empty `rows` handling.
    class _FakeCreds:
        token = "ya29.creds-obj-token"  # noqa: S105

    calls: list[str] = []

    def _fallback_handler(request: httpx.Request) -> httpx.Response:
        metrics_param = request.url.params["metrics"]
        calls.append(metrics_param)
        if "videoThumbnailImpressions" in metrics_param:
            return httpx.Response(400, json={"error": {"message": "Unknown metric videoThumbnailImpressions"}})
        return httpx.Response(200, json={"columnHeaders": [{"name": "video"}, {"name": "views"}], "rows": []})

    creds_client = yta.YouTubeAnalyticsClient(_FakeCreds(), transport=httpx.MockTransport(_fallback_handler))
    zero_raw = creds_client.fetch_video_metrics(
        "yt_brand_new",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
    )
    assert len(calls) == 2
    assert zero_raw.views == 0
    assert zero_raw.impressions is None
    assert zero_raw.impressions_ctr is None


@pytest.mark.parametrize("retention_mode", ["empty_rows", "http_403", "http_400"])
def test_client_retention_gracefully_returns_none_when_unavailable(retention_mode: str) -> None:
    yta = _yta()

    def _handler(request: httpx.Request) -> httpx.Response:
        if retention_mode == "empty_rows":
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "elapsedVideoTimeRatio"},
                        {"name": "audienceWatchRatio"},
                    ],
                    "rows": [],
                },
            )
        code = 403 if retention_mode == "http_403" else 400
        return httpx.Response(code, json={"error": {"message": "Retention dimension unavailable"}})

    client = yta.YouTubeAnalyticsClient("ya29.tok", transport=httpx.MockTransport(_handler))
    curve = client.fetch_retention_curve(
        "yt_short_01",
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
    )
    assert curve is None


@pytest.mark.parametrize(
    ("status_code", "reason", "expected_retryable"),
    [
        (401, "authError", False),
        (403, "forbidden", False),
        (429, "rateLimitExceeded", True),
        (503, "backendError", True),
    ],
)
def test_client_errors_set_retryable_and_scrub_bearer_tokens(
    status_code: int,
    reason: str,
    expected_retryable: bool,
) -> None:
    yta = _yta()
    secret_token = "ya29.TOP_SECRET_OAUTH_TOKEN_999"

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={
                "error": {
                    "code": status_code,
                    "message": f"Rejected Bearer {secret_token} for {reason}",
                    "errors": [{"reason": reason}],
                }
            },
        )

    client = yta.YouTubeAnalyticsClient(secret_token, transport=httpx.MockTransport(_handler))
    with pytest.raises(yta.YouTubeAnalyticsError) as exc_info:
        client.fetch_video_metrics(
            "yt_long_01",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
        )
    err = exc_info.value
    assert err.status_code == status_code
    assert err.reason == reason
    assert err.retryable is expected_retryable
    assert secret_token not in str(err)


# ---------------------------------------------------------------------------
# 3. Idempotent Re-Ingestion & Metric Definitions Persistence
# ---------------------------------------------------------------------------


def test_idempotent_reingestion_updates_in_place_and_coexists_with_other_windows(tmp_path: Path) -> None:
    yta = _yta()
    store = yta.YouTubeAnalyticsStore(tmp_path / "yt_analytics.sqlite3")
    call_round = 1

    def _handler(request: httpx.Request) -> httpx.Response:
        dims = request.url.params["dimensions"]
        vid = request.url.params["filters"].split("==")[1]
        if dims == "elapsedVideoTimeRatio":
            return httpx.Response(200, json={"columnHeaders": [], "rows": []})
        views = 100 * call_round if vid == "yt_short_01" else 250 * call_round
        mins = 45.0 * call_round if vid == "yt_short_01" else 900.0 * call_round
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "video"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "subscribersGained"},
                    {"name": "subscribersLost"},
                ],
                "rows": [[vid, views, mins, 32.5, 4 * call_round, 1]],
            },
        )

    client = yta.YouTubeAnalyticsClient("ya29.test", transport=httpx.MockTransport(_handler))

    with _make_orm_session() as session:
        seeded = _seed_publications(session)
        tenant_id = seeded["t1"].id

        t_oct_1 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
        first_run = yta.ingest_for_tenant(
            session,
            store=store,
            client=client,
            tenant_id=tenant_id,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            publication_id=seeded["pub_long"].id,
            retrieved_at=t_oct_1,
        )
        assert len(first_run) == 1
        orig = first_run[0]
        assert orig.views == 250
        assert orig.watch_time_minutes == 900.0
        assert orig.period_start == date(2026, 10, 1)
        assert orig.period_end == date(2026, 10, 31)
        assert orig.retrieved_at == t_oct_1
        assert "views" in orig.metric_definitions
        assert orig.metric_definitions["watch_time_minutes"]["youtube_metric"] == "estimatedMinutesWatched"

        # Re-ingest exact same (tenant, video, period_start, period_end) with updated metrics.
        call_round = 2
        t_oct_2 = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
        second_run = yta.ingest_for_tenant(
            session,
            store=store,
            client=client,
            tenant_id=tenant_id,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            publication_id=seeded["pub_long"].id,
            retrieved_at=t_oct_2,
        )
        assert len(second_run) == 1
        updated = second_run[0]
        assert updated.record_id == orig.record_id  # preserved in-place!
        assert updated.views == 500
        assert updated.watch_time_minutes == 1800.0
        assert updated.retrieved_at == t_oct_2
        assert len(store.list_for_tenant(tenant_id)) == 1

        # Ingesting a second date window (Nov) coexists cleanly as a second row.
        nov_run = yta.ingest_for_tenant(
            session,
            store=store,
            client=client,
            tenant_id=tenant_id,
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            publication_id=seeded["pub_long"].id,
            retrieved_at=t_oct_2,
        )
        assert nov_run[0].record_id != orig.record_id
        assert len(store.list_for_job(tenant_id, seeded["long_job"].id)) == 2
        # Cross-tenant reader isolation: rival tenant sees 0 rows.
        assert store.list_for_tenant(seeded["t2"].id) == []


# ---------------------------------------------------------------------------
# 4. Strict "No Fake CTR" & Shorts vs Long-Form Separation
# ---------------------------------------------------------------------------


def test_video_analytics_record_rejects_fake_ctr_short_ctr_and_naive_timestamps() -> None:
    yta = _yta()
    base_kwargs: dict[str, Any] = {
        "record_id": str(uuid.uuid4()),
        "tenant_id": uuid.uuid4(),
        "external_video_id": "vid_1",
        "publication_id": uuid.uuid4(),
        "job_id": uuid.uuid4(),
        "channel_profile_id": uuid.uuid4(),
        "period_start": date(2026, 10, 1),
        "period_end": date(2026, 10, 31),
        "retrieved_at": datetime(2026, 11, 1, 0, 0, tzinfo=UTC),
        "views": 1000,
        "watch_time_minutes": 500.0,
        "avg_view_duration_seconds": 30.0,
    }

    # Short with CTR -> rejected.
    with pytest.raises(ValueError, match="short|CTR|impressions_ctr"):
        yta.VideoAnalyticsRecord(**base_kwargs, video_format="short", impressions=5000, impressions_ctr=4.2)

    # Long-form CTR with None or 0 impressions -> rejected.
    with pytest.raises(ValueError, match="impressions"):
        yta.VideoAnalyticsRecord(**base_kwargs, video_format="long_form", impressions=None, impressions_ctr=4.2)
    with pytest.raises(ValueError, match="impressions"):
        yta.VideoAnalyticsRecord(**base_kwargs, video_format="long_form", impressions=0, impressions_ctr=0.0)

    # Out-of-range CTR -> rejected.
    with pytest.raises(ValueError, match="impressions_ctr"):
        yta.VideoAnalyticsRecord(**base_kwargs, video_format="long_form", impressions=100, impressions_ctr=105.0)

    # Naive retrieved_at -> rejected.
    naive_kwargs = {**base_kwargs, "retrieved_at": datetime(2026, 11, 1, 0, 0)}
    with pytest.raises(ValueError, match="timezone|aware"):
        yta.VideoAnalyticsRecord(**naive_kwargs, video_format="long_form")

    # Inverted period -> rejected.
    bad_period = {**base_kwargs, "period_start": date(2026, 11, 5), "period_end": date(2026, 11, 1)}
    with pytest.raises(ValueError, match="period"):
        yta.VideoAnalyticsRecord(**bad_period, video_format="long_form")


def test_shorts_drop_ctr_long_form_never_synthesizes_ctr_and_summaries_stay_separate(tmp_path: Path) -> None:
    yta = _yta()
    store = yta.YouTubeAnalyticsStore(tmp_path / "sep.sqlite3")

    def _handler(request: httpx.Request) -> httpx.Response:
        dims = request.url.params["dimensions"]
        vid = request.url.params["filters"].split("==")[1]
        if dims == "elapsedVideoTimeRatio":
            if vid == "yt_short_01":
                return httpx.Response(
                    200,
                    json={
                        "columnHeaders": [{"name": "elapsedVideoTimeRatio"}, {"name": "audienceWatchRatio"}],
                        "rows": [[0.0, 1.0], [0.5, 0.82]],
                    },
                )
            return httpx.Response(200, json={"columnHeaders": [], "rows": []})

        if vid == "yt_short_01":
            # Even if upstream payload contained impression columns for a Short, ingestion MUST null them out.
            return httpx.Response(
                200,
                json={
                    "columnHeaders": [
                        {"name": "video"},
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "averageViewDuration"},
                        {"name": "subscribersGained"},
                        {"name": "subscribersLost"},
                        {"name": "videoThumbnailImpressions"},
                        {"name": "videoThumbnailImpressionsClickRate"},
                    ],
                    "rows": [["yt_short_01", 10_000, 7_500.0, 45.0, 80, 5, 50_000, 9.5]],
                },
            )
        # Long-form WITHOUT videoThumbnailImpressionsClickRate: CTR must remain None (never 0.0 or views/impressions!).
        return httpx.Response(
            200,
            json={
                "columnHeaders": [
                    {"name": "video"},
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "subscribersGained"},
                    {"name": "subscribersLost"},
                    {"name": "videoThumbnailImpressions"},
                ],
                "rows": [["yt_long_01", 1_000, 4_000.0, 240.0, 30, 2, 20_000]],
            },
        )

    client = yta.YouTubeAnalyticsClient("ya29.tok", transport=httpx.MockTransport(_handler))
    with _make_orm_session() as session:
        seeded = _seed_publications(session)
        tenant_id = seeded["t1"].id
        records = yta.ingest_for_tenant(
            session,
            store=store,
            client=client,
            tenant_id=tenant_id,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            retrieved_at=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
        )
        by_fmt = {r.video_format: r for r in records}
        assert by_fmt["short"].impressions is None
        assert by_fmt["short"].impressions_ctr is None
        assert by_fmt["long_form"].impressions == 20_000
        assert by_fmt["long_form"].impressions_ctr is None  # NEVER fabricated as 1000/20000 = 5.0 or 0.0!

        report_no_ctr = yta.summarize_analytics(records, tenant_id=tenant_id)
        assert report_no_ctr.shorts.video_count == 1
        assert report_no_ctr.shorts.total_views == 10_000
        assert report_no_ctr.shorts.weighted_avg_view_duration_seconds == 45.0
        assert report_no_ctr.shorts.videos_with_retention == 1
        assert report_no_ctr.shorts.total_impressions is None
        assert report_no_ctr.shorts.weighted_impressions_ctr is None

        assert report_no_ctr.long_form.video_count == 1
        assert report_no_ctr.long_form.total_views == 1_000
        assert report_no_ctr.long_form.weighted_avg_view_duration_seconds == 240.0
        assert report_no_ctr.long_form.total_impressions == 20_000
        assert report_no_ctr.long_form.weighted_impressions_ctr is None

        # Add a second long-form record WITH genuine YouTube impressions + CTR and verify impression-weighted CTR.
        long_with_ctr = yta.VideoAnalyticsRecord(
            record_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            external_video_id="yt_long_02",
            publication_id=None,
            job_id=None,
            channel_profile_id=seeded["ch1"].id,
            video_format="long_form",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            retrieved_at=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
            views=2_000,
            watch_time_minutes=6_000.0,
            avg_view_duration_seconds=180.0,
            subscribers_gained=50,
            subscribers_lost=10,
            impressions=10_000,
            impressions_ctr=8.0,
        )
        long_with_ctr_2 = yta.VideoAnalyticsRecord(
            record_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            external_video_id="yt_long_03",
            publication_id=None,
            job_id=None,
            channel_profile_id=seeded["ch1"].id,
            video_format="long_form",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            retrieved_at=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
            views=1_000,
            watch_time_minutes=3_000.0,
            avg_view_duration_seconds=180.0,
            subscribers_gained=20,
            subscribers_lost=2,
            impressions=30_000,
            impressions_ctr=4.0,
        )
        combined = yta.summarize_analytics([*records, long_with_ctr, long_with_ctr_2], tenant_id=tenant_id)
        # Impression-weighted CTR across records with real CTR: (10000*8.0 + 30000*4.0) / 40000 = 5.0
        assert combined.long_form.video_count == 3
        assert combined.long_form.total_views == 4_000
        assert combined.long_form.weighted_avg_view_duration_seconds == 195.0  # (1000*240 + 3000*180) / 4000
        assert combined.long_form.net_subscribers_gained == (30 - 2) + (50 - 10) + (20 - 2)
        assert combined.long_form.weighted_impressions_ctr == 5.0
        # Shorts bucket remains 100% isolated from long-form!
        assert combined.shorts.total_views == 10_000
        assert combined.shorts.weighted_avg_view_duration_seconds == 45.0

        # Mixing a foreign tenant record into summarize_analytics raises ValueError.
        foreign = yta.VideoAnalyticsRecord(
            record_id=str(uuid.uuid4()),
            tenant_id=seeded["t2"].id,
            external_video_id="yt_rival_01",
            publication_id=seeded["pub_rival"].id,
            job_id=seeded["rival_job"].id,
            channel_profile_id=None,
            video_format="long_form",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            retrieved_at=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
            views=50,
            watch_time_minutes=10.0,
            avg_view_duration_seconds=12.0,
        )
        with pytest.raises(ValueError, match="tenant"):
            yta.summarize_analytics([*records, foreign], tenant_id=tenant_id)
