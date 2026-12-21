"""Unit tests for video_studio.intel.cohort (cohort specs + age-matched benchmarks)."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from video_studio.intel import cohort as co
from video_studio.providers.base import ProviderError


def _segments(count: int, words_each: int = 10) -> list[dict[str, Any]]:
    return [
        {
            "start": float(i * 4),
            "duration": 4.0,
            "text": " ".join(["word"] * words_each),
        }
        for i in range(count)
    ]


def _transcript_record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "video_id": "vid_001",
        "title": "Shop Layout Fundamentals — Bench Notes",
        "channel_id": "UC_bench",
        "channel_name": "Bench Notes",
        "duration_seconds": 600,
        "view_count": 2_000,
        "published_at": "2026-10-01T12:00:00Z",
        "is_auto_generated": True,
        "status": "success",
        "transcript": _segments(150),  # 1500 words in 10 min -> 150 WPM
    }
    base.update(overrides)
    return base


def _raw_channel_video(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "video_id": "v_raw",
        "title": "Hand Cut Joinery",
        "author": "Shop",
        "channel_id": "UC_shop",
        "number_of_views": 1_500,
        "video_length": "15:00",
        "published_time": "10 days ago",
    }
    base.update(overrides)
    return base


class TestCohortSpecFunctions:
    def test_transcript_segments_word_count_and_window_text(self) -> None:
        assert len(co.transcript_segments(_transcript_record())) == 150
        json_str = json.dumps([{"start": 0.0, "text": "opening hook"}])
        assert co.transcript_segments({"transcript": json_str}) == [{"start": 0.0, "text": "opening hook"}]
        for bad in (None, {"transcript": "not json"}, {"transcript": 42}, {}):
            assert co.transcript_segments(bad) == []

        segs = [{"start": "bad", "text": "skip"}, {"start": 5.0, "text": "keep\nthis"}]
        assert co.word_count(segs) == 3
        assert co.window_text(segs, 0.0, 10.0) == "keep this"

    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("Why Sharp Edges Fail — Bench Notes", "—"),
            ("Small Garage Layout | Workshop", "|"),
            ("Self-Centering Jig Without Separator", None),
        ],
    )
    def test_title_separator(self, title: str, expected: str | None) -> None:
        assert co.title_separator(title) == expected

    def test_video_metrics_and_invalid_records(self) -> None:
        m = co.video_metrics(_transcript_record())
        assert m is not None
        assert m["wpm"] == pytest.approx(150.0)
        assert m["hook_words"] == 80
        assert m["title_separator"] == "—"

        for bad in (
            None,
            _transcript_record(status="failed"),
            _transcript_record(duration_seconds=0),
            _transcript_record(duration_seconds="bad"),
            _transcript_record(transcript=[]),
        ):
            assert co.video_metrics(bad) is None

    def test_distribution_dominant_separator_and_prompt_block(self) -> None:
        strict = co.distribution([138, 140, 142], strictness_iqr_ratio=0.25)
        assert strict["strictness"] == "strict"
        loose = co.distribution([300, 1200, 2400], strictness_iqr_ratio=0.25)
        assert loose["strictness"] == "loose"
        assert co.distribution([True, "x"])["n"] == 0

        sep = co.dominant_separator([{"title_separator": "—"}, {"title_separator": "—"}, {"title_separator": None}])
        assert sep == {"separator": "—", "share": 0.67}
        assert co.dominant_separator([]) == {"separator": None, "share": 0.0}
        assert co.dominant_separator([{"title_separator": None}]) == {"separator": None, "share": 0.0}

        now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        metrics_list = [
            m
            for m in (co.video_metrics(_transcript_record(video_id=f"v{i}", view_count=i * 100)) for i in range(1, 4))
            if m is not None
        ]
        built = co.build_cohort(metrics_list, channel=_transcript_record(), now=now)
        assert built["cohort_size"] == 3
        assert [v["video_id"] for v in built["videos"]] == ["v3", "v2", "v1"]

        prompt = co.prompt_block(built, min_convention_share=0.5)
        assert "aim for 150" in prompt
        assert 'usually read "<hook> — <subject>"' in prompt
        assert co.prompt_block(None) == ""
        assert co.prompt_block({"cohort_size": 0}) == ""

    def test_fetch_build_and_persist_cohort_spec(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        spec = co.fetch_and_build_cohort(
            "https://www.youtube.com/@makershop",
            options=co.CohortOptions(top_n=5, min_duration_s=300.0),
        )
        assert spec["cohort_size"] == 5
        co.save_cohort_spec(tmp_path, tid, "https://www.youtube.com/@makershop", spec)
        assert co.cohort_spec_path(tmp_path, tid, "@makershop").is_file()
        loaded = co.load_cohort_spec(tmp_path, tid, "@makershop")
        assert loaded["cohort_size"] == 5
        assert co.channel_slug_from_url("") == "channel"

        class FailingCohortProvider:
            name = "fail"

            def fetch_channel_transcripts(self, channel_url: str, *, top_n: int = 20, language: str = "en") -> list:
                raise ProviderError("upstream down", retryable=True)

            def fetch_channel_videos(self, channel_id: str) -> list:
                raise ProviderError("upstream down", retryable=True)

        with pytest.raises(ProviderError) as exc_info:
            co.fetch_and_build_cohort("https://youtube.com/@x", provider=FailingCohortProvider())
        assert exc_info.value.retryable is True

        degraded = co.fetch_and_build_cohort(
            "https://youtube.com/@x",
            provider=FailingCohortProvider(),
            degrade_on_error=True,
        )
        assert degraded["cohort_size"] == 0
        assert degraded["errors"] == ["upstream down"]


class TestBenchmarksFunctions:
    def test_parsers_and_normalize_video(self) -> None:
        assert co.parse_relative_age("Streamed a day ago") == 1.0
        assert co.parse_relative_age("2 weeks ago") == 14.0
        assert co.parse_relative_age("unknown") is None
        assert co.parse_relative_age(None) is None  # type: ignore[arg-type]

        assert co.parse_duration("10:30") == 630
        assert co.parse_duration("1:02:03") == 3723
        assert co.parse_duration("bad") is None

        assert co.parse_views("12,345 views") == 12_345
        assert co.parse_views(900) == 900
        assert co.parse_views(True) is None
        assert co.parse_views("no digits") is None

        norm = co.normalize_video(_raw_channel_video())
        assert norm is not None
        assert norm["views_per_day"] == pytest.approx(150.0)
        assert co.normalize_video({"video_id": "x"}) is None
        assert co.normalize_video(None) is None

        assert co.keep_video(norm, min_duration_s=120, max_age_days=180.0) is True
        assert co.keep_video({**norm, "age_days": 300.0}, min_duration_s=120, max_age_days=180.0) is False
        assert len(co.dedupe_videos([norm, norm])) == 1

    def test_age_buckets_baseline_percentile_compare_and_trend(self) -> None:
        assert co.age_bucket(1.5) == "0-3d"
        assert co.age_bucket(10.0) == "7-30d"
        assert co.age_bucket(120.0) == "90d+"
        with pytest.raises(ValueError, match="age_buckets"):
            co.age_bucket(5.0, age_buckets=())

        assert co.percentile_rank(5.0, [5.0, 5.0, 5.0]) == 50.0
        assert co.percentile_rank(10.0, []) == 0.0

        cohort_vids = [
            {"video_id": f"c{i}", "age_days": 10.0, "views_per_day": float(rate)}
            for i, rate in enumerate((100, 200, 300))
        ]
        baseline = co.cohort_baseline(cohort_vids + [{"bad": 1}], min_bucket_n=3)
        assert baseline["7-30d"]["median"] == 200.0
        assert baseline["7-30d"]["reliable"] is True

        ours = [{"video_id": "ours1", "title": "Our Video", "age_days": 10.0, "views_per_day": 400.0}]
        compared = co.compare_videos(ours, cohort_vids)
        assert compared[0]["vs_cohort"] == pytest.approx(2.0)
        assert compared[0]["percentile"] == 100.0

        now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
        summary_1 = co.summarize_benchmark(compared, baseline, slug="shop", cohort_size=3, now=now)
        summary_2 = {**summary_1, "median_vs_cohort": 2.5, "median_percentile": 95.0, "cohort_size": 5}
        deltas = co.benchmark_trend([summary_1, summary_2])
        assert deltas["median_vs_cohort_delta"] == pytest.approx(0.5)
        assert co.benchmark_trend([summary_1]) == {}

    def test_run_benchmark_and_ledger_round_trip(self, tmp_path: Path) -> None:
        tid = uuid.uuid4()
        channel = {
            "channel": {"slug": "shop", "youtube_channel_id": "UC_ours"},
            "competitors": {"channel_ids": ["UC_rival_1", "UC_rival_2"]},
        }
        res = co.run_benchmark(
            channel,
            data_dir=tmp_path,
            tenant_id=tid,
            record=True,
            now=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
        )
        assert res["cohort_size"] > 0
        assert res["our_videos"] > 0

        # Corrupt line in JSONL is skipped safely
        ledger = co.benchmark_ledger_path(tmp_path, tid, "shop")
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write("corrupt line\n\n")
        rows = co.load_benchmark_rows(tmp_path, tid, "shop")
        assert len(rows) == 1

        # Missing own channel ID still records baseline
        baseline_only = co.run_benchmark({"channel": {"slug": "new"}, "competitors": {"channel_ids": ["UC_r"]}})
        assert baseline_only["our_videos"] == 0
        assert any("youtube_channel_id" in e for e in baseline_only["errors"])

        with pytest.raises(ValueError, match="record=True"):
            co.run_benchmark(channel, record=True)
