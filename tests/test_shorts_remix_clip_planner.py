"""Tests for Longform-to-Shorts remix waterfall planner and highlight extractor."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from video_studio.shorts_remix_clip_planner import (
    LongformSourceTranscript,
    RemixWebhookCredential,
    RetentionSample,
    ShortsRemixCollisionError,
    ShortsRemixNotFoundError,
    ShortsRemixSourceError,
    ShortsRemixStore,
    TimeRange,
    TranscriptUtterance,
    build_shorts_remix_plan,
    schedule_remix_drip_waterfall,
    select_shorts_remix_windows,
    synthesize_standalone_cold_open,
)


def _build_sample_longform_transcript(
    *,
    parent_video_id: str = "dQw4w9WgXcQ",
    total_duration_sec: float = 300.0,
) -> LongformSourceTranscript:
    utterances = [
        TranscriptUtterance(
            index=0,
            start_sec=0.0,
            end_sec=12.0,
            text="Welcome back to Systems Studio where today we benchmark distributed video pipelines.",
            entity_mentions=["Systems Studio"],
        ),
        # Flanking Highlight 1: [15.0, 42.0] (27s, strong retention + curiosity + payoff)
        TranscriptUtterance(
            index=1,
            start_sec=15.0,
            end_sec=28.0,
            text="Why do 73% of GPU transcode queues stall under bursty multi-tenant traffic?",
            entity_mentions=["GPU transcode queues"],
        ),
        TranscriptUtterance(
            index=2,
            start_sec=28.0,
            end_sec=42.0,
            text="Isolating keyframe GOP chunks cuts tail latency by 64% and eliminates starvation.",
            entity_mentions=["GOP chunks"],
        ),
        # Overlapping central candidate trap: [36.0 is impossible on utterance boundary, so place
        # utterances at [52.0, 82.0] (30s) which conflicts with both [15, 42] (gap 10s < 30s)
        # and [95, 124] (gap 13s < 30s)!]
        TranscriptUtterance(
            index=3,
            start_sec=52.0,
            end_sec=67.0,
            text="Why does a single unbounded FFmpeg worker pool cause cascading memory pressure?",
            entity_mentions=["FFmpeg worker pool"],
        ),
        TranscriptUtterance(
            index=4,
            start_sec=67.0,
            end_sec=82.0,
            text="Bounding concurrent decode threads stabilizes memory and prevents container kills.",
        ),
        # Flanking Highlight 2: [95.0, 124.0] (29s; gap from 42.0 is 53.0s >= 30.0s!)
        TranscriptUtterance(
            index=5,
            start_sec=95.0,
            end_sec=109.0,
            text="It silently drops audio packets whenever container sample rates drift mid-stream.",
        ),
        TranscriptUtterance(
            index=6,
            start_sec=109.0,
            end_sec=124.0,
            text="Locking synchronous 48kHz audio clocks provenly fixes lip-sync drift forever.",
        ),
        # Sponsor segment [140.0, 175.0] — high artificial spike, must be zeroed out by blackout!
        TranscriptUtterance(
            index=7,
            start_sec=140.0,
            end_sec=158.0,
            text="Why pay extra for cloud workstations when today's sponsor gives you instant renders?",
        ),
        TranscriptUtterance(
            index=8,
            start_sec=158.0,
            end_sec=175.0,
            text="Use promo code STUDIO at checkout for 30% off your annual studio render plan.",
        ),
        # Highlight 3: [195.0, 226.0] (31s; gap from 124.0 is 71.0s >= 30.0s!)
        TranscriptUtterance(
            index=9,
            start_sec=195.0,
            end_sec=209.0,
            text="PostgreSQL WAL checkpoints spike disk latency when thousands of heartbeats collide.",
            entity_mentions=["PostgreSQL WAL checkpoints"],
        ),
        TranscriptUtterance(
            index=10,
            start_sec=209.0,
            end_sec=226.0,
            text="Batching lease renewals every five seconds cuts write amplification by 81%.",
        ),
        # Outrofiller [250.0, 295.0]
        TranscriptUtterance(
            index=11,
            start_sec=250.0,
            end_sec=275.0,
            text="Thanks for watching the deep dive and drop your architecture questions below.",
        ),
        TranscriptUtterance(
            index=12,
            start_sec=275.0,
            end_sec=295.0,
            text="Subscribe for next week's benchmark breakdown.",
        ),
    ]

    retention = [
        RetentionSample(timestamp_sec=5.0, relative_retention=0.55, replay_intensity=0.10),
        RetentionSample(timestamp_sec=22.0, relative_retention=0.88, replay_intensity=0.82),
        RetentionSample(timestamp_sec=35.0, relative_retention=0.86, replay_intensity=0.78),
        # Slightly higher single spike on central [52, 82] trap, yet < sum of [15, 42] + [95, 124]!
        RetentionSample(timestamp_sec=60.0, relative_retention=0.93, replay_intensity=0.90),
        RetentionSample(timestamp_sec=75.0, relative_retention=0.91, replay_intensity=0.88),
        RetentionSample(timestamp_sec=102.0, relative_retention=0.87, replay_intensity=0.80),
        RetentionSample(timestamp_sec=116.0, relative_retention=0.85, replay_intensity=0.79),
        # Massive fake spike inside sponsor blackout [140, 175]
        RetentionSample(timestamp_sec=150.0, relative_retention=0.99, replay_intensity=0.99),
        RetentionSample(timestamp_sec=165.0, relative_retention=0.99, replay_intensity=0.99),
        # Third highlight [195, 226]
        RetentionSample(timestamp_sec=202.0, relative_retention=0.84, replay_intensity=0.76),
        RetentionSample(timestamp_sec=218.0, relative_retention=0.83, replay_intensity=0.75),
        RetentionSample(timestamp_sec=265.0, relative_retention=0.32, replay_intensity=0.05),
    ]

    return LongformSourceTranscript(
        parent_video_id=parent_video_id,
        title="Scaling Multi-Tenant GPU Render Pipelines",
        total_duration_sec=total_duration_sec,
        utterances=utterances,
        retention_curve=retention,
        sponsor_blackout_ranges=[
            TimeRange(start_sec=138.0, end_sec=178.0, label="midroll_sponsor"),
            TimeRange(start_sec=248.0, end_sec=300.0, label="outro_cta"),
        ],
    )


def test_weighted_interval_dp_selector_beats_greedy_and_enforces_shorts_bounds() -> None:
    # Rejects source videos shorter than 180s with 422 ShortsRemixSourceError.
    short_source = LongformSourceTranscript(
        parent_video_id="abcDEF123_-",
        title="Too Short Source",
        total_duration_sec=145.0,
        utterances=[
            TranscriptUtterance(
                index=0,
                start_sec=0.0,
                end_sec=30.0,
                text="Why does short source video fail validation?",
            )
        ],
    )
    with pytest.raises(ShortsRemixSourceError) as short_exc:
        select_shorts_remix_windows(short_source, max_clips=3, min_gap_sec=30.0)
    assert short_exc.value.status_code == 422

    # Rejects min_gap_sec < 30.0 with 422 ShortsRemixSourceError.
    transcript = _build_sample_longform_transcript()
    with pytest.raises(ShortsRemixSourceError) as gap_exc:
        select_shorts_remix_windows(transcript, max_clips=3, min_gap_sec=15.0)
    assert gap_exc.value.status_code == 422

    # Weighted Interval DP selects the 3 non-overlapping clips ([15,42], [95,124], [195,226])
    # rather than the single conflicting [52,82] central trap, and completely excludes sponsor [140,175].
    selected = select_shorts_remix_windows(transcript, max_clips=3, min_gap_sec=30.0)
    assert len(selected) == 3

    for idx, win in enumerate(selected):
        assert 15.0 <= win.duration_sec <= 58.0
        assert win.composite_utility > 0.0
        # Zero overlap with sponsor/outro blackout intervals
        for blk in transcript.sponsor_blackout_ranges:
            assert max(win.start_sec, blk.start_sec) >= min(win.end_sec, blk.end_sec)
        if idx > 0:
            assert win.start_sec - selected[idx - 1].end_sec >= 30.0

    starts = [w.start_sec for w in selected]
    assert starts == [15.0, 95.0, 195.0]


def test_cold_open_pronoun_resolver_and_loop_seam_hook_rewriter() -> None:
    transcript = _build_sample_longform_transcript()
    selected = select_shorts_remix_windows(transcript, max_clips=3, min_gap_sec=30.0)

    # Second selected clip starts at index=5 ("It silently drops audio packets...")
    # Nearest antecedent in preceding utterances (index=3) is "FFmpeg worker pool".
    dangling_win = selected[1]
    assert dangling_win.start_utterance_idx == 5
    rewrite = synthesize_standalone_cold_open(
        transcript,
        dangling_win,
        strict_standalone=True,
    )
    assert rewrite.had_dangling_opening is True
    assert rewrite.resolved_antecedent == "FFmpeg worker pool"
    assert 1 <= len(rewrite.cold_open_bridge.split()) <= 8
    assert "FFmpeg worker pool" in rewrite.cold_open_bridge
    assert 1 <= len(rewrite.loop_bridge_line.split()) <= 8
    assert rewrite.estimated_total_duration_sec <= 58.0

    # Self-contained clip starting at index=1 ("Why do 73% of GPU transcode queues...")
    clean_win = selected[0]
    clean_rewrite = synthesize_standalone_cold_open(
        transcript,
        clean_win,
        strict_standalone=True,
    )
    assert clean_rewrite.had_dangling_opening is False
    assert 1 <= len(clean_rewrite.cold_open_bridge.split()) <= 8
    assert clean_rewrite.estimated_total_duration_sec <= 58.0

    # Unresolvable dangling pronoun at the very beginning of a transcript with zero antecedents raises 422.
    orphan_transcript = LongformSourceTranscript(
        parent_video_id="9bZkp7q19f0",
        title="Orphan Pronoun Transcript",
        total_duration_sec=200.0,
        utterances=[
            TranscriptUtterance(
                index=0,
                start_sec=0.0,
                end_sec=22.0,
                text="They broke everything before sunrise without leaving a single log entry.",
            ),
            TranscriptUtterance(
                index=1,
                start_sec=60.0,
                end_sec=85.0,
                text="System recovery took four hours.",
            ),
        ],
    )
    orphan_wins = select_shorts_remix_windows(orphan_transcript, max_clips=1, min_gap_sec=30.0)
    with pytest.raises(ShortsRemixSourceError) as unres_exc:
        synthesize_standalone_cold_open(
            orphan_transcript,
            orphan_wins[0],
            strict_standalone=True,
        )
    assert unres_exc.value.status_code == 422


def test_drip_waterfall_scheduler_cannibalization_guard_and_related_video_links() -> None:
    transcript = _build_sample_longform_transcript(parent_video_id="dQw4w9WgXcQ")
    windows = select_shorts_remix_windows(transcript, max_clips=3, min_gap_sec=30.0)
    rewrites = [synthesize_standalone_cold_open(transcript, w) for w in windows]

    tentpole_epoch = 1_794_500_000
    schedule = schedule_remix_drip_waterfall(
        parent_video_id="dQw4w9WgXcQ",
        tentpole_publish_epoch=tentpole_epoch,
        windows=windows,
        cold_opens=rewrites,
    )
    assert len(schedule) == 3
    expected_offsets_hours = [24.0, 72.0, 120.0]
    for slot, exp_hr in zip(schedule, expected_offsets_hours, strict=True):
        assert slot.offset_hours == exp_hr
        assert slot.scheduled_publish_epoch == tentpole_epoch + int(exp_hr * 3600)
        assert slot.related_video_id == "dQw4w9WgXcQ"
        assert "v=dQw4w9WgXcQ" in slot.funnel_deeplink_url
        assert "utm_campaign=shorts_waterfall_dQw4w9WgXcQ" in slot.funnel_deeplink_url

    # Cannibalization guard: custom offset inside [-6h, +12h] raises 409 ShortsRemixCollisionError.
    with pytest.raises(ShortsRemixCollisionError) as cann_exc:
        schedule_remix_drip_waterfall(
            parent_video_id="dQw4w9WgXcQ",
            tentpole_publish_epoch=tentpole_epoch,
            windows=windows[:2],
            cold_opens=rewrites[:2],
            custom_offsets_hours=[6.0, 30.0],
        )
    assert cann_exc.value.status_code == 409

    with pytest.raises(ShortsRemixCollisionError) as pre_cann_exc:
        schedule_remix_drip_waterfall(
            parent_video_id="dQw4w9WgXcQ",
            tentpole_publish_epoch=tentpole_epoch,
            windows=windows[:1],
            cold_opens=rewrites[:1],
            custom_offsets_hours=[-4.0],
        )
    assert pre_cann_exc.value.status_code == 409

    # Spacing violation (< 18h between Shorts) raises 409 ShortsRemixCollisionError.
    with pytest.raises(ShortsRemixCollisionError) as space_exc:
        schedule_remix_drip_waterfall(
            parent_video_id="dQw4w9WgXcQ",
            tentpole_publish_epoch=tentpole_epoch,
            windows=windows[:2],
            cold_opens=rewrites[:2],
            custom_offsets_hours=[24.0, 36.0],
        )
    assert space_exc.value.status_code == 409

    # Invalid YouTube video ID rejected with 422 ShortsRemixSourceError.
    with pytest.raises(ShortsRemixSourceError) as id_exc:
        schedule_remix_drip_waterfall(
            parent_video_id="bad_id",
            tentpole_publish_epoch=tentpole_epoch,
            windows=windows[:1],
            cold_opens=rewrites[:1],
        )
    assert id_exc.value.status_code == 422


def test_sqlite_wal_shorts_remix_store_idempotency_symlink_and_tenant_isolation(
    tmp_path: Path,
) -> None:
    sample_material = "remixhookval" * 2
    cred = RemixWebhookCredential(credential_id="yt-pub-hook-1", signing_key=sample_material)
    assert sample_material not in repr(cred)
    assert "[REDACTED]" in repr(cred)
    assert "[REDACTED]" in str(cred)

    db_path = tmp_path / "shorts_remix.sqlite3"
    store = ShortsRemixStore(db_path)
    pragmas = store.inspect_connection_pragmas()
    assert pragmas["journal_mode"].lower() == "wal"
    assert int(pragmas["foreign_keys"]) == 1
    assert int(pragmas["busy_timeout"]) >= 5000

    transcript = _build_sample_longform_transcript(parent_video_id="kJQP7kiw5Fk")
    tentpole_epoch = 1_794_600_000

    plan = build_shorts_remix_plan(
        transcript,
        tenant_id="tenant_studio_a",
        plan_version=1,
        tentpole_publish_epoch=tentpole_epoch,
        max_clips=3,
        min_gap_sec=30.0,
    )
    saved = store.save_remix_plan(plan)
    assert saved.tenant_id == "tenant_studio_a"
    assert saved.parent_video_id == "kJQP7kiw5Fk"
    assert len(saved.slots) == 3

    # Exact idempotent upsert succeeds cleanly without duplicating rows.
    saved_again = store.save_remix_plan(plan)
    assert saved_again.plan_digest == saved.plan_digest
    fetched = store.get_remix_plan("tenant_studio_a", "kJQP7kiw5Fk", plan_version=1)
    assert fetched == saved

    # Conflicting payload for same (tenant_id, parent_video_id, plan_version) raises 409.
    conflicting_plan = build_shorts_remix_plan(
        transcript,
        tenant_id="tenant_studio_a",
        plan_version=1,
        tentpole_publish_epoch=tentpole_epoch + 86_400,
        max_clips=2,
        min_gap_sec=30.0,
    )
    with pytest.raises(ShortsRemixCollisionError) as conf_exc:
        store.save_remix_plan(conflicting_plan)
    assert conf_exc.value.status_code == 409

    # Cross-tenant isolation returns 404 ShortsRemixNotFoundError.
    with pytest.raises(ShortsRemixNotFoundError) as nf_exc:
        store.get_remix_plan("tenant_studio_b", "kJQP7kiw5Fk", plan_version=1)
    assert nf_exc.value.status_code == 404

    with pytest.raises(ShortsRemixNotFoundError):
        store.list_tenant_plans("tenant_missing")

    # Symlink DB path rejected with 422 ShortsRemixSourceError.
    sym_db = tmp_path / "symlink_remix.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(ShortsRemixSourceError) as sym_exc:
        ShortsRemixStore(sym_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_uses_only_stdlib_and_pydantic() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "shorts_remix_clip_planner.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    allowed_external = {"pydantic"}
    banned = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "pyyaml",
        "defusedxml",
        "sqlalchemy",
    }
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(banned)
    for root in imported_roots:
        assert root in allowed_external or root in __import__("sys").stdlib_module_names
