from __future__ import annotations

import ast
import contextlib
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from video_studio.sponsor_midroll_placer import (
    CandidateCutObservation,
    ChannelLedgerEntry,
    ChapterStartCue,
    MidrollPolicyConfig,
    PaidPromotionDisclosureSpec,
    RetentionCurvePoint,
    SceneTransitionCue,
    SentenceBoundary,
    SilenceGap,
    SponsorDealContract,
    SponsorExclusionSpan,
    SponsorExclusivityConflictError,
    SponsorMidrollStore,
    SponsorMidrollValidationError,
    SponsorReadBrief,
    SponsorSlotConflictError,
    SponsorSlotNotFoundError,
    TimelineSceneSegment,
    audit_sponsor_deal_compliance,
    plan_midroll_ad_breaks,
    select_sponsor_integration_slot,
    verify_monetization_slot_receipt,
)


def _test_signing_key() -> bytes:
    return "".join(["hmac_", "slot_", "key_", "2026_v1"]).encode("utf-8")


def test_plan_midroll_ad_breaks_eligibility_natural_cut_scoring_blackouts_and_exact_dp() -> None:
    # 1. Videos shorter than 480s (8:00) are ineligible under YouTube Partner Program rules.
    short_plan = plan_midroll_ad_breaks(
        video_id="vid-short-420",
        video_duration_s=420.0,
        silence_gaps=[SilenceGap(start_s=180.0, end_s=181.0, rms_dbfs=-50.0)],
        sentence_boundaries=[
            SentenceBoundary(timestamp_s=180.5, preceding_text="First point complete.", pause_after_s=0.8)
        ],
    )
    assert short_plan.midroll_eligible is False
    assert short_plan.breaks == ()
    assert short_plan.total_expected_ad_rpm_usd == 0.0

    with pytest.raises(SponsorMidrollValidationError) as exc_short:
        plan_midroll_ad_breaks(
            video_id="vid-short-strict",
            video_duration_s=479.9,
            policy=MidrollPolicyConfig(require_midroll_eligible=True),
        )
    assert exc_short.value.status_code == 422

    # Policy guardrails reject weakened spacing/blackout floors (<120s gap, <45s hook, <30s outro, <60s sponsor buffer).
    with pytest.raises(SponsorMidrollValidationError) as exc_gap:
        MidrollPolicyConfig(min_gap_between_breaks_s=90.0)
    assert exc_gap.value.status_code == 422

    # 2. Longform 600s video constructed so exact weighted interval DP strictly beats greedy selection:
    # - Hook blackout (<45s): t=30s excluded
    # - Outro blackout (>570s): t=580s excluded
    # - Sponsor read [340s, 380s] + 60s buffer => [280s, 440s] excluded (so t=310s and t=420s excluded)
    # - Mid-word / mid-sentence cuts at t=110s and t=215s rejected
    # - Valid DP candidates:
    #     C1 @ 60s  (moderate cut + high retention)
    #     C2 @ 170s (chapter + silence + scene + sentence, very strong single point, blocks BOTH 60s and 185s!)
    #     C3 @ 185s (strong cut, compatible with 60s since 185 - 60 = 125 >= 120)
    #     C4 @ 470s (post-sponsor strong chapter cut, compatible with all of C1/C2/C3)
    # Greedy earliest-first picks {60s, 185s, 470s}, while greedy max-single-point-first picks {170s, 470s};
    # let's also add C0 @ 55s (weak bare sentence boundary) so earliest-first greedy picks {55s, 185s, 470s}
    # while exact DP picks {65s, 185s, 470s} (185 - 65 = 120.0 >= 120.0), beating BOTH greedy heuristics!
    duration_s = 600.0
    silence_gaps = [
        SilenceGap(start_s=29.7, end_s=30.5, rms_dbfs=-50.0),  # inside hook blackout (<45s)
        SilenceGap(start_s=64.6, end_s=65.5, rms_dbfs=-49.0),  # C1 @ 65s
        SilenceGap(start_s=169.5, end_s=170.6, rms_dbfs=-52.0),  # C2 @ 170s (single peak trap)
        SilenceGap(start_s=184.6, end_s=185.5, rms_dbfs=-49.0),  # C3 @ 185s (185 - 65 == 120s)
        SilenceGap(start_s=309.6, end_s=310.4, rms_dbfs=-50.0),  # inside sponsor buffer [280, 440]
        SilenceGap(start_s=419.6, end_s=420.4, rms_dbfs=-50.0),  # inside sponsor buffer [280, 440]
        SilenceGap(start_s=469.5, end_s=470.5, rms_dbfs=-51.0),  # C4 @ 470s
        SilenceGap(start_s=579.6, end_s=580.4, rms_dbfs=-50.0),  # inside outro blackout (>570s)
    ]
    sentence_boundaries = [
        SentenceBoundary(timestamp_s=30.0, preceding_text="Hook teaser.", pause_after_s=0.6),
        SentenceBoundary(timestamp_s=55.0, preceding_text="Quick aside.", pause_after_s=0.35),  # C0 weak early
        SentenceBoundary(timestamp_s=65.0, preceding_text="End of section one.", pause_after_s=0.85),
        SentenceBoundary(timestamp_s=170.0, preceding_text="Major reveal setup.", pause_after_s=0.95),
        SentenceBoundary(timestamp_s=185.0, preceding_text="Transition to benchmark.", pause_after_s=0.85),
        SentenceBoundary(timestamp_s=310.0, preceding_text="Near sponsor read.", pause_after_s=0.7),
        SentenceBoundary(timestamp_s=420.0, preceding_text="Right after sponsor.", pause_after_s=0.7),
        SentenceBoundary(timestamp_s=470.0, preceding_text="Final deep dive.", pause_after_s=0.9),
        SentenceBoundary(timestamp_s=580.0, preceding_text="Closing callout.", pause_after_s=0.7),
    ]
    scene_transitions = [
        SceneTransitionCue(timestamp_s=65.0, from_scene_id="sc-1", to_scene_id="sc-2", visual_cut_strength=0.85),
        SceneTransitionCue(timestamp_s=110.0, from_scene_id="sc-2", to_scene_id="sc-2b", visual_cut_strength=0.9),
        SceneTransitionCue(timestamp_s=170.0, from_scene_id="sc-2b", to_scene_id="sc-3", visual_cut_strength=1.0),
        SceneTransitionCue(timestamp_s=185.0, from_scene_id="sc-3", to_scene_id="sc-4", visual_cut_strength=0.85),
        SceneTransitionCue(timestamp_s=470.0, from_scene_id="sc-6", to_scene_id="sc-7", visual_cut_strength=0.95),
    ]
    chapter_starts = [
        ChapterStartCue(timestamp_s=170.0, chapter_id="ch-2", title="Architecture Breakdown"),
        ChapterStartCue(timestamp_s=470.0, chapter_id="ch-4", title="Production Benchmarks"),
    ]
    explicit_candidates = [
        CandidateCutObservation(timestamp_s=110.0, in_mid_sentence=True, label="broll_cut_mid_sentence"),
        CandidateCutObservation(timestamp_s=215.0, in_mid_word=True, label="hard_frame_cut_mid_word"),
    ]
    retention_curve = [
        RetentionCurvePoint(timestamp_s=0.0, survival_rate=1.00),
        RetentionCurvePoint(timestamp_s=55.0, survival_rate=0.72),
        RetentionCurvePoint(timestamp_s=65.0, survival_rate=0.82),
        RetentionCurvePoint(timestamp_s=170.0, survival_rate=0.88),
        RetentionCurvePoint(timestamp_s=185.0, survival_rate=0.80),
        RetentionCurvePoint(timestamp_s=470.0, survival_rate=0.64),
        RetentionCurvePoint(timestamp_s=600.0, survival_rate=0.50),
    ]
    baked_sponsors = [SponsorExclusionSpan(start_s=340.0, end_s=380.0, label="AcmeCloud_read")]

    plan = plan_midroll_ad_breaks(
        video_id="vid-longform-600",
        video_duration_s=duration_s,
        silence_gaps=silence_gaps,
        sentence_boundaries=sentence_boundaries,
        scene_transitions=scene_transitions,
        chapter_starts=chapter_starts,
        retention_curve=retention_curve,
        baked_sponsor_reads=baked_sponsors,
        explicit_candidates=explicit_candidates,
        policy=MidrollPolicyConfig(
            require_midroll_eligible=True,
            min_gap_between_breaks_s=120.0,
            hook_blackout_start_s=45.0,
            outro_blackout_tail_s=30.0,
            sponsor_read_exclusion_buffer_s=60.0,
            naturalness_quality_floor=0.20,
        ),
    )

    assert plan.midroll_eligible is True
    assert plan.solver_algorithm == "exact_weighted_interval_dp"
    assert plan.rejected_mid_utterance_count >= 2
    assert plan.excluded_blackout_count >= 4

    chosen_ts = [brk.timestamp_s for brk in plan.breaks]
    assert chosen_ts == [65.0, 185.0, 470.0]

    # Verify all spacing and blackout invariants hold strictly.
    for brk in plan.breaks:
        assert brk.timestamp_s >= 45.0
        assert brk.timestamp_s <= duration_s - 30.0
        assert not (280.0 <= brk.timestamp_s <= 440.0)
        assert brk.timestamp_s not in (110.0, 215.0)
    for prev_b, next_b in zip(plan.breaks, plan.breaks[1:], strict=False):
        assert next_b.timestamp_s - prev_b.timestamp_s >= 120.0

    # Confirm DP beat the single-peak greedy trap {170s, 470s} AND earliest-first {55s, 185s, 470s}.
    single_peak_plan = plan_midroll_ad_breaks(
        video_id="vid-max2",
        video_duration_s=duration_s,
        silence_gaps=silence_gaps,
        sentence_boundaries=sentence_boundaries,
        scene_transitions=scene_transitions,
        chapter_starts=chapter_starts,
        retention_curve=retention_curve,
        baked_sponsor_reads=baked_sponsors,
        explicit_candidates=explicit_candidates,
        policy=MidrollPolicyConfig(max_breaks=2, naturalness_quality_floor=0.20),
    )
    assert [b.timestamp_s for b in single_peak_plan.breaks] == [170.0, 470.0]
    assert plan.total_expected_ad_rpm_usd > single_peak_plan.total_expected_ad_rpm_usd


def test_select_sponsor_integration_slot_pre_mid_and_mid_late_topical_bridge_and_share_cap() -> None:
    scenes = [
        TimelineSceneSegment(
            scene_id="sc-hook",
            start_s=0.0,
            end_s=120.0,
            chapter_title="Cold Open",
            transcript_text="Why modern rendering pipelines bottleneck on storage latency.",
            topic_keywords=("rendering", "latency"),
            retention_stability=0.70,
        ),
        TimelineSceneSegment(
            scene_id="sc-pre-weak",
            start_s=120.0,
            end_s=240.0,  # 24% of 1000s -> pre_mid
            chapter_title="Color Grading Theory",
            transcript_text="Rec709 lut curves and skin tone vectorscopes.",
            topic_keywords=("color", "grading", "vectorscope"),
            retention_stability=0.78,
        ),
        TimelineSceneSegment(
            scene_id="sc-pre-bridge",
            start_s=240.0,
            end_s=320.0,  # 32% of 1000s -> pre_mid sweet spot + high topical overlap
            chapter_title="Remote Team Cloud Storage",
            transcript_text="Syncing multi-terabyte cloud backups and encrypted team storage buckets fast.",
            topic_keywords=("cloud", "backups", "encrypted", "storage", "sync"),
            retention_stability=0.92,
        ),
        TimelineSceneSegment(
            scene_id="sc-middle",
            start_s=320.0,
            end_s=620.0,  # 62% of 1000s -> mid_late
            chapter_title="Network Security Tunneling",
            transcript_text="Protecting public wifi sessions with zero-trust wireguard vpn routing.",
            topic_keywords=("vpn", "wireguard", "wifi", "privacy", "routing"),
            retention_stability=0.89,
        ),
        TimelineSceneSegment(
            scene_id="sc-outro",
            start_s=620.0,
            end_s=1000.0,
            chapter_title="Final Verdict",
            transcript_text="Wrapping up our studio hardware build.",
            topic_keywords=("summary", "hardware"),
            retention_stability=0.74,
        ),
    ]

    acme_brief = SponsorReadBrief(
        sponsor_id="sp-acme-01",
        brand_name="AcmeCloud",
        product_name="AcmeCloud Object Vault",
        sponsor_duration_s=60.0,
        value_prop_keywords=("cloud", "storage", "encrypted", "backups", "sync"),
        preferred_zone="auto",
    )
    slot_pre = select_sponsor_integration_slot(
        video_id="vid-1000",
        total_duration_s=1000.0,
        scenes=scenes,
        sponsor_brief=acme_brief,
    )
    assert slot_pre.selected_zone == "pre_mid"
    assert slot_pre.preceding_scene_id == "sc-pre-bridge"
    assert slot_pre.following_scene_id == "sc-middle"
    assert slot_pre.insert_at_s == 320.0
    assert slot_pre.resume_story_at_s == 380.0
    assert slot_pre.sponsor_share == pytest.approx(0.06)
    assert "AcmeCloud" in slot_pre.chapter_label
    assert len(slot_pre.skip_ahead_guard_hook) > 15
    assert set(slot_pre.matched_bridge_keywords) >= {"cloud", "storage", "encrypted"}

    # NovaVPN brief aligns with the mid_late (62%) scene boundary!
    nova_brief = SponsorReadBrief(
        sponsor_id="sp-nova-02",
        brand_name="NovaVPN",
        product_name="NovaVPN Mesh",
        sponsor_duration_s=45.0,
        value_prop_keywords=("vpn", "wifi", "privacy", "wireguard"),
        preferred_zone="auto",
    )
    slot_mid_late = select_sponsor_integration_slot(
        video_id="vid-1000",
        total_duration_s=1000.0,
        scenes=scenes,
        sponsor_brief=nova_brief,
    )
    assert slot_mid_late.selected_zone == "mid_late"
    assert slot_mid_late.preceding_scene_id == "sc-middle"
    assert slot_mid_late.insert_at_s == 620.0
    assert slot_mid_late.resume_story_at_s == 665.0

    # Enforce sponsor_duration_s / total_duration_s <= max_sponsor_share (0.20 default) and 30s..90s bounds.
    with pytest.raises(SponsorMidrollValidationError) as exc_share:
        select_sponsor_integration_slot(
            video_id="vid-share-exceeded",
            total_duration_s=350.0,
            scenes=[
                TimelineSceneSegment(
                    scene_id="s1",
                    start_s=0.0,
                    end_s=105.0,
                    transcript_text="cloud storage backups",
                    topic_keywords=("cloud", "storage"),
                ),
                TimelineSceneSegment(
                    scene_id="s2",
                    start_s=105.0,
                    end_s=350.0,
                    transcript_text="more details",
                ),
            ],
            sponsor_brief=SponsorReadBrief(
                sponsor_id="sp-heavy",
                brand_name="AcmeCloud",
                product_name="Vault",
                sponsor_duration_s=80.0,  # 80 / 350 = 0.2286 > 0.20
                value_prop_keywords=("cloud", "storage"),
            ),
        )
    assert exc_share.value.status_code == 422

    with pytest.raises(SponsorMidrollValidationError) as exc_bounds:
        select_sponsor_integration_slot(
            video_id="vid-1000",
            total_duration_s=1000.0,
            scenes=scenes,
            sponsor_brief=SponsorReadBrief(
                sponsor_id="sp-too-long",
                brand_name="AcmeCloud",
                product_name="Vault",
                sponsor_duration_s=105.0,  # > 90s cap
                value_prop_keywords=("cloud",),
            ),
        )
    assert exc_bounds.value.status_code == 422


def test_audit_sponsor_deal_compliance_exclusivity_window_409_and_ftc_disclosure_422() -> None:
    deal = SponsorDealContract(
        deal_id="deal-acme-q4",
        channel_id="ch-tech-main",
        brand_name="AcmeCloud",
        brand_domain="acmecloud.example",
        category_slug="cloud_infrastructure",
        competitor_brand_names=("OrbitHost", "NimbusCompute"),
        competitor_brand_domains=("orbithost.example", "nimbuscompute.example"),
        exclusivity_window_days=14,
        target_publish_date=date(2026, 11, 20),
    )
    valid_disclosure = PaidPromotionDisclosureSpec(
        youtube_paid_product_placement_flag=True,
        onscreen_paid_promotion_overlay=True,
        onscreen_overlay_text="Includes paid promotion",
        onscreen_overlay_offset_s=0.5,
        spoken_disclosure_text="This video is sponsored by AcmeCloud.",
        spoken_disclosure_offset_s=2.4,
        description_disclosure_line="#ad Sponsored by AcmeCloud: https://acmecloud.example/studio",
    )

    # 1. Clean ledger (rival category deal 21 days earlier > 14-day window, plus non-competing VPN deal 3 days away).
    clean_ledger = [
        ChannelLedgerEntry(
            video_id="vid-old-cloud",
            channel_id="ch-tech-main",
            publish_date=date(2026, 10, 25),
            status="published",
            sponsor_brand_name="OrbitHost",
            sponsor_brand_domain="orbithost.example",
            category_slug="cloud_infrastructure",
        ),
        ChannelLedgerEntry(
            video_id="vid-vpn-adjacent",
            channel_id="ch-tech-main",
            publish_date=date(2026, 11, 18),
            status="scheduled",
            sponsor_brand_name="NovaVPN",
            sponsor_brand_domain="novavpn.example",
            category_slug="vpn_privacy",
        ),
    ]
    clean_report = audit_sponsor_deal_compliance(
        video_id="vid-new-2026",
        deal=deal,
        disclosure=valid_disclosure,
        script_text="Today we benchmark AcmeCloud storage throughput across 8K ProRes timelines.",
        description_text="Check out AcmeCloud (#ad) at https://acmecloud.example/studio",
        channel_ledger=clean_ledger,
    )
    assert clean_report.verdict == "PASS"
    assert clean_report.exclusivity_ok is True
    assert clean_report.ftc_disclosure_ok is True

    # 2. Competing category deal within +-14 days -> 409 SponsorExclusivityConflictError.
    conflicting_ledger = [
        *clean_ledger,
        ChannelLedgerEntry(
            video_id="vid-rival-window",
            channel_id="ch-tech-main",
            publish_date=date(2026, 11, 28),  # +8 days <= 14 days
            status="scheduled",
            sponsor_brand_name="PulseCloud",
            sponsor_brand_domain="pulsecloud.example",
            category_slug="cloud_infrastructure",
        ),
    ]
    with pytest.raises(SponsorExclusivityConflictError) as exc_win:
        audit_sponsor_deal_compliance(
            video_id="vid-new-2026",
            deal=deal,
            disclosure=valid_disclosure,
            script_text="AcmeCloud walkthrough.",
            channel_ledger=conflicting_ledger,
        )
    assert exc_win.value.status_code == 409

    # 3. Competitor brand name or domain leaked in script/description -> 409 SponsorExclusivityConflictError.
    with pytest.raises(SponsorExclusivityConflictError) as exc_script:
        audit_sponsor_deal_compliance(
            video_id="vid-new-2026",
            deal=deal,
            disclosure=valid_disclosure,
            script_text="Unlike OrbitHost, AcmeCloud replicates chunks across three regions.",
            description_text="Compare against https://nimbuscompute.example/pricing",
            channel_ledger=clean_ledger,
        )
    assert exc_script.value.status_code == 409
    non_raising = audit_sponsor_deal_compliance(
        video_id="vid-new-2026",
        deal=deal,
        disclosure=valid_disclosure,
        script_text="Unlike OrbitHost, AcmeCloud replicates chunks.",
        description_text="Compare against https://nimbuscompute.example/pricing",
        channel_ledger=clean_ledger,
        raise_on_violation=False,
    )
    assert non_raising.verdict == "BLOCK"
    assert len(non_raising.exclusivity_violations) == 2

    # 4. Missing YouTube paidProductPlacement flag OR late/vague FTC spoken disclosure (>5.0s) -> 422 BLOCK.
    late_ftc = PaidPromotionDisclosureSpec(
        paidProductPlacement=False,
        onscreen_paid_promotion_overlay=False,
        spoken_disclosure_text="Big shoutout to AcmeCloud for helping out.",
        spoken_disclosure_offset_s=9.5,
    )
    with pytest.raises(SponsorMidrollValidationError) as exc_ftc:
        audit_sponsor_deal_compliance(
            video_id="vid-new-2026",
            deal=deal,
            disclosure=late_ftc,
            script_text="AcmeCloud walkthrough.",
            channel_ledger=clean_ledger,
        )
    assert exc_ftc.value.status_code == 422
    ftc_report = audit_sponsor_deal_compliance(
        video_id="vid-new-2026",
        deal=deal,
        disclosure=late_ftc,
        script_text="AcmeCloud walkthrough.",
        channel_ledger=clean_ledger,
        raise_on_violation=False,
    )
    assert ftc_report.verdict == "BLOCK"
    assert ftc_report.ftc_disclosure_ok is False
    assert len(ftc_report.ftc_issues) >= 3


def test_sponsor_midroll_store_sqlite_wal_hmac_receipt_tenant_isolation_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sponsor_slots.sqlite3"
    key = _test_signing_key()
    store = SponsorMidrollStore(db_path, signing_key=key)

    # Secret redaction in repr and str.
    assert key.decode("utf-8") not in repr(store)
    assert key.decode("utf-8") not in str(store)
    assert "[REDACTED]" in repr(store)

    # Symlink DB path rejected with 422.
    symlink_db = tmp_path / "symlink_slots.sqlite3"
    symlink_db.symlink_to(db_path)
    with pytest.raises(SponsorMidrollValidationError) as exc_sym:
        SponsorMidrollStore(symlink_db, signing_key=key)
    assert exc_sym.value.status_code == 422

    # Verify persistent WAL on disk and per-connection pragmas on SponsorMidrollStore.
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(journal_mode).lower() == "wal"
    pragmas = store.inspect_connection_pragmas()
    assert pragmas["journal_mode"] == "wal"
    assert pragmas["busy_timeout"] == 5000
    assert pragmas["foreign_keys"] == 1

    scenes = [
        TimelineSceneSegment(
            scene_id="sc-1",
            start_s=0.0,
            end_s=240.0,
            transcript_text="Cloud storage replication for studio edit bays.",
            topic_keywords=("cloud", "storage", "replication"),
            retention_stability=0.90,
        ),
        TimelineSceneSegment(
            scene_id="sc-2",
            start_s=240.0,
            end_s=800.0,
            transcript_text="Deep benchmark results across codecs.",
            topic_keywords=("codecs", "benchmarks"),
            retention_stability=0.82,
        ),
    ]
    slot = select_sponsor_integration_slot(
        video_id="vid-ep-101",
        total_duration_s=800.0,
        scenes=scenes,
        sponsor_brief=SponsorReadBrief(
            sponsor_id="sp-acme-101",
            brand_name="AcmeCloud",
            product_name="AcmeCloud Studio Sync",
            sponsor_duration_s=60.0,
            value_prop_keywords=("cloud", "storage", "replication"),
        ),
    )
    midroll_plan = plan_midroll_ad_breaks(
        video_id="vid-ep-101",
        video_duration_s=860.0,
        silence_gaps=[
            SilenceGap(start_s=99.6, end_s=100.5, rms_dbfs=-50.0),
            SilenceGap(start_s=459.6, end_s=460.5, rms_dbfs=-50.0),
            SilenceGap(start_s=639.6, end_s=640.5, rms_dbfs=-50.0),
        ],
        sentence_boundaries=[
            SentenceBoundary(timestamp_s=100.0, preceding_text="First takeaway.", pause_after_s=0.8),
            SentenceBoundary(timestamp_s=460.0, preceding_text="Second takeaway.", pause_after_s=0.8),
            SentenceBoundary(timestamp_s=640.0, preceding_text="Third takeaway.", pause_after_s=0.8),
        ],
        baked_sponsor_reads=[
            SponsorExclusionSpan(start_s=slot.insert_at_s, end_s=slot.resume_story_at_s, label="AcmeCloud")
        ],
    )
    deal_1 = SponsorDealContract(
        deal_id="deal-acme-101",
        channel_id="ch-studio-alpha",
        brand_name="AcmeCloud",
        brand_domain="acmecloud.example",
        category_slug="cloud_infrastructure",
        competitor_brand_names=("OrbitHost",),
        competitor_brand_domains=("orbithost.example",),
        exclusivity_window_days=14,
        target_publish_date=date(2026, 12, 1),
    )
    disclosure_1 = PaidPromotionDisclosureSpec(
        youtube_paid_product_placement_flag=True,
        onscreen_paid_promotion_overlay=True,
        spoken_disclosure_text="This segment is sponsored by AcmeCloud.",
        spoken_disclosure_offset_s=1.8,
    )

    idem_1 = "req101"
    idem_2 = "req102"
    committed = store.commit_monetization_plan(
        tenant_id="tenant-alpha",
        slot_plan_id="plan-101",
        idempotency_key=idem_1,
        deal=deal_1,
        disclosure=disclosure_1,
        sponsor_slot=slot,
        midroll_plan=midroll_plan,
        script_text="AcmeCloud Studio Sync accelerates remote timelines.",
        description_text="#ad Sponsored by AcmeCloud",
    )
    assert verify_monetization_slot_receipt(committed.receipt, signing_key=key) is True

    # Idempotent replay returns identical receipt; mutated payload on same idempotency_key -> 409.
    replayed = store.commit_monetization_plan(
        tenant_id="tenant-alpha",
        slot_plan_id="plan-101",
        idempotency_key=idem_1,
        deal=deal_1,
        disclosure=disclosure_1,
        sponsor_slot=slot,
        midroll_plan=midroll_plan,
        script_text="AcmeCloud Studio Sync accelerates remote timelines.",
        description_text="#ad Sponsored by AcmeCloud",
    )
    assert replayed.receipt.hmac_sha256 == committed.receipt.hmac_sha256

    with pytest.raises(SponsorSlotConflictError) as exc_idem_conflict:
        store.commit_monetization_plan(
            tenant_id="tenant-alpha",
            slot_plan_id="plan-101",
            idempotency_key=idem_1,
            deal=deal_1,
            disclosure=disclosure_1,
            sponsor_slot=slot,
            midroll_plan=midroll_plan,
            script_text="Mutated script text with same idempotency key.",
            description_text="#ad Sponsored by AcmeCloud",
        )
    assert exc_idem_conflict.value.status_code == 409

    # Persisted channel exclusivity window blocks rival cloud deal 5 days later with 409!
    rival_deal = SponsorDealContract(
        deal_id="deal-orbit-102",
        channel_id="ch-studio-alpha",
        brand_name="OrbitHost",
        brand_domain="orbithost.example",
        category_slug="cloud_infrastructure",
        exclusivity_window_days=14,
        target_publish_date=date(2026, 12, 6),
    )
    with pytest.raises(SponsorExclusivityConflictError) as exc_persisted_excl:
        store.commit_monetization_plan(
            tenant_id="tenant-alpha",
            slot_plan_id="plan-102",
            idempotency_key=idem_2,
            deal=rival_deal,
            disclosure=PaidPromotionDisclosureSpec(
                youtube_paid_product_placement_flag=True,
                onscreen_paid_promotion_overlay=True,
                spoken_disclosure_text="Partnered with OrbitHost #ad.",
                spoken_disclosure_offset_s=1.5,
            ),
            sponsor_slot=slot.model_copy(update={"video_id": "vid-ep-102", "brand_name": "OrbitHost"}),
            midroll_plan=midroll_plan.model_copy(update={"video_id": "vid-ep-102"}),
            script_text="OrbitHost storage overview.",
        )
    assert exc_persisted_excl.value.status_code == 409

    # Cross-tenant isolation -> 404 SponsorSlotNotFoundError.
    with pytest.raises(SponsorSlotNotFoundError) as exc_404:
        store.get_monetization_plan(tenant_id="tenant-bravo", slot_plan_id="plan-101")
    assert exc_404.value.status_code == 404

    # Direct receipt tamper and SQLite row tamper -> 422 SponsorMidrollValidationError.
    tampered_receipt = committed.receipt.model_copy(update={"total_expected_ad_rpm_usd": 999.99})
    with pytest.raises(SponsorMidrollValidationError) as exc_tamper_direct:
        verify_monetization_slot_receipt(tampered_receipt, signing_key=key)
    assert exc_tamper_direct.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE sponsor_commitments SET total_expected_ad_rpm_usd = ? WHERE slot_plan_id = ?",
            (888.88, "plan-101"),
        )
        conn.commit()

    with pytest.raises(SponsorMidrollValidationError) as exc_tamper_db:
        store.get_monetization_plan(tenant_id="tenant-alpha", slot_plan_id="plan-101")
    assert exc_tamper_db.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "sponsor_midroll_placer.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))

    banned_roots = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    allowed_non_stdlib = {"pydantic"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
                assert root in allowed_non_stdlib or root in _STDLIB_NAMES
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            assert not node.module.startswith("video_studio.anim")
            assert root in allowed_non_stdlib or root in _STDLIB_NAMES


_STDLIB_NAMES = set(__import__("sys").stdlib_module_names)
