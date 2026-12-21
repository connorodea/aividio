"""Tests for intel providers, opt-in paid gates, ProviderError retryability, and tenant isolation."""

import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from video_studio.config import Settings
from video_studio.intel import cohort, format_spec, niche_research, topic_demand
from video_studio.intel.providers import (
    AutocompleteProvider,
    CohortProvider,
    DemandProvider,
    HttpIntelProvider,
    IntelProvider,
    OfflineIntelProvider,
    ReferenceVideoProvider,
    open_tenant_api_key,
    safe_slug,
    seal_tenant_api_key,
    tenant_intel_dir,
)
from video_studio.providers.base import ProviderError


def _test_settings(signing_val: str = "x" * 40) -> Settings:
    return Settings(signing_secret=signing_val)  # noqa: S106


class TestProtocolsAndOfflineProvider:
    def test_offline_implements_all_protocols(self) -> None:
        offline = OfflineIntelProvider()
        assert isinstance(offline, ReferenceVideoProvider)
        assert isinstance(offline, AutocompleteProvider)
        assert isinstance(offline, DemandProvider)
        assert isinstance(offline, CohortProvider)
        assert isinstance(offline, IntelProvider)

    def test_offline_reference_video_is_reproducible(self, tmp_path: Path) -> None:
        offline = OfflineIntelProvider()
        a = offline.fetch_reference_video("https://youtu.be/dQw4w9WgXcQ", tmp_path / "a", sample_frames=4)
        b = offline.fetch_reference_video("https://youtu.be/dQw4w9WgXcQ", tmp_path / "b", sample_frames=4)
        assert a.video_id == b.video_id
        assert a.duration_s == b.duration_s
        assert a.transcript == b.transcript
        assert a.scene_times == b.scene_times
        assert len(a.frame_paths) == 4
        assert a.frame_paths[0].read_bytes() == b.frame_paths[0].read_bytes()

    @pytest.mark.parametrize(
        ("url", "frames", "threshold"),
        [
            ("", 4, 0.1),
            ("abc", -1, 0.1),
            ("abc", 2, 0.0),
            ("abc", 2, 1.5),
        ],
    )
    def test_offline_reference_video_validates_inputs(
        self,
        tmp_path: Path,
        url: str,
        frames: int,
        threshold: float,
    ) -> None:
        offline = OfflineIntelProvider()
        with pytest.raises(ProviderError) as exc_info:
            offline.fetch_reference_video(url, tmp_path, sample_frames=frames, scene_threshold=threshold)
        assert exc_info.value.retryable is False

    def test_offline_suggest_and_blank_seed(self) -> None:
        offline = OfflineIntelProvider()
        assert offline.suggest("   ") == []
        suggestions = offline.suggest("woodworking joinery")
        assert len(suggestions) == 5
        assert all("woodworking joinery" in s for s in suggestions)

    def test_offline_trend_and_related_queries(self) -> None:
        offline = OfflineIntelProvider()
        trend = offline.fetch_trend("hand planes", geo="US")
        assert trend["granularity"] == "week"
        assert trend["series"][-1]["partial"] is True
        related = offline.fetch_related_queries("hand planes", geo="US")
        assert len(related) == 4

        with pytest.raises(ProviderError) as err1:
            offline.fetch_trend("")
        assert err1.value.retryable is False
        with pytest.raises(ProviderError) as err2:
            offline.fetch_related_queries("  ")
        assert err2.value.retryable is False

    def test_offline_cohort_methods(self) -> None:
        offline = OfflineIntelProvider()
        transcripts = offline.fetch_channel_transcripts("https://youtube.com/@makershop", top_n=4)
        assert len(transcripts) == 4
        videos = offline.fetch_channel_videos("UC_makershop")
        assert len(videos) == 8

        with pytest.raises(ProviderError) as err1:
            offline.fetch_channel_transcripts("")
        assert err1.value.retryable is False
        with pytest.raises(ProviderError) as err2:
            offline.fetch_channel_videos(" ")
        assert err2.value.retryable is False


class TestHttpIntelProviderOptInAndErrors:
    def test_paid_endpoints_refused_without_opt_in(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "live-cred-value", settings=cfg)
        prov = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=False,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            settings=cfg,
        )
        for call in (
            lambda: prov.fetch_trend("joinery"),
            lambda: prov.fetch_related_queries("joinery"),
            lambda: prov.fetch_channel_transcripts("https://youtube.com/@x"),
            lambda: prov.fetch_channel_videos("UC1"),
            lambda: prov.fetch_reference_video("dQw4w9WgXcQ", tmp_path),
            lambda: prov.suggest("joinery"),
        ):
            with pytest.raises(ProviderError) as exc_info:
                call()
            assert exc_info.value.retryable is False

    def test_missing_base_url_or_credential_is_non_retryable(self) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        no_url = HttpIntelProvider(tenant_id=tid, allow_paid=True, settings=cfg)
        with pytest.raises(ProviderError) as exc_info:
            no_url.fetch_trend("joinery")
        assert exc_info.value.retryable is False

        no_cred = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            api_base_url="https://intel.example.test",
            settings=cfg,
        )
        with pytest.raises(ProviderError) as exc_info2:
            no_cred.fetch_trend("joinery")
        assert exc_info2.value.retryable is False

    @pytest.mark.parametrize(
        ("status_code", "expected_retryable"),
        [
            (400, False),
            (401, False),
            (403, False),
            (429, True),
            (502, True),
            (503, True),
        ],
    )
    def test_http_status_maps_to_retryable_flag(
        self,
        status_code: int,
        expected_retryable: bool,
    ) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "live-cred-value", settings=cfg)
        client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status_code, json={})))
        prov = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            settings=cfg,
            client=client,
        )
        with pytest.raises(ProviderError) as exc_info:
            prov.fetch_trend("joinery")
        assert exc_info.value.retryable is expected_retryable

    def test_timeout_and_transport_errors_are_retryable(self) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "live-cred-value", settings=cfg)

        def timeout_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=req)

        prov_timeout = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
        )
        with pytest.raises(ProviderError) as exc_info:
            prov_timeout.fetch_trend("joinery")
        assert exc_info.value.retryable is True

        def connect_err_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=req)

        prov_conn = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(connect_err_handler)),
        )
        with pytest.raises(ProviderError) as exc_info2:
            prov_conn.fetch_trend("joinery")
        assert exc_info2.value.retryable is True

    def test_invalid_json_is_non_retryable(self) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "live-cred-value", settings=cfg)
        client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"not-json")))
        prov = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            settings=cfg,
            client=client,
        )
        with pytest.raises(ProviderError) as exc_info:
            prov.fetch_trend("joinery")
        assert exc_info.value.retryable is False

    def test_http_provider_happy_paths_via_mock_transport(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "tenant-scoped-cred", settings=cfg)
        seen_auth: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            if "Authorization" in req.headers:
                seen_auth.append(req.headers["Authorization"])
            path = req.url.path
            if path == "/complete/search":
                return httpx.Response(200, json=["q", ["box joint jig", "", 42, "dovetail guide"]])
            if path == "/v1/trend":
                return httpx.Response(
                    200,
                    json={"items": [{"granularity": "week", "series": [{"value": 60, "partial": False}]}]},
                )
            if path == "/v1/related-queries":
                return httpx.Response(
                    200,
                    json={"items": [{"queries": ["mortise chisel", {"query": "tenon saw"}]}]},
                )
            if path == "/v1/channel-transcripts":
                return httpx.Response(200, json=[{"video_id": "v1", "duration_seconds": 400}])
            if path == "/v1/channel-videos":
                return httpx.Response(200, json={"videos": [{"video_id": "v2", "number_of_views": 500}]})
            if path == "/v1/reference-video":
                return httpx.Response(
                    200,
                    json={
                        "video_id": "ref12345678",
                        "title": "Ref",
                        "channel": "Shop",
                        "duration_s": 120.0,
                        "transcript": [{"start": 0.0, "duration": 4.0, "text": "Intro"}],
                        "scene_times": [10.0, 25.0],
                        "like_count": 12,
                        "fps": 24.0,
                    },
                )
            return httpx.Response(404)

        prov = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            suggest_url="https://suggest.example.test/complete/search",
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        assert prov.suggest("joinery") == ["box joint jig", "dovetail guide"]
        assert prov.suggest("") == []
        assert prov.fetch_trend("joinery")["granularity"] == "week"
        assert prov.fetch_related_queries("joinery") == ["mortise chisel", "tenon saw"]
        assert len(prov.fetch_channel_transcripts("https://youtube.com/@shop", top_n=5)) == 1
        assert len(prov.fetch_channel_videos("UCshop")) == 1
        ref = prov.fetch_reference_video("ref12345678", tmp_path / "ref")
        assert ref.video_id == "ref12345678"
        assert ref.fps == 24.0
        assert all(h == "Bearer tenant-scoped-cred" for h in seen_auth)

    def test_http_provider_empty_inputs_and_bad_shapes(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        cfg = _test_settings()
        sealed = seal_tenant_api_key(tid, "cred", settings=cfg)
        prov = HttpIntelProvider(
            tenant_id=tid,
            allow_paid=True,
            sealed_api_key=sealed,
            api_base_url="https://intel.example.test",
            suggest_url="https://suggest.example.test/complete/search",
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json="bad"))),
        )
        assert prov.suggest("q") == []
        for bad_call in (
            lambda: prov.fetch_trend(""),
            lambda: prov.fetch_trend("q"),
            lambda: prov.fetch_related_queries(""),
            lambda: prov.fetch_channel_transcripts(""),
            lambda: prov.fetch_channel_transcripts("https://youtube.com/@x"),
            lambda: prov.fetch_channel_videos(""),
            lambda: prov.fetch_channel_videos("UC1"),
            lambda: prov.fetch_reference_video("", tmp_path),
            lambda: prov.fetch_reference_video("abc", tmp_path),
        ):
            with pytest.raises(ProviderError) as exc_info:
                bad_call()
            assert exc_info.value.retryable is False
        assert prov.fetch_related_queries("q") == []


class TestTenantIsolation:
    def test_files_and_state_are_strictly_isolated_per_tenant(self, tmp_path: Path) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

        # 1. Niche research used-topics and competitor seeds
        niche_research.record_topic(tmp_path, tenant_a, "woodshop", "Sharpening Chisels Fast", now)
        niche_research.save_competitor_seeds(tmp_path, tenant_a, "woodshop", ["Secret Shop Layout"])
        assert "sharpening chisels fast" in niche_research.load_used_topics(tmp_path, tenant_a, "woodshop")
        assert niche_research.load_used_topics(tmp_path, tenant_b, "woodshop") == {}
        assert niche_research.competitor_seeds(tmp_path, tenant_a, "woodshop") == ["Secret Shop Layout"]
        assert niche_research.competitor_seeds(tmp_path, tenant_b, "woodshop") == []

        # 2. Format specs
        format_spec.save_format_spec(tmp_path, tenant_a, "vid_alpha", {"video_id": "vid_alpha", "duration_s": 90})
        assert format_spec.load_format_spec(tmp_path, tenant_a, "vid_alpha")["video_id"] == "vid_alpha"
        assert format_spec.load_format_spec(tmp_path, tenant_b, "vid_alpha") == {}

        # 3. Cohort specs and benchmark ledgers
        cohort.save_cohort_spec(tmp_path, tenant_a, "UC_alpha", {"cohort_size": 7})
        cohort.append_benchmark_row(tmp_path, tenant_a, "woodshop", {"at": now.isoformat(), "our_videos": 2})
        assert cohort.load_cohort_spec(tmp_path, tenant_a, "UC_alpha")["cohort_size"] == 7
        assert cohort.load_cohort_spec(tmp_path, tenant_b, "UC_alpha") == {}
        assert len(cohort.load_benchmark_rows(tmp_path, tenant_a, "woodshop")) == 1
        assert cohort.load_benchmark_rows(tmp_path, tenant_b, "woodshop") == []

        # 4. Demand cache paths live under distinct tenant directories
        cache_a = topic_demand.demand_cache_path(tmp_path, tenant_a, "chisels")
        cache_b = topic_demand.demand_cache_path(tmp_path, tenant_b, "chisels")
        assert str(tenant_a) in str(cache_a)
        assert str(tenant_b) in str(cache_b)
        assert cache_a != cache_b

    def test_sealed_credential_cannot_be_opened_by_another_tenant(self) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        cfg = _test_settings()

        sealed = seal_tenant_api_key(tenant_a, "alpha-private-credential", settings=cfg)
        assert open_tenant_api_key(tenant_a, sealed, settings=cfg) == "alpha-private-credential"

        with pytest.raises(ProviderError) as exc_info:
            open_tenant_api_key(tenant_b, sealed, settings=cfg)
        assert exc_info.value.retryable is False

        # Empty / unconfigured signing secret also fails cleanly with ProviderError(retryable=False)
        empty_cfg = Settings(signing_secret="")
        with pytest.raises(ProviderError):
            seal_tenant_api_key(tenant_a, "val", settings=empty_cfg)
        with pytest.raises(ProviderError):
            seal_tenant_api_key(tenant_a, "   ", settings=cfg)

    def test_slug_traversal_cannot_escape_tenant_directory(self, tmp_path: Path) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()

        # Crafted traversal slug stays strictly inside tenant_a's directory
        crafted = f"../../{tenant_b}/intel/channels/woodshop"
        path = niche_research.topics_state_path(tmp_path, tenant_a, crafted)
        tenant_a_root = (tmp_path / "tenants" / str(tenant_a) / "intel").resolve()
        assert path.resolve().is_relative_to(tenant_a_root)
        assert safe_slug("..") == "default"
        assert safe_slug("...") == "default"

        with pytest.raises(ValueError, match="invalid path segment"):
            tenant_intel_dir(tmp_path, tenant_a, "..")
