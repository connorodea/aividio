from __future__ import annotations

import ast
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from video_studio.channel_cadence_scheduler import (
    ChannelCadenceConflictError,
    ChannelCadenceNotFoundError,
    ChannelCadenceStore,
    ChannelCadenceValidationError,
    PublishedTopicRecord,
    QueuedVideoCandidate,
    SlotReservationItem,
    check_topic_cooldown,
    compute_daily_publish_cap,
    order_queue_for_diversity,
    plan_channel_publish_slots,
    verify_cadence_receipt,
)


def test_slow_ramp_tiers_impression_flatline_stepdown_and_tz_validation() -> None:
    # Slow-ramp progression across channel age tiers when impressions are healthy
    healthy_imps = [420, 610, 890, 1_150]
    assert compute_daily_publish_cap(channel_age_days=0, recent_impression_counts=healthy_imps).effective_daily_cap == 1
    assert compute_daily_publish_cap(channel_age_days=6, recent_impression_counts=healthy_imps).effective_daily_cap == 1
    assert compute_daily_publish_cap(channel_age_days=7, recent_impression_counts=healthy_imps).effective_daily_cap == 2
    assert (
        compute_daily_publish_cap(channel_age_days=20, recent_impression_counts=healthy_imps).effective_daily_cap == 2
    )
    assert (
        compute_daily_publish_cap(channel_age_days=21, recent_impression_counts=healthy_imps).effective_daily_cap == 3
    )
    assert (
        compute_daily_publish_cap(channel_age_days=44, recent_impression_counts=healthy_imps).effective_daily_cap == 3
    )
    steady = compute_daily_publish_cap(
        channel_age_days=60,
        recent_impression_counts=healthy_imps,
        max_steady_daily_posts=4,
        primary_timezone="America/New_York",
    )
    assert steady.effective_daily_cap == 4
    assert steady.cooldown_active is False

    # 2 consecutive <50 impression uploads on a mature channel -> throttle down to 1/day!
    throttled = compute_daily_publish_cap(
        channel_age_days=90,
        recent_impression_counts=[1_200, 950, 12, 4],
        low_impression_floor=50,
    )
    assert throttled.cooldown_active is True
    assert throttled.zero_or_low_impression_streak == 2
    assert throttled.effective_daily_cap == 1

    # 4 consecutive near-zero impression uploads -> full 0/day pause to recover trust score!
    paused = compute_daily_publish_cap(
        channel_age_days=90,
        recent_impression_counts=[800, 0, 3, 0, 2],
        low_impression_floor=50,
    )
    assert paused.cooldown_active is True
    assert paused.zero_or_low_impression_streak == 4
    assert paused.effective_daily_cap == 0

    # Invalid negative age or bogus IANA timezone -> 422
    with pytest.raises(ChannelCadenceValidationError) as neg_exc:
        compute_daily_publish_cap(channel_age_days=-1)
    assert neg_exc.value.status_code == 422

    with pytest.raises(ChannelCadenceValidationError) as tz_exc:
        compute_daily_publish_cap(channel_age_days=10, primary_timezone="Mars/Olympus_Mons")
    assert tz_exc.value.status_code == 422


def test_multi_tz_peak_slots_longform_blackout_and_organic_non_quarter_jitter() -> None:
    window_start = datetime(2026, 11, 16, 0, 0, 0, tzinfo=UTC)
    longform_drop = datetime(2026, 11, 17, 18, 0, 0, tzinfo=UTC)
    audience_weights = {
        "America/New_York": 0.45,
        "America/Los_Angeles": 0.25,
        "Europe/London": 0.20,
        "Asia/Kolkata": 0.10,
    }

    slots_a = plan_channel_publish_slots(
        channel_id="chan-tech-shorts",
        window_start_utc=window_start,
        audience_timezone_weights=audience_weights,
        slot_count=12,
        daily_cap=3,
        horizon_days=7,
        min_spacing_hours=4.0,
        longform_publish_times_utc=[longform_drop],
        longform_blackout_before_h=6.0,
        longform_blackout_after_h=12.0,
        jitter_seed="seed-organic-85",
    )
    slots_b = plan_channel_publish_slots(
        channel_id="chan-tech-shorts",
        window_start_utc=window_start,
        audience_timezone_weights=audience_weights,
        slot_count=12,
        daily_cap=3,
        horizon_days=7,
        min_spacing_hours=4.0,
        longform_publish_times_utc=[longform_drop],
        longform_blackout_before_h=6.0,
        longform_blackout_after_h=12.0,
        jitter_seed="seed-organic-85",
    )
    # Deterministic HMAC jitter
    assert slots_a == slots_b
    assert len(slots_a) == 12

    blackout_lo = longform_drop - timedelta(hours=6.0)
    blackout_hi = longform_drop + timedelta(hours=12.0)
    per_day_counts: dict[str, int] = {}

    for idx, slot in enumerate(slots_a):
        dt = slot.scheduled_at_utc
        # Anti-bot organic jitter: NEVER lands on :00, :15, :30, :45 or :XX:00!
        assert dt.minute not in {0, 15, 30, 45}
        assert dt.second != 0
        # Respects Longform tentpole [-6h, +12h] blackout window!
        assert not (blackout_lo <= dt <= blackout_hi)
        day_str = dt.strftime("%Y-%m-%d")
        per_day_counts[day_str] = per_day_counts.get(day_str, 0) + 1
        if idx > 0:
            prev_dt = slots_a[idx - 1].scheduled_at_utc
            assert dt > prev_dt
            # Respects >= 4.0h minimum spacing (accounting for intra-hour organic jitter bounds:
            # enforce exact >= 4.0h timestamp delta between every pair of scheduled slots!)
            assert (dt - prev_dt).total_seconds() >= 4.0 * 3600.0

    assert max(per_day_counts.values()) <= 3

    # Reject zero/negative audience weights or invalid timezone -> 422
    with pytest.raises(ChannelCadenceValidationError):
        plan_channel_publish_slots(
            channel_id="chan-tech-shorts",
            window_start_utc=window_start,
            audience_timezone_weights={"America/New_York": -0.5},
            slot_count=2,
            daily_cap=2,
        )


def test_topic_similarity_cooldown_and_pillar_diversity_reorderer() -> None:
    ref_now = datetime(2026, 11, 16, 12, 0, 0, tzinfo=UTC)
    history = [
        PublishedTopicRecord(
            video_id="pub-recent",
            title="Sidechain Audio Ducking Secrets for Crisp Voiceovers",
            topic_pillar="audio_engineering",
            published_at_utc=ref_now - timedelta(days=5),
            summary_keywords=("sidechain", "ducking", "voiceover", "compression"),
        ),
        PublishedTopicRecord(
            video_id="pub-old",
            title="Color Grading Skin Tones with Vectorscopes in Studio",
            topic_pillar="color_grading",
            published_at_utc=ref_now - timedelta(days=25),  # Outside 14-day cooldown window!
            summary_keywords=("color", "grading", "vectorscope", "skin"),
        ),
    ]

    near_dup = QueuedVideoCandidate(
        video_id="cand-dup",
        title="Voiceover Sidechain Audio Ducking Compression Secrets",
        topic_pillar="audio_engineering",
        priority_score=0.95,
        summary_keywords=("sidechain", "ducking", "voiceover", "compression"),
    )
    verdict_dup = check_topic_cooldown(
        near_dup,
        history,
        reference_time_utc=ref_now,
        lookback_days=14,
        similarity_threshold=0.55,
    )
    assert verdict_dup.on_cooldown is True
    assert verdict_dup.matched_video_id == "pub-recent"
    assert verdict_dup.max_similarity >= 0.55
    assert verdict_dup.recommended_action == "DEFER"

    # Topic matching >14-day-old video has aged out of cooldown -> ALLOW
    aged_out = QueuedVideoCandidate(
        video_id="cand-color",
        title="Color Grading Skin Tones with Vectorscopes in Studio",
        topic_pillar="color_grading",
        priority_score=0.90,
        summary_keywords=("color", "grading", "vectorscope", "skin"),
    )
    verdict_aged = check_topic_cooldown(
        aged_out,
        history,
        reference_time_utc=ref_now,
        lookback_days=14,
        similarity_threshold=0.55,
    )
    assert verdict_aged.on_cooldown is False
    assert verdict_aged.recommended_action == "ALLOW"

    # Pillar diversity reorderer breaks 4-in-a-row same-pillar cluster so max consecutive <= 2
    raw_queue = [
        QueuedVideoCandidate(video_id="q1", title="Hook Pacing Tip 1", topic_pillar="hooks", priority_score=0.99),
        QueuedVideoCandidate(video_id="q2", title="Hook Pacing Tip 2", topic_pillar="hooks", priority_score=0.98),
        QueuedVideoCandidate(video_id="q3", title="Hook Pacing Tip 3", topic_pillar="hooks", priority_score=0.97),
        QueuedVideoCandidate(video_id="q4", title="Hook Pacing Tip 4", topic_pillar="hooks", priority_score=0.96),
        QueuedVideoCandidate(video_id="q5", title="Audio Mix Tip 1", topic_pillar="audio", priority_score=0.80),
        QueuedVideoCandidate(video_id="q6", title="Lighting Setup 1", topic_pillar="lighting", priority_score=0.75),
    ]
    reordered = order_queue_for_diversity(raw_queue, max_consecutive_same_pillar=2)
    assert len(reordered.ordered_candidates) == 6
    assert reordered.max_observed_consecutive_pillar <= 2
    pillars = [c.topic_pillar for c in reordered.ordered_candidates]
    for i in range(len(pillars) - 2):
        assert not (pillars[i] == pillars[i + 1] == pillars[i + 2])


def test_idempotent_slot_store_conflict_guard_tamper_tenant_and_ast_hygiene(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    db_path = tmp_path / "cadence_scheduler.sqlite3"
    store = ChannelCadenceStore(db_path=db_path, signing_secret=secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert secret not in repr(store)

    t0 = datetime(2026, 11, 18, 14, 23, 17, tzinfo=UTC)
    t1 = datetime(2026, 11, 18, 19, 41, 9, tzinfo=UTC)
    items = [
        SlotReservationItem(video_id="vid-1", topic_pillar="hooks", scheduled_at_utc=t0),
        SlotReservationItem(video_id="vid-2", topic_pillar="audio", scheduled_at_utc=t1),
    ]

    rec1 = store.reserve_publish_schedule(
        tenant_id="tenant-alpha",
        channel_id="chan-1",
        schedule_request_id="req-week46",
        slots=items,
        min_spacing_hours=4.0,
    )
    assert verify_cadence_receipt(rec1, signing_secret=secret) is True

    # Exact idempotent replay returns same receipt without double-booking conflict!
    rec1_dup = store.reserve_publish_schedule(
        tenant_id="tenant-alpha",
        channel_id="chan-1",
        schedule_request_id="req-week46",
        slots=items,
        min_spacing_hours=4.0,
    )
    assert rec1_dup.receipt_id == rec1.receipt_id
    assert len(store.list_channel_slots("tenant-alpha", "chan-1")) == 2

    # Overlapping slot within < 4.0h on the same (tenant_id, channel_id) rejected with 409!
    with pytest.raises(ChannelCadenceConflictError) as conf_exc:
        store.reserve_publish_schedule(
            tenant_id="tenant-alpha",
            channel_id="chan-1",
            schedule_request_id="req-overlap",
            slots=[
                SlotReservationItem(
                    video_id="vid-3",
                    topic_pillar="lighting",
                    scheduled_at_utc=t0 + timedelta(hours=1, minutes=30),
                )
            ],
            min_spacing_hours=4.0,
        )
    assert conf_exc.value.status_code == 409

    # Cross-tenant isolation -> 404 ChannelCadenceNotFoundError
    with pytest.raises(ChannelCadenceNotFoundError) as nf_exc:
        store.get_schedule_receipt("tenant-beta", rec1.receipt_id)
    assert nf_exc.value.status_code == 404

    # Tampered receipt rejected both directly and on SQLite load -> 422
    tampered = rec1.model_copy(update={"channel_id": "chan-hijacked"})
    with pytest.raises(ChannelCadenceValidationError):
        verify_cadence_receipt(tampered, signing_secret=secret)

    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(
            "UPDATE cadence_schedule_receipts SET channel_id = 'chan-hijacked' WHERE receipt_id = ?",
            (rec1.receipt_id,),
        )
        raw_conn.commit()
    with pytest.raises(ChannelCadenceValidationError):
        store.get_schedule_receipt("tenant-alpha", rec1.receipt_id)

    # Symlink DB rejected with 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_cadence.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(ChannelCadenceValidationError):
        ChannelCadenceStore(db_path=sym_db, signing_secret=secret)

    with tempfile.TemporaryDirectory() as std_tmp:
        portable = ChannelCadenceStore(db_path=Path(std_tmp) / "ok.sqlite3", signing_secret=secret)
        assert portable.inspect_pragmas()["journal_mode"] == "wal"

    # AST & token hygiene scan across module + test file
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "channel_cadence_scheduler.py"
    this_path = Path(__file__).resolve()
    allowed_external = {"pydantic", "pytest"}
    banned_roots = {
        "cv2",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    env_token_re = re.compile(r"\b" + "VS" + r"_[A-Z0-9_]+\b")

    for target in (mod_path, this_path):
        src_text = target.read_text(encoding="utf-8")
        assert env_token_re.search(src_text) is None
        tree = ast.parse(src_text, filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            for root in roots:
                assert root not in banned_roots
                if target == mod_path:
                    assert root in sys.stdlib_module_names or root in {"pydantic", "video_studio"}
                else:
                    assert root in sys.stdlib_module_names or root in allowed_external | {"video_studio"}
    assert os.path.exists(mod_path)
