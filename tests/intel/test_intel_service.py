from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from tests._youtube_research import CHANNEL_ID, VIDEO_ID, YOUTUBE_KEY, YouTubeFixture
from tests._youtube_research import install_youtube as install_youtube
from video_studio import intel_service as research
from video_studio.config import Settings
from video_studio.db import Tenant
from video_studio.intel.providers import seal_tenant_api_key, tenant_intel_dir


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, youtube_data_api_key=YOUTUBE_KEY)


@pytest.fixture
def tenants():
    rows = {}

    def add(plan="free"):
        tenant = Tenant(id=uuid4(), name="fixture", plan=plan)
        rows[tenant.id] = tenant
        return tenant

    return SimpleNamespace(get=lambda _model, tenant_id: rows.get(tenant_id)), add


def test_tenant_key_precedes_server_key_and_has_no_service_cap(settings, tenants, install_youtube):
    db, add = tenants
    tenant = add()
    tenant_key = "tenant-owned-key"
    tenant.youtube_data_api_key_sealed = seal_tenant_api_key(tenant.id, tenant_key, settings=settings)
    settings.youtube_daily_quota_free = 0
    youtube = install_youtube()
    assert research.inspect_reference_video(db, settings, tenant.id, VIDEO_ID).quota_units_used == 2
    assert youtube.calls == [("videos", tenant_key), ("channels", tenant_key)]
    quota = research.get_research_quota(db, settings, tenant.id)
    assert (quota.key_source, quota.units_used, quota.units_left, quota.daily_limit) == ("tenant", 0, None, None)

    other = add()
    other.youtube_data_api_key_sealed = tenant.youtube_data_api_key_sealed
    with pytest.raises(research.ResearchUnavailable, match="could not be opened"):
        research.inspect_reference_video(db, settings, other.id, VIDEO_ID)
    assert len(youtube.calls) == 2  # A broken tenant key never falls back to the server key.


@pytest.mark.parametrize(("plan", "cap"), [("free", 300), ("pro", 3000), ("business", 8000)])
def test_plan_caps_and_not_configured(settings, tenants, install_youtube, plan, cap):
    db, add = tenants
    tenant_id = add(plan).id
    assert research.get_research_quota(db, settings, tenant_id).units_left == cap
    settings.youtube_data_api_key = " "
    assert research.get_research_quota(db, settings, tenant_id).key_source is None
    with pytest.raises(research.ResearchUnavailable, match="not configured"):
        research.run_outlier_report(db, settings, tenant_id, research.OutlierRequest(queries=["workshop"]))
    with pytest.raises(research.ResearchUnavailable, match="not configured"):
        research.inspect_reference_video(db, settings, tenant_id, VIDEO_ID)


def test_settle_actual_usage_refuse_before_request_and_reset_at_midnight(
    settings, tenants, install_youtube, monkeypatch
):
    db, add = tenants
    tenant_id, other = add().id, add().id
    youtube = install_youtube()
    settings.youtube_daily_quota_free = 146
    now = datetime(2026, 11, 26, 23, 59, 58, tzinfo=UTC)
    monkeypatch.setattr(research, "utcnow", lambda: now)
    options = research.OutlierRequest(queries=["workshop", " workshop "], per_query=25)
    report = research.run_outlier_report(db, settings, tenant_id, options)
    assert len(report.candidates) == 7 and report.queries == ("workshop",)
    assert report.quota_units_used == 104
    assert youtube.calls == [
        (resource, YOUTUBE_KEY) for resource in ("search", "videos", "channels", "playlistItems", "videos")
    ]
    assert research.get_research_quota(db, settings, other).units_left == 146
    quota = research.get_research_quota(db, settings, tenant_id)
    assert (quota.units_used, quota.units_reserved, quota.units_left) == (104, 0, 42)
    with pytest.raises(research.ResearchQuotaExceeded, match="142 YouTube quota units; 42 left") as err:
        research.run_outlier_report(db, settings, tenant_id, options)
    assert err.value.retry_after_s == 2 and len(youtube.calls) == 5
    now += timedelta(seconds=2)
    quota = research.get_research_quota(db, settings, tenant_id)
    assert (quota.units_used, quota.units_left) == (0, 146)


def test_concurrent_requests_cannot_reserve_over_the_cap(settings, tenants, install_youtube):
    db, add = tenants
    tenant_id = add().id
    started, release = Event(), Event()
    youtube = YouTubeFixture()
    settings.youtube_daily_quota_free = 105
    options = research.OutlierRequest(queries=["workshop"], per_query=1)

    def paused(request):
        started.set()
        assert release.wait(10)
        return youtube(request)

    install_youtube(paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(research.run_outlier_report, db, settings, tenant_id, options)
        try:
            assert started.wait(10)
            quota = research.get_research_quota(db, settings, tenant_id)
            assert (quota.units_used, quota.units_reserved, quota.units_left) == (0, 104, 1)
            second = pool.submit(research.inspect_reference_video, db, settings, tenant_id, VIDEO_ID)
            with pytest.raises(research.ResearchQuotaExceeded, match="1 left"):
                second.result(timeout=10)
            assert not youtube.calls
        finally:
            release.set()
        assert first.result(timeout=10).quota_units_used == 104
    quota = research.get_research_quota(db, settings, tenant_id)
    assert (quota.units_used, quota.units_reserved, quota.units_left) == (104, 0, 1)


def test_missing_and_failed_upstream_requests_are_charged_without_leaking_keys(
    settings, tenants, install_youtube, caplog
):
    db, add = tenants
    tenant_id = add().id
    youtube = install_youtube()
    with pytest.raises(research.ResearchNotFound):
        research.inspect_reference_video(db, settings, tenant_id, "missing0000")
    assert len(youtube.calls) == 1
    assert research.get_research_quota(db, settings, tenant_id).units_used == 1

    install_youtube(lambda _r: httpx.Response(500, json={"error": {"message": YOUTUBE_KEY}}))
    with caplog.at_level("DEBUG"), pytest.raises(research.ResearchUnavailable, match="HTTP 500") as err:
        research.run_outlier_report(db, settings, tenant_id, research.OutlierRequest(queries=["workshop"]))
    assert YOUTUBE_KEY not in str(err.value) + caplog.text
    quota = research.get_research_quota(db, settings, tenant_id)
    assert (quota.units_used, quota.units_reserved, quota.units_left) == (101, 0, 199)


def test_report_reads_and_lists_delete_expired_reports(settings, tenants, install_youtube, monkeypatch):
    db, add = tenants
    tenant_id, other = add("pro").id, add().id
    install_youtube()
    now = datetime(2026, 11, 26, tzinfo=UTC)
    monkeypatch.setattr(research, "utcnow", lambda: now)
    options = research.OutlierRequest(queries=["workshop"], per_query=1)
    first = research.run_outlier_report(db, settings, tenant_id, options)
    second = research.run_outlier_report(db, settings, tenant_id, options)
    assert first.created_at == now
    first_path = tenant_intel_dir(settings.data_dir, tenant_id, "outliers", str(first.id)) / "outliers.json"
    second_path = tenant_intel_dir(settings.data_dir, tenant_id, "outliers", str(second.id)) / "outliers.json"
    assert first_path.is_file() and second_path.is_file()
    assert research.get_outlier_report(settings, tenant_id, first.id) == first
    assert research.list_outlier_reports(settings, other) == []
    with pytest.raises(research.ResearchNotFound):
        research.get_outlier_report(settings, other, first.id)
    now += timedelta(days=30)
    assert len(research.list_outlier_reports(settings, tenant_id)) == 2
    recent = research.run_outlier_report(db, settings, tenant_id, options)
    now += timedelta(microseconds=1)
    with pytest.raises(research.ResearchNotFound):
        research.get_outlier_report(settings, tenant_id, first.id)
    assert not first_path.exists() and second_path.exists()
    assert [summary.id for summary in research.list_outlier_reports(settings, tenant_id)] == [recent.id]
    assert not second_path.exists()


@pytest.mark.parametrize(
    "value",
    [
        VIDEO_ID,
        f"https://www.youtube.com/watch?feature=share&v={VIDEO_ID}",
        f"https://m.youtube.com/watch?v={VIDEO_ID}&t=42",
        f"https://youtu.be/{VIDEO_ID}?si=share",
        f"https://youtube.com/shorts/{VIDEO_ID}#share",
    ],
)
def test_video_id_parsing(value):
    assert research.parse_video_id(value) == VIDEO_ID


@pytest.mark.parametrize(
    "value",
    [
        "too-short",
        f"https://youtube.com.evil/watch?v={VIDEO_ID}",
        f"https://evil@youtube.com/watch?v={VIDEO_ID}",
        f"https://youtube.com/watch?v={VIDEO_ID}&v={VIDEO_ID}",
        f"https://youtube.com/embed/{VIDEO_ID}",
        f"https://youtu.be/{VIDEO_ID}/extra",
        f"https://youtube.com/shorts/{VIDEO_ID}/extra",
        f"ftp://youtu.be/{VIDEO_ID}",
        f"https://youtu.be/\t{VIDEO_ID}",
        "https://[broken/youtube",
    ],
)
def test_reject_other_video_inputs(value):
    with pytest.raises(ValueError, match="provide a YouTube"):
        research.parse_video_id(value)


def test_chapters_and_reference_metadata(settings, tenants, install_youtube):
    assert [
        (c.start_s, c.title)
        for c in research.parse_chapters(
            "inline 0:00 skip\r\n 0:00 Intro\r\n12:34 – Tools\n1:02:03 Outro\n1:60:00 invalid\n0:60 invalid\n2:00 "
        )
    ] == [(0, "Intro"), (754, "Tools"), (3723, "Outro")]
    db, add = tenants
    tenant_id = add().id
    youtube = install_youtube()
    info = research.inspect_reference_video(db, settings, tenant_id, f"https://youtu.be/{VIDEO_ID}")
    assert info.model_dump() == {
        "video_id": VIDEO_ID,
        "title": "Workshop storage",
        "channel_id": CHANNEL_ID,
        "channel_title": "Workshop Channel",
        "duration_s": 780,
        "views": 250000,
        "likes": 400,
        "comments": 12,
        "published_at": "2026-01-01T00:00:00Z",
        "tags": ["workshop", "storage"],
        "category_id": "26",
        "chapters": [{"start_s": 0, "title": "Intro"}, {"start_s": 754, "title": "Tools"}],
        "channel_subscribers": 123,
        "channel_video_count": 9,
        "quota_units_used": 2,
    }
    assert youtube.calls == [("videos", YOUTUBE_KEY), ("channels", YOUTUBE_KEY)]
    assert research.get_research_quota(db, settings, tenant_id).units_used == 2
