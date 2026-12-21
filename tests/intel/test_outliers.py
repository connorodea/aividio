import json
import traceback
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from video_studio.intel import (
    ChannelBaseline,
    OfflineOutlierProvider,
    OutlierCandidate,
    OutlierReport,
    OutlierVideo,
    YouTubeDataApiError,
    YouTubeDataApiOutlierProvider,
    YouTubeInvalidKeyError,
    YouTubeQuotaExceededError,
    discover_outliers,
    load_outlier_report,
    parse_iso_duration,
    save_outlier_report,
    score_outliers,
)

_KEY = "fixture-secret-key"
_VIDEO_PARTS = "contentDetails,statistics,snippet"


@pytest.fixture
def responses():
    return json.loads((Path(__file__).parent / "fixtures" / "youtube_outliers.json").read_text(encoding="utf-8"))


def _video(video_id, *, views=120_000, duration_s=180):
    return OutlierVideo(
        video_id,
        f"Video {video_id}",
        video_id,
        f"Channel {video_id}",
        views,
        duration_s,
        "2026-05-12T12:00:00Z",
        "workshop",
    )


def test_scoring_math_ranking_and_first_query_deduplication():
    breakout = _video("breakout")
    mainstream = _video("mainstream", views=500_000, duration_s=180.5)
    videos = [mainstream, breakout, _video("small", views=99_999), replace(breakout, query="storage")]
    baselines = {"mainstream": ChannelBaseline(250_000, 100_000), "breakout": ChannelBaseline(15_000, 60_000)}

    candidates = score_outliers(videos, baselines, min_views=100_000, shorts="include")

    assert [item.video_id for item in candidates] == ["breakout", "mainstream"]
    first, second = candidates
    assert (first.outlier_score, first.views_per_sub) == (8.0, 2.0)
    assert (second.outlier_score, second.views_per_sub) == (2.0, 5.0)
    assert first.query == "workshop"
    assert first.is_short and not second.is_short


def test_scoring_keeps_missing_and_zero_denominators_without_dividing():
    videos = [_video("zero"), _video("missing"), _video("valid", views=0), _video("no-median"), _video("unknown")]
    baselines = {
        "zero": ChannelBaseline(0, 0),
        "valid": ChannelBaseline(10_000, None),
        "no-median": ChannelBaseline(None, 12_000),
        "unknown": None,
    }
    candidates = score_outliers(videos, baselines, min_views=0, shorts="include")
    assert [item.video_id for item in candidates] == ["valid", "zero", "missing", "no-median", "unknown"]
    assert candidates[0].outlier_score == 0
    assert [item.outlier_score for item in candidates[1:]] == [None, None, None, None]
    assert [item.views_per_sub for item in candidates] == [None, None, None, 10.0, None]
    assert [item.channel_median_views for item in candidates] == [10_000, 0, None, None, None]
    assert [item.channel_subscribers for item in candidates] == [None, 0, None, 12_000, None]


@pytest.mark.parametrize(("shorts", "expected"), [("only", ["short"]), ("exclude", ["long"])])
def test_shorts_filter_at_180_seconds(shorts, expected):
    items = [_video("short"), _video("long", duration_s=180.001)]
    assert [item.video_id for item in score_outliers(items, {}, min_views=100_000, shorts=shorts)] == expected


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("PT1H2M3S", 3723), ("PT3M", 180), ("PT0S", 0), ("PT1.25S", 1.25), ("P2D", 172800), ("P1DT1H", 90000)],
)
def test_iso_duration(value, seconds):
    assert parse_iso_duration(value) == seconds


@pytest.mark.parametrize("value", ["", "P", "PT", "P1DT", "P1M", "PT3S1M", "PT-1S", "1:02:03", "PT3M\n"])
def test_reject_invalid_iso_duration(value):
    with pytest.raises(ValueError, match="invalid ISO-8601"):
        parse_iso_duration(value)


def test_report_round_trip_and_offline_determinism():
    queries = [" workshop ", "storage", "workshop"]
    report = discover_outliers(OfflineOutlierProvider(), queries)
    again = discover_outliers(OfflineOutlierProvider(), queries)
    assert report.candidates == again.candidates
    assert report.queries == ("workshop", "storage")
    assert len(report.candidates) == 50
    assert report.quota_units_used == 0
    assert datetime.fromisoformat(report.generated_at).utcoffset().total_seconds() == 0
    decoded = json.loads(json.dumps(report.to_dict()))
    assert OutlierReport.from_dict(decoded) == report
    assert OutlierCandidate.from_dict(decoded["candidates"][0]) == report.candidates[0]


@pytest.mark.parametrize(
    ("queries", "options"),
    [
        ([], {}),
        ([" "], {}),
        (["workshop"], {"per_query": 0}),
        (["workshop"], {"min_views": -1}),
        (["workshop"], {"baseline_videos": 0}),
        (["workshop"], {"shorts": "unknown"}),
    ],
)
def test_discovery_rejects_invalid_inputs(queries, options):
    with pytest.raises(ValueError):
        discover_outliers(OfflineOutlierProvider(), queries, **options)


def test_api_discovery_replays_search_details_channels_and_upload_pages(responses):
    requests = [
        ("search", {"q": "workshop", "maxResults": "3"}, "search_first"),
        ("search", {"q": "workshop", "maxResults": "1", "pageToken": "more-results"}, "search_next"),
        ("search", {"q": "storage", "maxResults": "3"}, "search_storage"),
        ("videos", {"part": _VIDEO_PARTS, "id": "long,winner,too-small,removed"}, "videos"),
        ("channels", {"part": "statistics,contentDetails", "id": "UC_wood,UC_fast"}, "channels"),
        ("playlistItems", {"playlistId": "UU_wood", "maxResults": "4"}, "wood_uploads"),
        ("playlistItems", {"playlistId": "UU_fast", "maxResults": "4"}, "fast_uploads"),
        (
            "playlistItems",
            {"playlistId": "UU_fast", "maxResults": "2", "pageToken": "more-uploads"},
            "fast_uploads_next",
        ),
        ("videos", {"part": "statistics", "id": "wood1,wood2,fast1,fast2,fast3,fast_removed"}, "counts"),
    ]
    expected = iter(requests * 2)

    def replay(request):
        resource, params, response = next(expected)
        assert request.url.host == "www.googleapis.com"
        assert request.url.scheme == "https"
        assert request.url.path == f"/youtube/v3/{resource}"
        assert request.method == "GET"
        assert request.headers["X-Goog-Api-Key"] == _KEY
        if resource == "search":
            params = params | {"type": "video", "part": "snippet", "order": "viewCount"}
        elif resource == "playlistItems":
            params = params | {"part": "contentDetails"}
        assert dict(request.url.params) == params
        return httpx.Response(200, json=responses[response])

    with httpx.Client(transport=httpx.MockTransport(replay)) as client:
        provider = YouTubeDataApiOutlierProvider(_KEY, client=client)
        for _ in range(2):
            report = discover_outliers(provider, ["workshop", "storage"], per_query=3, baseline_videos=4)
            assert report.quota_units_used == 306
        assert provider.quota_units_used == 612
    assert next(expected, None) is None
    assert [item.video_id for item in report.candidates] == ["winner", "long"]
    winner, long = report.candidates
    assert winner.query == "workshop"
    assert winner.is_short
    assert winner.outlier_score == 22.5
    assert winner.views_per_sub is None
    assert long.title == "Build a compact workshop"
    assert long.channel_title == "Wood Shop"
    assert long.published_at == "2026-05-12T12:00:00Z"
    assert long.duration_s == 3723
    assert long.outlier_score == 9.0
    assert long.views_per_sub == 20.0


def test_api_batches_details_channels_and_baseline_ids_by_50(responses):
    channels = [f"UC_{index}" for index in range(51)]
    videos = [f"video{index}" for index in range(51)]
    uploads = [f"upload{index}" for index in range(51)]
    requests = [
        ("videos", _VIDEO_PARTS, videos[:50], "empty"),
        ("videos", _VIDEO_PARTS, videos[50:], "empty"),
        ("channels", "statistics,contentDetails", channels[:50], "channels_batch"),
        ("playlistItems", "contentDetails", [], "uploads_batch"),
        ("playlistItems", "contentDetails", [], "uploads_batch_next"),
        ("channels", "statistics,contentDetails", channels[50:], "empty"),
        ("videos", "statistics", uploads[:50], "counts_batch"),
        ("videos", "statistics", uploads[50:], "counts_batch_next"),
    ]
    expected = iter(requests)

    def replay(request):
        resource, part, ids, response = next(expected)
        assert request.url.path == f"/youtube/v3/{resource}"
        params = request.url.params
        assert params["part"] == part
        if resource == "playlistItems":
            assert params["playlistId"] == "UU_large"
            assert params["maxResults"] == ("50" if response == "uploads_batch" else "1")
            assert params.get("pageToken") == (None if response == "uploads_batch" else "last-upload")
        else:
            assert params["id"].split(",") == ids
        return httpx.Response(200, json=responses[response])

    with httpx.Client(transport=httpx.MockTransport(replay)) as client:
        provider = YouTubeDataApiOutlierProvider(_KEY, client=client)
        assert provider.video_details([*videos, videos[0]]) == {}
        baselines = provider.channel_baselines(channels, recent=51)
    assert next(expected, None) is None
    assert len(baselines) == 51
    assert baselines["UC_0"] == ChannelBaseline(median_views=70)
    assert baselines["UC_50"] == ChannelBaseline()
    assert provider.quota_units_used == 8


@pytest.mark.parametrize(
    ("status", "response", "error", "retryable"),
    [
        (403, "quota_exceeded", YouTubeQuotaExceededError, False),
        (400, "bad_key", YouTubeInvalidKeyError, False),
        (400, "bad_key_error_info", YouTubeInvalidKeyError, False),
        (403, "empty", YouTubeDataApiError, False),
        (429, "empty", YouTubeDataApiError, True),
        (503, "empty", YouTubeDataApiError, True),
    ],
)
def test_api_typed_errors_omit_key(status, response, error, retryable, responses):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=responses[response]))
    with httpx.Client(transport=transport) as client:
        provider = YouTubeDataApiOutlierProvider(_KEY, client=client)
        with pytest.raises(error) as failure:
            provider.search_videos("workshop", max_results=1, order="viewCount")
    assert type(failure.value) is error
    assert failure.value.retryable is retryable
    assert _KEY not in str(failure.value)
    assert provider.quota_units_used == 100


@pytest.mark.parametrize("transport_error", [httpx.ReadTimeout, httpx.ConnectError])
def test_api_transport_errors_omit_key_from_traceback(transport_error):
    def fail(request):
        assert request.extensions["timeout"]["read"] == 2.5
        raise transport_error(f"sensitive request metadata {_KEY}", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        provider = YouTubeDataApiOutlierProvider(_KEY, client=client, timeout_s=2.5)
        with pytest.raises(YouTubeDataApiError) as failure:
            provider.video_details(["winner"])
    assert failure.value.retryable
    assert _KEY not in "".join(traceback.format_exception(failure.value))


def test_api_rejects_malformed_response_and_does_not_follow_redirects():
    def replay(request):
        assert request.url.host == "www.googleapis.com"
        if request.url.params.get("q") == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.invalid"})
        return httpx.Response(200, text="invalid JSON")

    with httpx.Client(transport=httpx.MockTransport(replay), follow_redirects=True) as client:
        provider = YouTubeDataApiOutlierProvider(_KEY, client=client)
        with pytest.raises(YouTubeDataApiError, match="invalid response"):
            provider.video_details(["winner"])
        with pytest.raises(YouTubeDataApiError, match="HTTP 302"):
            provider.search_videos("redirect", max_results=1, order="relevance")


def test_report_persistence_isolated_by_tenant(tmp_path):
    tenant_a = UUID(int=1)
    tenant_b = UUID(int=2)
    report = discover_outliers(OfflineOutlierProvider(), ["workshop"], per_query=2)
    path = save_outlier_report(tmp_path, tenant_a, "workshop", report)
    assert path == tmp_path.resolve() / "tenants" / str(tenant_a) / "intel" / "outliers" / "workshop" / "outliers.json"
    assert load_outlier_report(tmp_path, tenant_a, "workshop") == report
    assert load_outlier_report(tmp_path, tenant_b, "workshop") is None
    assert load_outlier_report(tmp_path, tenant_b, f"../../{tenant_a}/intel/outliers/workshop") is None

    other = discover_outliers(OfflineOutlierProvider(), ["storage"], per_query=1)
    other_path = save_outlier_report(tmp_path, tenant_b, "workshop", other)
    assert load_outlier_report(tmp_path, tenant_a, "workshop") == report
    assert load_outlier_report(tmp_path, tenant_b, "workshop") == other
    other_path.unlink()
    other_path.symlink_to(path)
    with pytest.raises(ValueError, match="escapes tenant intel directory"):
        load_outlier_report(tmp_path, tenant_b, "workshop")
    with pytest.raises(ValueError, match="escapes tenant intel directory"):
        save_outlier_report(tmp_path, tenant_b, "workshop", other)
    assert load_outlier_report(tmp_path, tenant_a, "workshop") == report
