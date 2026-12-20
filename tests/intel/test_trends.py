"""Unit tests for source-attributed trend and topic research (VS-09-008)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from video_studio.intel import (
    OfflineOutlierProvider,
    OutlierCandidate,
    OutlierReport,
    TopicSource,
    TopicSuggestion,
    TrendReport,
    delete_trend_report,
    derive_topic_title,
    discover_outliers,
    load_trend_report,
    save_trend_report,
    suggest_topics_from_outliers,
)


def _candidate(
    video_id: str,
    title: str,
    *,
    views: int = 200_000,
    duration_s: float = 90.0,
    outlier_score: float | None = 5.0,
    views_per_sub: float | None = 2.0,
    query: str = "woodworking",
) -> OutlierCandidate:
    return OutlierCandidate(
        video_id=video_id,
        title=title,
        channel_id=f"ch-{video_id}",
        channel_title=f"Channel {video_id}",
        views=views,
        duration_s=duration_s,
        published_at="2026-06-01T12:00:00Z",
        query=query,
        is_short=duration_s <= 180,
        channel_subscribers=100_000,
        channel_median_views=40_000.0,
        outlier_score=outlier_score,
        views_per_sub=views_per_sub,
    )


def test_derive_topic_title_strips_bracket_noise_and_falls_back():
    assert derive_topic_title("[2026 UPDATE] French Cleat Wall (Easy DIY)", "workshop") == "French Cleat Wall"
    assert derive_topic_title("   [SHORT]   ", "woodworking storage") == "[SHORT]"
    assert derive_topic_title("  ", "woodworking storage") == "woodworking storage"


def test_suggest_topics_shows_official_source_ranks_dedupes_and_filters():
    report = OutlierReport(
        queries=("woodworking", "workshop"),
        generated_at="2026-06-02T00:00:00+00:00",
        candidates=(
            _candidate(
                "vid00000001", "French Cleat Tool Wall [2026]", views=500_000, outlier_score=10.0, views_per_sub=4.0
            ),
            _candidate(
                "vid00000002", "French Cleat Tool Wall (DIY)", views=120_000, outlier_score=2.0, views_per_sub=1.0
            ),
            _candidate("vid00000003", "Chainsaw Carving Hacks", views=900_000, outlier_score=15.0, views_per_sub=8.0),
            _candidate("vid00000004", "Chisel Sharpening Guide", views=300_000, outlier_score=6.0, views_per_sub=3.0),
            _candidate(
                "vid00000005",
                "Workbench Joinery Explained",
                views=250_000,
                duration_s=420.0,
                outlier_score=None,
                views_per_sub=None,
            ),
        ),
        quota_units_used=104,
    )
    channel_id = uuid4()
    trend = suggest_topics_from_outliers(
        report,
        max_topics=10,
        forbidden_topics=["chainsaw"],
        used_topics={"Chisel Sharpening Guide"},
        channel_id=channel_id,
    )

    assert trend.source_provider == "youtube_data_api_v3"
    assert trend.source_license == "official_api"
    assert trend.channel_id == channel_id
    assert trend.quota_units_used == 104
    assert [s.topic for s in trend.suggestions] == ["French Cleat Tool Wall", "Workbench Joinery Explained"]

    first, second = trend.suggestions
    assert first.score == 100.0
    assert first.angle == "Short-form breakout (10.0x channel median views)"
    assert first.source == TopicSource(
        provider="youtube_data_api_v3",
        license_type="official_api",
        query="woodworking",
        video_id="vid00000001",
        video_url="https://www.youtube.com/watch?v=vid00000001",
        title="French Cleat Tool Wall [2026]",
        channel_id="ch-vid00000001",
        channel_title="Channel vid00000001",
        published_at="2026-06-01T12:00:00Z",
        views=500_000,
        duration_s=90.0,
        is_short=True,
        outlier_score=10.0,
        views_per_sub=4.0,
    )
    assert second.angle == "Long-form topic (250,000 observed views)"
    assert second.source.video_url == "https://www.youtube.com/watch?v=vid00000005"


def test_suggest_topics_respects_max_topics_and_rejects_invalid_limit():
    offline = discover_outliers(OfflineOutlierProvider(), ["tides"], per_query=6, min_views=0)
    trend = suggest_topics_from_outliers(
        offline,
        max_topics=3,
        source_provider="offline",
        source_license="offline_fixture",
    )
    assert len(trend.suggestions) == 3
    assert all(s.source.provider == "offline" for s in trend.suggestions)

    with pytest.raises(ValueError, match="max_topics must be positive"):
        suggest_topics_from_outliers(offline, max_topics=0)


def test_trend_report_roundtrip_persistence_and_tenant_isolation(tmp_path):
    tenant_a = UUID(int=101)
    tenant_b = UUID(int=202)
    report_id = uuid4()
    created_at = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

    report = TrendReport(
        id=report_id,
        created_at=created_at,
        queries=("workshop",),
        generated_at=created_at.isoformat(),
        source_provider="youtube_data_api_v3",
        source_license="official_api",
        channel_id=None,
        suggestions=(
            TopicSuggestion(
                topic="Workshop storage",
                angle="Long-form breakout (5.0x channel median views)",
                score=100.0,
                source=TopicSource(
                    provider="youtube_data_api_v3",
                    license_type="official_api",
                    query="workshop",
                    video_id="sample-0000",
                    video_url="https://www.youtube.com/watch?v=sample-0000",
                    title="Workshop storage",
                    channel_id="ch-1",
                    channel_title="Workshop Channel",
                    published_at="2026-01-01T00:00:00Z",
                    views=250_000,
                    duration_s=780.0,
                    is_short=False,
                    outlier_score=5.0,
                    views_per_sub=2.0,
                ),
            ),
        ),
        quota_units_used=104,
    )

    path = save_trend_report(tmp_path, tenant_a, str(report_id), report)
    assert path == tmp_path.resolve() / "tenants" / str(tenant_a) / "intel" / "trends" / str(report_id) / "trends.json"
    assert load_trend_report(tmp_path, tenant_a, str(report_id)) == report
    assert load_trend_report(tmp_path, tenant_b, str(report_id)) is None
    assert load_trend_report(tmp_path, tenant_b, f"../../{tenant_a}/intel/trends/{report_id}") is None

    # Symlink escape across tenant boundary must be blocked.
    other_path = save_trend_report(tmp_path, tenant_b, str(report_id), report)
    other_path.unlink()
    other_path.symlink_to(path)
    with pytest.raises(ValueError, match="escapes tenant intel directory"):
        load_trend_report(tmp_path, tenant_b, str(report_id))
    with pytest.raises(ValueError, match="escapes tenant intel directory"):
        save_trend_report(tmp_path, tenant_b, str(report_id), report)

    assert delete_trend_report(tmp_path, tenant_a, str(report_id)) is True
    assert load_trend_report(tmp_path, tenant_a, str(report_id)) is None
    assert delete_trend_report(tmp_path, tenant_a, str(report_id)) is False
