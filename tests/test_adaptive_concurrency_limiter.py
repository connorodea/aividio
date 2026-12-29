from __future__ import annotations

import ast
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from video_studio.adaptive_concurrency_limiter import (
    AdaptiveConcurrencyStore,
    BackpressureSigningKey,
    ConcurrencyTenantNotFoundError,
    ConcurrencyValidationError,
    Gradient2ControllerState,
    LoadShedPolicy,
    OverloadShedError,
    QueuedWorkRequest,
    RequestPriorityTier,
    StalePermitFenceError,
    evaluate_overload_load_shed,
    issue_backpressure_receipt,
    schedule_wfq_admission_batch,
    update_gradient2_concurrency_limit,
    verify_backpressure_receipt,
)


def test_gradient2_rtt_expansion_standing_queue_shrink_upstream_errors_and_nan_guard() -> None:
    state = Gradient2ControllerState(
        upstream_id="elevenlabs_tts_pool",
        current_limit=16.0,
        min_limit=4,
        max_limit=64,
        short_rtt_ms=100.0,
        long_baseline_rtt_ms=100.0,
        tolerance=1.15,
    )

    # 1. Flat low RTT (98ms vs 100ms baseline -> gradient clamped to 1.0 >= 0.95) with inflight=12 >= 8
    expanded = update_gradient2_concurrency_limit(
        state,
        observed_rtt_ms=98.0,
        inflight=12,
        outcome="ok",
    )
    assert expanded.last_gradient == pytest.approx(1.0)
    assert expanded.current_limit > state.current_limit
    assert expanded.effective_max_inflight >= 16

    # 2. Standing queue buildup: RTT spikes to 220ms vs ~100ms baseline -> gradient < 0.85 -> immediate MD shrink
    congested = update_gradient2_concurrency_limit(
        expanded,
        observed_rtt_ms=260.0,
        inflight=16,
        outcome="ok",
    )
    assert congested.last_gradient < 0.85
    assert congested.current_limit < expanded.current_limit

    # 3. Upstream 429 / 503 / timeout -> immediate multiplicative decrease clamped to min_limit
    throttled = update_gradient2_concurrency_limit(
        congested,
        observed_rtt_ms=120.0,
        inflight=10,
        outcome="rate_limited_429",
    )
    assert throttled.current_limit < congested.current_limit
    assert throttled.current_limit >= float(state.min_limit)

    # 4. Validation: NaN / Inf / <= 0 RTT rejected with 422 ConcurrencyValidationError
    for bad_rtt in (0.0, -15.0, float("nan"), float("inf")):
        with pytest.raises(ConcurrencyValidationError) as exc_info:
            update_gradient2_concurrency_limit(
                state,
                observed_rtt_ms=bad_rtt,
                inflight=5,
                outcome="ok",
            )
        assert exc_info.value.status_code == 422


def test_wfq_virtual_finish_scheduler_prevents_500_job_noisy_neighbor_starvation() -> None:
    # Noisy enterprise tenant submits 500 Shorts jobs first
    noisy_requests = [
        QueuedWorkRequest(
            request_id=f"req_noisy_{i:04d}",
            tenant_id="tenant_noisy_corp",
            tenant_tier="enterprise",
            job_cost_units=10.0,
            priority_tier=RequestPriorityTier.PAID_RENDER_COMMIT,
            enqueued_seq=i,
        )
        for i in range(1, 501)
    ]
    # Single interactive creator arrives after all 500 noisy jobs
    creator_request = QueuedWorkRequest(
        request_id="req_solo_creator_0001",
        tenant_id="tenant_indie_creator",
        tenant_tier="free",
        job_cost_units=10.0,
        priority_tier=RequestPriorityTier.INTERACTIVE_PREVIEW,
        enqueued_seq=501,
    )

    batch_result = schedule_wfq_admission_batch(
        [*noisy_requests, creator_request],
        available_slots=10,
        initial_virtual_time=0.0,
    )
    admitted_ids = [item.request.request_id for item in batch_result.admitted]
    assert len(admitted_ids) == 10
    # Enterprise weight=4.0 (step 2.5 per job -> jobs 1..4 finish at 2.5, 5.0, 7.5, 10.0);
    # Indie free weight=1.0 (1st job finishes at 10.0 with higher priority_tier=1 vs 2) -> admitted by slot 5,
    # leaping ahead of >495 remaining noisy enterprise jobs!
    assert "req_solo_creator_0001" in admitted_ids
    solo_rank = admitted_ids.index("req_solo_creator_0001")
    assert solo_rank <= 5
    assert len(batch_result.remaining_queue) == 491


def test_four_tier_priority_load_shedding_watermarks_and_littles_law_jitter() -> None:
    policy = LoadShedPolicy(
        tier3_watermark=0.70,
        tier2_watermark=0.85,
        tier1_watermark=0.95,
    )
    signing_key = BackpressureSigningKey.from_raw_bytes(
        key_id="shed-jitter-v1",
        raw_key=b"backpressure-littles-law-hmac-32",
    )

    # At 75% utilization: tier 3 shed (503), tier 2 admitted
    with pytest.raises(OverloadShedError) as shed_t3:
        evaluate_overload_load_shed(
            priority_tier=RequestPriorityTier.BACKGROUND_BATCH_PREFETCH,
            current_queue_depth=75,
            max_queue_capacity=100,
            queued_cost_units=150.0,
            throughput_cost_per_s=10.0,
            tenant_id="tenant_a",
            request_id="req_1",
            signing_key=signing_key,
            policy=policy,
        )
    assert shed_t3.value.status_code == 503
    # Little's Law base = 150 / 10 = 15.0s + deterministic [0..25%] HMAC jitter -> in [15.0, 18.75]
    assert 15.0 <= shed_t3.value.retry_after_seconds <= 18.75

    ok_t2 = evaluate_overload_load_shed(
        priority_tier=RequestPriorityTier.PAID_RENDER_COMMIT,
        current_queue_depth=75,
        max_queue_capacity=100,
        queued_cost_units=150.0,
        throughput_cost_per_s=10.0,
        tenant_id="tenant_a",
        request_id="req_2",
        signing_key=signing_key,
        policy=policy,
    )
    assert ok_t2.admitted is True

    # At 90% utilization: tier 2 shed, tier 1 admitted
    with pytest.raises(OverloadShedError):
        evaluate_overload_load_shed(
            priority_tier=RequestPriorityTier.PAID_RENDER_COMMIT,
            current_queue_depth=90,
            max_queue_capacity=100,
            queued_cost_units=200.0,
            throughput_cost_per_s=10.0,
            tenant_id="tenant_a",
            request_id="req_3",
            signing_key=signing_key,
            policy=policy,
        )
    ok_t1 = evaluate_overload_load_shed(
        priority_tier=RequestPriorityTier.INTERACTIVE_PREVIEW,
        current_queue_depth=90,
        max_queue_capacity=100,
        queued_cost_units=200.0,
        throughput_cost_per_s=10.0,
        tenant_id="tenant_a",
        request_id="req_4",
        signing_key=signing_key,
        policy=policy,
    )
    assert ok_t1.admitted is True

    # At 98% utilization: tier 1 shed, tier 0 (CRITICAL_WEBHOOK_AUTH) preserved up to 100%!
    with pytest.raises(OverloadShedError):
        evaluate_overload_load_shed(
            priority_tier=RequestPriorityTier.INTERACTIVE_PREVIEW,
            current_queue_depth=98,
            max_queue_capacity=100,
            queued_cost_units=240.0,
            throughput_cost_per_s=10.0,
            tenant_id="tenant_a",
            request_id="req_5",
            signing_key=signing_key,
            policy=policy,
        )
    ok_t0 = evaluate_overload_load_shed(
        priority_tier=RequestPriorityTier.CRITICAL_WEBHOOK_AUTH,
        current_queue_depth=100,
        max_queue_capacity=100,
        queued_cost_units=250.0,
        throughput_cost_per_s=10.0,
        tenant_id="tenant_a",
        request_id="req_6",
        signing_key=signing_key,
        policy=policy,
    )
    assert ok_t0.admitted is True

    # Deterministic de-synchronized jitter across distinct clients
    d_client_1 = evaluate_overload_load_shed(
        priority_tier=RequestPriorityTier.BACKGROUND_BATCH_PREFETCH,
        current_queue_depth=80,
        max_queue_capacity=100,
        queued_cost_units=100.0,
        throughput_cost_per_s=10.0,
        tenant_id="tenant_client_1",
        request_id="req_sync",
        signing_key=signing_key,
        policy=policy,
        raise_on_shed=False,
    )
    d_client_2 = evaluate_overload_load_shed(
        priority_tier=RequestPriorityTier.BACKGROUND_BATCH_PREFETCH,
        current_queue_depth=80,
        max_queue_capacity=100,
        queued_cost_units=100.0,
        throughput_cost_per_s=10.0,
        tenant_id="tenant_client_2",
        request_id="req_sync",
        signing_key=signing_key,
        policy=policy,
        raise_on_shed=False,
    )
    assert d_client_1.admitted is False and d_client_2.admitted is False
    assert d_client_1.retry_after_seconds != d_client_2.retry_after_seconds


def test_adaptive_concurrency_store_wal_permits_reaper_tenant_404_receipt_and_symlinks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "backpressure" / "concurrency.sqlite3"
    store = AdaptiveConcurrencyStore(db_path)
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    with closing(sqlite3.connect(db_path)) as raw_conn:
        assert str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

    signing_key = BackpressureSigningKey.from_raw_bytes(
        key_id="bp-hmac-2026",
        raw_key=b"adaptive-concurrency-hmac-key32!",
    )
    assert "REDACTED" in repr(signing_key)
    assert "REDACTED" in str(signing_key)
    assert "key32" not in repr(signing_key)

    store.upsert_upstream_state(
        Gradient2ControllerState(
            upstream_id="render_ffmpeg_pool",
            current_limit=4.0,
            min_limit=2,
            max_limit=16,
            short_rtt_ms=80.0,
            long_baseline_rtt_ms=80.0,
        )
    )

    # Acquire 2 fenced permits: one short TTL (leaked), one healthy
    p_leak = store.acquire_inflight_permit(
        upstream_id="render_ffmpeg_pool",
        tenant_id="tenant_alpha",
        now_ts=1_000.0,
        ttl_s=15.0,
    )
    p_good = store.acquire_inflight_permit(
        upstream_id="render_ffmpeg_pool",
        tenant_id="tenant_alpha",
        now_ts=1_001.0,
        ttl_s=120.0,
    )
    assert store.count_active_permits("render_ffmpeg_pool") == 2

    # Self-healing reaper expires p_leak at t=1020 without touching p_good
    reaped = store.reap_expired_permits("render_ffmpeg_pool", now_ts=1_020.0)
    assert reaped == 1
    assert store.count_active_permits("render_ffmpeg_pool") == 1

    # Late release of already-reaped permit raises 409 StalePermitFenceError (never double-decrements!)
    with pytest.raises(StalePermitFenceError) as stale_exc:
        store.release_inflight_permit(
            upstream_id="render_ffmpeg_pool",
            permit_id=p_leak.permit_id,
            fence_epoch=p_leak.fence_epoch,
            observed_rtt_ms=90.0,
            outcome="ok",
        )
    assert stale_exc.value.status_code == 409

    # Healthy release updates Gradient2 controller state cleanly
    updated_state = store.release_inflight_permit(
        upstream_id="render_ffmpeg_pool",
        permit_id=p_good.permit_id,
        fence_epoch=p_good.fence_epoch,
        observed_rtt_ms=78.0,
        outcome="ok",
    )
    assert store.count_active_permits("render_ffmpeg_pool") == 0
    assert updated_state.short_rtt_ms == pytest.approx(79.0)

    # Persist tenant WFQ clock & verify 404 cross-tenant isolation
    store.record_tenant_wfq_tag(
        upstream_id="render_ffmpeg_pool",
        tenant_id="tenant_alpha",
        tenant_tier="pro",
        last_finish_tag=42.5,
        virtual_time=40.0,
    )
    wfq_row = store.get_tenant_wfq_clock(
        upstream_id="render_ffmpeg_pool",
        tenant_id="tenant_alpha",
    )
    assert wfq_row.last_finish_tag == pytest.approx(42.5)

    with pytest.raises(ConcurrencyTenantNotFoundError) as nf_exc:
        store.get_tenant_wfq_clock(
            upstream_id="render_ffmpeg_pool",
            tenant_id="tenant_intruder",
        )
    assert nf_exc.value.status_code == 404

    # Issue and verify HMAC-SHA256 BackpressureTelemetryReceipt + tamper detection (422)
    receipt = issue_backpressure_receipt(
        tenant_id="tenant_alpha",
        upstream_state=updated_state,
        active_inflight=0,
        reaped_permit_count=reaped,
        shed_request_count=2,
        issued_at_ts=1_025.0,
        signing_key=signing_key,
    )
    assert verify_backpressure_receipt(receipt, signing_key=signing_key) is True

    tampered = receipt.model_copy(update={"shed_request_count": 999})
    with pytest.raises(ConcurrencyValidationError) as tamper_exc:
        verify_backpressure_receipt(tampered, signing_key=signing_key)
    assert tamper_exc.value.status_code == 422

    # Symlink db_path rejected with 422
    sym_db = tmp_path / "symlink_bp.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(ConcurrencyValidationError) as sym_exc:
        AdaptiveConcurrencyStore(sym_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "adaptive_concurrency_limiter.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {
        "__future__",
        "contextlib",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
        "heapq",
        "hmac",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "stat",
        "time",
        "typing",
        "uuid",
        "pydantic",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
