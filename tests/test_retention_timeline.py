"""Unit tests for VS-15-011: retention at timeline events (deterministic mapping, per-format hook window,
duration rejection, unavailable curve semantics, retrieval time & metric definitions).

All tests run completely offline using deterministic fixtures with zero network calls.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from video_studio import retention_timeline as rtl
from video_studio.intel import format_spec as intel_fs
from video_studio.intel.providers import ReferenceVideo
from video_studio.timeline import Asset, Provenance, Timeline, VisualClip

TENANT_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
RETRIEVED_AT = datetime(2026, 12, 13, 18, 30, 0, tzinfo=UTC)

FIXTURE_DURATION_MS = 30_000
FIXTURE_EVENTS = (
    rtl.TimelineEvent(event_id="scene_0", event_kind="scene", start_ms=0, end_ms=3_000, label="Hook"),
    rtl.TimelineEvent(event_id="scene_1", event_kind="scene", start_ms=3_000, end_ms=10_000, label="Setup"),
    rtl.TimelineEvent(event_id="scene_2", event_kind="scene", start_ms=10_000, end_ms=30_000, label="Body"),
)

FIXTURE_POINTS = [
    {"time_ms": 0, "audience_watch_ratio": 1.0, "relative_retention_performance": 0.72},
    {"time_ms": 1_500, "audience_watch_ratio": 0.91, "relative_retention_performance": 0.69},
    {"time_ms": 3_000, "audience_watch_ratio": 0.84, "relative_retention_performance": 0.65},
    {"time_ms": 6_000, "audience_watch_ratio": 0.73, "relative_retention_performance": 0.60},
    {"time_ms": 10_000, "audience_watch_ratio": 0.62, "relative_retention_performance": 0.55},
    {"time_ms": 20_000, "audience_watch_ratio": 0.48, "relative_retention_performance": 0.50},
    {"time_ms": 30_000, "audience_watch_ratio": 0.36, "relative_retention_performance": 0.45},
]


class TestPerFormatHookWindow:
    def test_hook_window_comes_from_format_spec_not_constant(self) -> None:
        short_spec = rtl.extract_format_spec(
            {"format_key": "short", "hook_window_s": 3.0, "opening_segment_window_s": 10.0}
        )
        long_spec = rtl.extract_format_spec(
            {"format_key": "long_form", "hook_window_s": 10.0, "opening_segment_window_s": 20.0}
        )

        snap_short = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_hook_test",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=FIXTURE_EVENTS,
            format_spec=short_spec,
            raw_retention_points=FIXTURE_POINTS,
            retrieved_at=RETRIEVED_AT,
        )
        snap_long = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_hook_test",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=FIXTURE_EVENTS,
            format_spec=long_spec,
            raw_retention_points=FIXTURE_POINTS,
            retrieved_at=RETRIEVED_AT,
        )

        assert snap_short.configured_hook_window_s == 3.0
        assert snap_long.configured_hook_window_s == 10.0
        assert snap_short.hook_summary is not None
        assert snap_long.hook_summary is not None

        # Short hook window [0..3s]: points at 0ms, 1500ms, 3000ms -> end_watch_ratio=0.84.
        assert snap_short.hook_summary.point_count == 3
        assert snap_short.hook_retention_ratio == pytest.approx(0.84)
        assert snap_short.opening_segment_retention_ratio == pytest.approx(0.62)

        # Long-form hook window [0..10s]: points at 0..10000ms -> end_watch_ratio=0.62.
        assert snap_long.hook_summary.point_count == 5
        assert snap_long.hook_retention_ratio == pytest.approx(0.62)
        assert snap_long.opening_segment_retention_ratio == pytest.approx(0.48)

    def test_extracts_hook_window_from_intel_format_spec_shape(self) -> None:
        ref = ReferenceVideo(
            video_id="dQw4w9WgXcQ",
            source_url="https://youtu.be/dQw4w9WgXcQ",
            title="Reference",
            channel="RefChan",
            duration_s=60.0,
            transcript=[{"start": 0.0, "duration": 4.0, "text": "Why does this happen?"}],
            scene_times=[0.0, 5.0, 15.0, 40.0],
            frame_paths=[],
        )
        built = intel_fs.build_format_spec(ref, options=intel_fs.FormatSpecOptions(hook_window_s=6.5))
        spec = rtl.extract_format_spec(built, source="intel_format_spec")
        assert spec.hook_window_s == pytest.approx(6.5)
        assert spec.format_key == "ref-dqw4w9wgxcq"
        assert spec.spec_metadata["reference_video_id"] == "dQw4w9WgXcQ"

    @pytest.mark.parametrize(
        "bad_spec",
        [
            {"format_key": "short"},
            {"format_key": "short", "hook_window_s": 0},
            {"format_key": "short", "hook_window_s": -2.0},
            {"format_key": "short", "hook_window_s": float("nan")},
            {"format_key": "short", "hook_window_s": True},
            {"format_key": "short", "hook_window_s": 5.0, "opening_segment_window_s": 3.0},
            {"hook": {"window_s": [0.0, 0.0]}, "format_key": "short"},
            {"hook_window_s": 3.0},
        ],
    )
    def test_invalid_or_missing_hook_window_in_format_spec_is_rejected(self, bad_spec: dict) -> None:
        with pytest.raises(rtl.RetentionTimelineValidationError):
            rtl.extract_format_spec(bad_spec)


class TestDeterministicTimelineMapping:
    def test_fixture_timeline_boundary_mapping_and_determinism(self) -> None:
        spec = rtl.RetentionFormatSpec(format_key="short", hook_window_s=3.0)

        snap_ordered = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_det_1",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=FIXTURE_EVENTS,
            format_spec=spec,
            raw_retention_points=FIXTURE_POINTS,
            retrieved_at=RETRIEVED_AT,
            snapshot_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        )
        snap_shuffled = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_det_1",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=list(reversed(FIXTURE_EVENTS)),
            format_spec=spec,
            raw_retention_points=list(reversed(FIXTURE_POINTS)),
            retrieved_at=RETRIEVED_AT,
            snapshot_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        )

        # Identical serialized dicts regardless of input ordering.
        assert rtl.snapshot_to_dict(snap_ordered) == rtl.snapshot_to_dict(snap_shuffled)

        # Verify exact half-open [start, end) + terminal end boundary mapping.
        mapped_by_time = {pt.time_ms: pt.timeline_event_id for pt in snap_ordered.mapped_points}
        assert mapped_by_time == {
            0: "scene_0",
            1_500: "scene_0",
            3_000: "scene_1",
            6_000: "scene_1",
            10_000: "scene_2",
            20_000: "scene_2",
            30_000: "scene_2",
        }

        # Verify opening segment derived cleanly from timeline when not explicitly set in format spec.
        assert snap_ordered.opening_segment_summary is not None
        assert snap_ordered.opening_segment_summary.derived_from_timeline is True
        assert snap_ordered.opening_segment_window_s == pytest.approx(3.0)

        # Verify per-event summaries match known fixture math.
        by_ev = {s.event_id: s for s in snap_ordered.event_summaries}
        assert by_ev["scene_0"].point_count == 2
        assert by_ev["scene_0"].start_watch_ratio == pytest.approx(1.0)
        assert by_ev["scene_0"].end_watch_ratio == pytest.approx(0.91)
        assert by_ev["scene_0"].drop_off_ratio == pytest.approx(0.09)
        assert by_ev["scene_1"].point_count == 2
        assert by_ev["scene_1"].mean_watch_ratio == pytest.approx((0.84 + 0.73) / 2.0)
        assert by_ev["scene_2"].point_count == 3
        assert by_ev["scene_2"].end_watch_ratio == pytest.approx(0.36)

    def test_overlapping_shot_takes_deterministic_precedence_over_scene(self) -> None:
        events = [
            rtl.TimelineEvent(event_id="scene_0", event_kind="scene", start_ms=0, end_ms=10_000),
            rtl.TimelineEvent(event_id="s1", event_kind="shot", start_ms=0, end_ms=4_000, beat_id="b1"),
            rtl.TimelineEvent(event_id="s2", event_kind="shot", start_ms=4_000, end_ms=10_000, beat_id="b2"),
        ]
        snap = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_shots",
            video_duration_ms=10_000,
            timeline_events=events,
            format_spec=rtl.RetentionFormatSpec(format_key="short", hook_window_s=4.0),
            raw_retention_points=[
                {"elapsed_ratio": 0.2, "audience_watch_ratio": 0.95},
                {"elapsed_ratio": 0.5, "audience_watch_ratio": 0.75},
            ],
            retrieved_at=RETRIEVED_AT,
        )
        assert [(p.time_ms, p.timeline_event_id, p.timeline_event_kind) for p in snap.mapped_points] == [
            (2_000, "s1", "shot"),
            (5_000, "s2", "shot"),
        ]

    def test_canonical_timeline_extraction_maps_visual_scenes(self) -> None:
        prov = Provenance(source="fixture", license="public-domain")
        tl = Timeline(
            duration_ms=12_000,
            assets=[
                Asset(id="a1", kind="image", path="assets/a1.png", sha256="1" * 64, provenance=prov),
                Asset(id="a2", kind="image", path="assets/a2.png", sha256="2" * 64, provenance=prov),
            ],
            items=[
                VisualClip(asset_id="a1", start_ms=0, duration_ms=4_000),
                VisualClip(asset_id="a2", start_ms=4_000, duration_ms=8_000),
            ],
        )
        events, dur_ms = rtl.events_from_canonical_timeline(tl)
        assert dur_ms == 12_000
        assert [(e.event_id, e.start_ms, e.end_ms, e.asset_id) for e in events] == [
            ("scene_0", 0, 4_000, "a1"),
            ("scene_1", 4_000, 12_000, "a2"),
        ]


class TestDurationBoundsRejection:
    @pytest.mark.parametrize(
        "bad_point",
        [
            {"time_ms": 30_001, "audience_watch_ratio": 0.5},
            {"time_ms": -1, "audience_watch_ratio": 0.5},
            {"time_s": 30.5, "audience_watch_ratio": 0.5},
            {"time_s": -0.1, "audience_watch_ratio": 0.5},
            {"elapsed_ratio": 1.01, "audience_watch_ratio": 0.5},
            {"elapsed_ratio": -0.05, "audience_watch_ratio": 0.5},
            {"time_ms": 5_000, "audience_watch_ratio": -0.1},
            {"time_ms": 5_000, "audience_watch_ratio": float("nan")},
            {"time_ms": 5_000, "audience_watch_ratio": 0.8, "relative_retention_performance": 1.5},
        ],
    )
    def test_points_beyond_duration_or_invalid_are_rejected(self, bad_point: dict) -> None:
        with pytest.raises(rtl.RetentionTimelineValidationError):
            rtl.map_retention_to_timeline(
                tenant_id=TENANT_A,
                external_video_id="vid_bad_pt",
                video_duration_ms=FIXTURE_DURATION_MS,
                timeline_events=FIXTURE_EVENTS,
                format_spec=rtl.RetentionFormatSpec(format_key="short", hook_window_s=3.0),
                raw_retention_points=[bad_point],
                retrieved_at=RETRIEVED_AT,
            )

    def test_timeline_event_beyond_duration_is_rejected(self) -> None:
        with pytest.raises(rtl.RetentionTimelineValidationError, match="exceeds video_duration_ms"):
            rtl.parse_timeline_events(
                [{"event_id": "scene_0", "start_ms": 0, "end_ms": 35_000}],
                video_duration_ms=FIXTURE_DURATION_MS,
            )


class TestUnavailableRetentionAndMetadata:
    @pytest.mark.parametrize("missing_curve", [None, []])
    def test_missing_retention_curve_is_unavailable_never_zero(self, missing_curve: list | None) -> None:
        spec = rtl.RetentionFormatSpec(format_key="short", hook_window_s=3.0, opening_segment_window_s=10.0)
        snap = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_missing_curve",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=FIXTURE_EVENTS,
            format_spec=spec,
            raw_retention_points=missing_curve,
            retrieved_at=RETRIEVED_AT,
        )
        assert snap.retention_status == "unavailable"
        assert snap.retention_available is False
        assert snap.point_count == 0
        assert snap.mapped_points == ()
        assert snap.hook_retention_ratio is None
        assert snap.opening_segment_retention_ratio is None
        assert snap.hook_summary is None
        assert snap.opening_segment_summary is None
        assert snap.retrieved_at == RETRIEVED_AT
        assert "audience_watch_ratio" in snap.metric_definitions
        assert "hook_retention" in snap.metric_definitions
        assert "timeline_event_retention" in snap.metric_definitions

        for ev_sum in snap.event_summaries:
            assert ev_sum.retention_status == "unavailable"
            assert ev_sum.point_count == 0
            assert ev_sum.start_watch_ratio is None
            assert ev_sum.end_watch_ratio is None
            assert ev_sum.mean_watch_ratio is None
            assert ev_sum.min_watch_ratio is None
            assert ev_sum.drop_off_ratio is None

    def test_points_store_retrieval_time_and_metric_definition(self) -> None:
        snap = rtl.map_retention_to_timeline(
            tenant_id=TENANT_A,
            external_video_id="vid_meta",
            video_duration_ms=FIXTURE_DURATION_MS,
            timeline_events=FIXTURE_EVENTS,
            format_spec=rtl.RetentionFormatSpec(format_key="short", hook_window_s=3.0),
            raw_retention_points=FIXTURE_POINTS[:3],
            retrieved_at=RETRIEVED_AT,
        )
        assert snap.retention_status == "available"
        assert len(snap.mapped_points) == 3
        for pt in snap.mapped_points:
            assert pt.retrieved_at == RETRIEVED_AT
            assert pt.metric_definition["name"] == "audience_watch_ratio"
            assert pt.metric_definition["source_metric"] == "audienceWatchRatio"
            assert pt.metric_definition["unit"] == "ratio"

    def test_naive_retrieved_at_is_rejected(self) -> None:
        with pytest.raises(rtl.RetentionTimelineValidationError, match="timezone-aware"):
            rtl.map_retention_to_timeline(
                tenant_id=TENANT_A,
                external_video_id="vid_naive",
                video_duration_ms=FIXTURE_DURATION_MS,
                timeline_events=FIXTURE_EVENTS,
                format_spec=rtl.RetentionFormatSpec(format_key="short", hook_window_s=3.0),
                raw_retention_points=FIXTURE_POINTS[:1],
                retrieved_at=datetime(2026, 12, 13, 18, 30, 0),
            )
