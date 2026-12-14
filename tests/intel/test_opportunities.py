"""Unit tests for VS-15-008 opportunity ranker (outlier, competition, seasonality, suitability, schema, isolation)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from video_studio.intel import cohort, topic_demand
from video_studio.intel.opportunities import (
    UNRANKED_NO_COMPARABLES,
    UNRANKED_NO_ENVELOPE,
    ComparableVideo,
    DemandPoint,
    EstimatedEffort,
    FormatCostEnvelope,
    OfflineOpportunityProvider,
    OpportunityCandidateInput,
    OpportunityConfidence,
    RankedOpportunityRecord,
    compute_competition,
    compute_production_suitability,
    delete_format_envelope,
    delete_opportunity_report,
    load_all_format_envelopes,
    load_format_envelope,
    load_opportunity_report,
    rank_opportunities,
    save_format_envelope,
    save_opportunity_report,
)

FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


def _envelope(fmt: str = "illustrated-explainer", **overrides) -> FormatCostEnvelope:
    base = {
        "format": fmt,
        "programmatic_min_usd": 5.0,
        "programmatic_max_usd": 25.0,
        "generative_min_usd": 40.0,
        "generative_max_usd": 120.0,
        "preferred_mode": "programmatic",
        "max_budget_usd": 100.0,
    }
    base.update(overrides)
    return FormatCostEnvelope(**base)


def _rising_series() -> list[DemandPoint]:
    vals = [30, 32, 35, 38, 42, 46, 52, 58, 65, 72, 82, 95]
    return [DemandPoint(date=f"2026-{i + 1:02d}-01", value=float(v)) for i, v in enumerate(vals)]


def _falling_series() -> list[DemandPoint]:
    vals = [95, 88, 82, 74, 66, 58, 50, 44, 38, 32, 26, 18]
    return [DemandPoint(date=f"2026-{i + 1:02d}-01", value=float(v)) for i, v in enumerate(vals)]


# ---------------------------------------------------------------------------
# Criterion 1: Outlier score = views / median(comparable views) + median + n
# ---------------------------------------------------------------------------


def test_outlier_score_matches_same_format_age_bucket_and_channel_scale_only():
    comparables = [
        # Exact match: illustrated-explainer, 7-30d, mid (100k-1M subs)
        ComparableVideo(
            video_id="m1", format="illustrated-explainer", views=40_000, age_days=10, channel_subscribers=200_000
        ),
        ComparableVideo(
            video_id="m2", format="illustrated-explainer", views=60_000, age_days=15, channel_subscribers=350_000
        ),
        ComparableVideo(
            video_id="m3", format="illustrated-explainer", views=80_000, age_days=25, channel_subscribers=500_000
        ),
        # Different format (must be excluded)
        ComparableVideo(
            video_id="wrong-fmt", format="short-form", views=5_000_000, age_days=14, channel_subscribers=250_000
        ),
        # Different age bucket: 90d+ (must be excluded)
        ComparableVideo(
            video_id="wrong-age",
            format="illustrated-explainer",
            views=9_000_000,
            age_days=120,
            channel_subscribers=250_000,
        ),
        # Different channel scale: large 2M subs (must be excluded)
        ComparableVideo(
            video_id="wrong-scale",
            format="illustrated-explainer",
            views=8_000_000,
            age_days=14,
            channel_subscribers=2_000_000,
        ),
        # Self video_id (must be excluded to avoid self-contamination)
        ComparableVideo(
            video_id="cand-1", format="illustrated-explainer", views=300_000, age_days=12, channel_subscribers=250_000
        ),
    ]

    candidate = OpportunityCandidateInput(
        candidate_id="cand-1",
        topic="How container ships navigate the Panama Canal locks",
        audience="Curious STEM and engineering viewers",
        original_angle="Animated mechanical cutaway showing water-volume physics per lock chamber",
        format="illustrated-explainer",
        views=300_000,
        age_days=12,
        channel_subscribers=250_000,
        production_mode="programmatic",
        estimated_programmatic_cost_usd=12.0,
        demand_series=_rising_series(),
    )

    report = rank_opportunities(
        [candidate],
        format_envelopes=[_envelope()],
        comparable_videos=comparables,
        now=FIXED_NOW,
    )
    assert len(report.ranked) == 1
    assert report.unranked == ()

    rec = report.ranked[0]
    assert rec.comparable_count == 3
    assert rec.comparable_median_views == 60_000.0
    assert rec.outlier_score == pytest.approx(5.0)
    assert rec.comparable_evidence_ids == ("m1", "m2", "m3")
    assert rec.age_bucket == "7-30d"
    assert rec.channel_scale == "mid"


def test_comparable_outlier_stats_no_matching_comparables_leaves_candidate_unranked():
    comparables = [
        ComparableVideo(
            video_id="other-scale", format="illustrated-explainer", views=50_000, age_days=14, channel_subscribers=5_000
        ),
    ]
    candidate = OpportunityCandidateInput(
        topic="Bridge cable tension explained",
        audience="Engineering enthusiasts",
        original_angle="Force-vector animation across suspension towers",
        format="illustrated-explainer",
        views=200_000,
        age_days=14,
        channel_subscribers=300_000,  # mid scale != nano
        demand_series=_rising_series(),
    )
    report = rank_opportunities(
        [candidate], format_envelopes=[_envelope()], comparable_videos=comparables, now=FIXED_NOW
    )
    assert report.ranked == ()
    assert len(report.unranked) == 1
    assert report.unranked[0].reason == UNRANKED_NO_COMPARABLES
    assert report.unranked[0].comparable_count == 0
    assert report.unranked[0].comparable_median_views is None
    assert report.unranked[0].outlier_score is None


def test_cohort_channel_scale_bucket_boundaries():
    assert cohort.channel_scale_bucket(0) == "nano"
    assert cohort.channel_scale_bucket(9_999) == "nano"
    assert cohort.channel_scale_bucket(10_000) == "micro"
    assert cohort.channel_scale_bucket(100_000) == "mid"
    assert cohort.channel_scale_bucket(1_000_000) == "large"
    with pytest.raises(ValueError, match="non-negative"):
        cohort.channel_scale_bucket(-1)


# ---------------------------------------------------------------------------
# Criterion 2: Competition & seasonality from stored inputs + deterministic offline provider
# ---------------------------------------------------------------------------


def test_competition_and_seasonality_computed_from_stored_inputs():
    low_comp = compute_competition(competing_video_count=5, demand_level=80.0)
    high_comp = compute_competition(competing_video_count=200, demand_level=80.0)
    assert low_comp["competition_score"] < high_comp["competition_score"]
    assert 0.0 <= low_comp["competition_score"] <= 1.0
    assert 0.0 <= high_comp["competition_score"] <= 1.0

    rising = topic_demand.seasonality_metrics({"series": [p.model_dump() for p in _rising_series()]})
    falling = topic_demand.seasonality_metrics({"series": [p.model_dump() for p in _falling_series()]})
    assert rising["seasonality_index"] > 1.0
    assert falling["seasonality_index"] < 1.0
    assert rising["seasonality_score"] > falling["seasonality_score"]
    assert rising["buckets"] == 12


def test_offline_provider_identical_output_for_identical_input_hashes():
    candidates = [
        OpportunityCandidateInput(
            topic="Deep sea hydrothermal vents",
            audience="Science explainers audience",
            original_angle="Thermal plume fluid dynamics diagram",
            format="illustrated-explainer",
            views=420_000,
            age_days=14,
            channel_subscribers=150_000,
            production_mode="programmatic",
            estimated_programmatic_cost_usd=10.0,
        ),
        OpportunityCandidateInput(
            topic="How submarine sonar works",
            audience="Science explainers audience",
            original_angle="Acoustic wave refraction across thermoclines",
            format="illustrated-explainer",
            views=190_000,
            age_days=14,
            channel_subscribers=150_000,
            production_mode="hybrid",
            estimated_programmatic_cost_usd=15.0,
            estimated_generative_cost_usd=45.0,
        ),
    ]
    env = _envelope()

    report_a = rank_opportunities(
        candidates,
        format_envelopes=[env],
        provider=OfflineOpportunityProvider(),
        now=FIXED_NOW,
    )
    report_b = rank_opportunities(
        candidates,
        format_envelopes=[env],
        provider=OfflineOpportunityProvider(),
        now=FIXED_NOW,
    )

    assert report_a.input_hash == report_b.input_hash
    assert report_a.model_dump() == report_b.model_dump()
    assert len(report_a.ranked) == 2

    # Changing an input changes the input hash and yields distinct provider series/output.
    altered = [
        candidates[0].model_copy(update={"topic": "Orbital mechanics of Lagrange points"}),
        candidates[1],
    ]
    report_c = rank_opportunities(
        altered,
        format_envelopes=[env],
        provider=OfflineOpportunityProvider(),
        now=FIXED_NOW,
    )
    assert report_c.input_hash != report_a.input_hash
    assert report_c.ranked[0].input_hash != report_a.ranked[0].input_hash


# ---------------------------------------------------------------------------
# Criterion 3: Production suitability & unranked when format declares no envelope
# ---------------------------------------------------------------------------


def test_production_suitability_and_missing_envelope_left_unranked_not_defaulted():
    comparables = [
        ComparableVideo(
            video_id="c1", format="illustrated-explainer", views=50_000, age_days=14, channel_subscribers=120_000
        ),
        ComparableVideo(
            video_id="c2", format="illustrated-explainer", views=60_000, age_days=14, channel_subscribers=140_000
        ),
        ComparableVideo(
            video_id="u1", format="undeclared-format", views=50_000, age_days=14, channel_subscribers=120_000
        ),
        ComparableVideo(
            video_id="u2", format="undeclared-format", views=60_000, age_days=14, channel_subscribers=140_000
        ),
    ]
    within_env = OpportunityCandidateInput(
        topic="Programmatic physics explainer",
        audience="STEM learners",
        original_angle="Deterministic vector simulation",
        format="illustrated-explainer",
        views=220_000,
        age_days=14,
        channel_subscribers=130_000,
        production_mode="programmatic",
        estimated_programmatic_cost_usd=10.0,
        demand_series=_rising_series(),
    )
    over_env = OpportunityCandidateInput(
        topic="Expensive generative physics explainer",
        audience="STEM learners",
        original_angle="Full generative 3D shots",
        format="illustrated-explainer",
        views=220_000,
        age_days=14,
        channel_subscribers=130_000,
        production_mode="generative",
        estimated_generative_cost_usd=260.0,
        demand_series=_rising_series(),
    )
    no_env = OpportunityCandidateInput(
        topic="Candidate in format without declared envelope",
        audience="STEM learners",
        original_angle="Even with huge views, must NOT be defaulted",
        format="undeclared-format",
        views=2_000_000,
        age_days=14,
        channel_subscribers=130_000,
        production_mode="programmatic",
        estimated_programmatic_cost_usd=5.0,
        demand_series=_rising_series(),
    )

    suit_none, eff_none = compute_production_suitability(no_env, None)
    assert suit_none is None and eff_none is None

    report = rank_opportunities(
        [no_env, over_env, within_env],
        format_envelopes=[_envelope("illustrated-explainer")],
        comparable_videos=comparables,
        now=FIXED_NOW,
    )

    # Only the two candidates whose format declares an envelope are ranked.
    assert [r.topic for r in report.ranked] == [
        "Programmatic physics explainer",
        "Expensive generative physics explainer",
    ]
    assert report.ranked[0].production_suitability_score > report.ranked[1].production_suitability_score
    assert report.ranked[0].overall_score > report.ranked[1].overall_score

    # Candidate without declared envelope is left unranked (NEVER defaulted), while keeping outlier diagnostics.
    assert len(report.unranked) == 1
    u = report.unranked[0]
    assert u.topic == "Candidate in format without declared envelope"
    assert u.reason == UNRANKED_NO_ENVELOPE
    assert u.production_suitability_score is None
    assert u.comparable_count == 2
    assert u.comparable_median_views == 55_000.0
    assert u.outlier_score == pytest.approx(2_000_000 / 55_000, rel=1e-3)


def test_format_cost_envelope_rejects_inverted_bounds():
    with pytest.raises(ValidationError, match="programmatic_max_usd"):
        FormatCostEnvelope(
            format="bad-fmt",
            programmatic_min_usd=50.0,
            programmatic_max_usd=10.0,
            generative_min_usd=20.0,
            generative_max_usd=40.0,
        )
    with pytest.raises(ValidationError, match="generative_max_usd"):
        FormatCostEnvelope(
            format="bad-fmt",
            programmatic_min_usd=5.0,
            programmatic_max_usd=10.0,
            generative_min_usd=80.0,
            generative_max_usd=40.0,
        )


# ---------------------------------------------------------------------------
# Criterion 4: RankedOpportunityRecord strict schema validation (+ and -)
# ---------------------------------------------------------------------------


def _valid_ranked_record_dict() -> dict:
    return {
        "rank": 1,
        "overall_score": 82.5,
        "topic": "How fiber optic submarine cables are repaired",
        "audience": "Infrastructure and engineering enthusiasts",
        "original_angle": "Step-by-step grapnel recovery diagram from seabed to splice ship",
        "comparable_evidence_ids": ("vid-001", "vid-002", "vid-003"),
        "estimated_effort": EstimatedEffort(
            production_mode="programmatic",
            effort_tier="low",
            estimated_programmatic_cost_usd=12.0,
            estimated_generative_cost_usd=0.0,
            estimated_total_cost_usd=12.0,
            estimated_hours=3.5,
            summary="programmatic (low effort): prog=$12.00",
        ),
        "format": "illustrated-explainer",
        "confidence": OpportunityConfidence(
            score=0.68,
            level="medium",
            basis=(
                "n=3 comparable videos (format=illustrated-explainer, age_bucket=7-30d, "
                "channel_scale=mid); demand_buckets=12"
            ),
        ),
        "rationale": "Strong 5.0x outlier with low competition and rising demand inside programmatic cost envelope.",
        "outlier_score": 5.0,
        "comparable_median_views": 60_000.0,
        "comparable_count": 3,
        "age_bucket": "7-30d",
        "channel_scale": "mid",
        "competition_score": 0.12,
        "competing_video_count": 3,
        "demand_level": 75.0,
        "seasonality_score": 0.78,
        "seasonality_index": 1.35,
        "production_suitability_score": 0.88,
        "input_hash": "a" * 64,
    }


def test_ranked_opportunity_record_schema_positive():
    record = RankedOpportunityRecord.model_validate(_valid_ranked_record_dict())
    assert record.topic == "How fiber optic submarine cables are repaired"
    assert record.audience == "Infrastructure and engineering enthusiasts"
    assert record.original_angle.startswith("Step-by-step")
    assert record.comparable_evidence_ids == ("vid-001", "vid-002", "vid-003")
    assert record.estimated_effort.effort_tier == "low"
    assert record.format == "illustrated-explainer"
    assert record.confidence.basis.startswith("n=3")
    assert "5.0x" in record.rationale


@pytest.mark.parametrize(
    "missing_field",
    [
        "topic",
        "audience",
        "original_angle",
        "comparable_evidence_ids",
        "estimated_effort",
        "format",
        "confidence",
        "rationale",
        "outlier_score",
        "comparable_median_views",
        "comparable_count",
        "competition_score",
        "seasonality_score",
        "production_suitability_score",
    ],
)
def test_ranked_opportunity_record_missing_any_required_field_fails_validation(missing_field):
    data = _valid_ranked_record_dict()
    del data[missing_field]
    with pytest.raises(ValidationError):
        RankedOpportunityRecord.model_validate(data)


def test_ranked_opportunity_record_rejects_empty_fields_and_missing_confidence_basis():
    # Empty comparable_evidence_ids
    data = _valid_ranked_record_dict()
    data["comparable_evidence_ids"] = ()
    with pytest.raises(ValidationError):
        RankedOpportunityRecord.model_validate(data)

    # Missing confidence.basis
    data = _valid_ranked_record_dict()
    data["confidence"] = {"score": 0.7, "level": "high"}
    with pytest.raises(ValidationError):
        RankedOpportunityRecord.model_validate(data)

    # Blank confidence.basis
    data = _valid_ranked_record_dict()
    data["confidence"] = {"score": 0.7, "level": "high", "basis": "   "}
    with pytest.raises(ValidationError):
        RankedOpportunityRecord.model_validate(data)

    # Blank rationale / audience / topic / original_angle
    for field_name in ("topic", "audience", "original_angle", "format", "rationale"):
        bad = _valid_ranked_record_dict()
        bad[field_name] = "   "
        with pytest.raises(ValidationError):
            RankedOpportunityRecord.model_validate(bad)

    # Extra unknown field forbidden
    extra = _valid_ranked_record_dict()
    extra["unexpected"] = "boom"
    with pytest.raises(ValidationError):
        RankedOpportunityRecord.model_validate(extra)


# ---------------------------------------------------------------------------
# Criterion 5: Unit-level tenant storage isolation
# ---------------------------------------------------------------------------


def test_tenant_storage_isolation_for_envelopes_and_reports(tmp_path):
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    env = _envelope("illustrated-explainer")
    save_format_envelope(tmp_path, tenant_a, env)

    assert load_format_envelope(tmp_path, tenant_a, "illustrated-explainer") is not None
    assert load_format_envelope(tmp_path, tenant_b, "illustrated-explainer") is None
    assert list(load_all_format_envelopes(tmp_path, tenant_a)) == ["illustrated-explainer"]
    assert load_all_format_envelopes(tmp_path, tenant_b) == {}
    assert delete_format_envelope(tmp_path, tenant_b, "illustrated-explainer") is False
    assert delete_format_envelope(tmp_path, tenant_a, "illustrated-explainer") is True

    report_id = uuid.uuid4()
    report = rank_opportunities(
        [
            OpportunityCandidateInput(
                topic="Subsea cables",
                audience="Engineers",
                original_angle="Cross-section animation",
                format="illustrated-explainer",
                views=100_000,
                age_days=14,
                channel_subscribers=150_000,
            )
        ],
        format_envelopes=[env],
        provider=OfflineOpportunityProvider(),
        now=FIXED_NOW,
    ).model_copy(update={"id": report_id, "created_at": FIXED_NOW})
    save_opportunity_report(tmp_path, tenant_a, str(report_id), report)

    assert load_opportunity_report(tmp_path, tenant_a, str(report_id)) is not None
    assert load_opportunity_report(tmp_path, tenant_b, str(report_id)) is None
    assert delete_opportunity_report(tmp_path, tenant_b, str(report_id)) is False
    assert delete_opportunity_report(tmp_path, tenant_a, str(report_id)) is True
