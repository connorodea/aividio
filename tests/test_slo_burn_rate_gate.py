from __future__ import annotations

import ast
import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from video_studio.slo_burn_rate_gate import (
    DEFAULT_FILMFUSION_SLOS,
    BreakGlassOverride,
    MinuteSliBucket,
    SloBreakGlassForbiddenError,
    SloBurnRateStore,
    SloDefinition,
    SloTelemetryConflictError,
    SloTenantNotFoundError,
    SloValidationError,
    compute_wilson_bad_rate_lower_bound,
    evaluate_release_gate_decision,
    evaluate_slo_burn_rate,
    verify_slo_gate_receipt,
)


def _synth_slo_key() -> bytes:
    return "".join(["slo_", "hmac_", "gate_", "2026_v1"]).encode("utf-8")


def test_evaluate_slo_burn_rate_multi_window_tiers_fast_reset_and_validation() -> None:
    assert set(DEFAULT_FILMFUSION_SLOS) >= {
        "api_availability",
        "render_job_completion",
        "tts_p95_latency",
        "webhook_delivery",
    }
    api_slo = DEFAULT_FILMFUSION_SLOS["api_availability"]  # 99.9% target -> 0.1% error budget
    assert api_slo.target_ratio == pytest.approx(0.999)

    # 1. PAGE_FAST_BURN: 1h (60m) and 5m BOTH >= 14.4x burn with strong statistical volume.
    # At 1000 req/min on 99.9% SLO (budget = 0.001), 25 bad/min = 2.5% failure = 25.0x burn
    # (Wilson LB ~1.67% = 16.7x >= 14.4x).
    fast_burn_buckets = [MinuteSliBucket(minute_epoch=1000 + m, good_events=975, bad_events=25) for m in range(1, 61)]
    fast_eval = evaluate_slo_burn_rate(
        slo=api_slo,
        buckets=fast_burn_buckets,
        evaluated_at_minute=1060,
    )
    assert fast_eval.verdict == "PAGE_FAST_BURN"

    # 2. Prompt reset once healed:
    # - After 5 clean minutes, 5m short window drops to 0.0x so PAGE_FAST_BURN clears immediately (no 55m hang).
    # - After 120 clean minutes, all short windows (5m, 30m, 2h) are 0.0x so verdict returns to HEALTHY
    #   even though the 6h and 24h long windows still contain the 60-minute outage!
    healed_5m_buckets = [
        *fast_burn_buckets,
        *[MinuteSliBucket(minute_epoch=1060 + m, good_events=1000, bad_events=0) for m in range(1, 6)],
    ]
    healed_5m_eval = evaluate_slo_burn_rate(
        slo=api_slo,
        buckets=healed_5m_buckets,
        evaluated_at_minute=1065,
    )
    assert healed_5m_eval.verdict == "PAGE_SLOW_BURN"

    healed_2h_buckets = [
        *fast_burn_buckets,
        *[MinuteSliBucket(minute_epoch=1060 + m, good_events=1000, bad_events=0) for m in range(1, 121)],
    ]
    healed_eval = evaluate_slo_burn_rate(
        slo=api_slo,
        buckets=healed_2h_buckets,
        evaluated_at_minute=1180,
    )
    assert healed_eval.verdict == "HEALTHY"
    assert healed_eval.remaining_budget_pct == pytest.approx(100.0 - (25.0 * 60.0 / 43200.0) * 100.0, abs=0.05)

    # 3. PAGE_SLOW_BURN: 6h (360m) and 30m BOTH >= 6.0x burn (and < 14.4x).
    # On 99.0% render_job_completion (budget = 0.01), 90/1000 bad/min = 9.0% failure = 9.0x burn
    # (Wilson LB > 7.3x >= 6.0x).
    render_slo = DEFAULT_FILMFUSION_SLOS["render_job_completion"]
    slow_burn_buckets = [MinuteSliBucket(minute_epoch=2000 + m, good_events=910, bad_events=90) for m in range(1, 361)]
    slow_eval = evaluate_slo_burn_rate(
        slo=render_slo,
        buckets=slow_burn_buckets,
        evaluated_at_minute=2360,
    )
    assert slow_eval.verdict == "PAGE_SLOW_BURN"

    # 4. TICKET_SUSTAINED_BURN: 24h (1440m) and 2h (120m) BOTH >= 3.0x burn (and < 6.0x).
    # On 99.0% SLO, 42/1000 bad/min = 4.2% failure = 4.2x burn (Wilson LB over 120,000 events > 4.0x >= 3.0x).
    sustained_buckets = [MinuteSliBucket(minute_epoch=5000 + m, good_events=958, bad_events=42) for m in range(1, 1441)]
    ticket_eval = evaluate_slo_burn_rate(
        slo=render_slo,
        buckets=sustained_buckets,
        evaluated_at_minute=6440,
    )
    assert ticket_eval.verdict == "TICKET_SUSTAINED_BURN"

    # 5. Reject invalid target_ratio, bad > total, NaN/Inf, or unordered buckets with 422 SloValidationError.
    with pytest.raises(SloValidationError) as exc_ratio:
        SloDefinition(slo_id="bad", display_name="Bad", target_ratio=1.0)
    assert exc_ratio.value.status_code == 422

    with pytest.raises(SloValidationError) as exc_ratio_low:
        SloDefinition(slo_id="bad2", display_name="Bad2", target_ratio=0.5)
    assert exc_ratio_low.value.status_code == 422

    with pytest.raises(SloValidationError) as exc_unordered:
        evaluate_slo_burn_rate(
            slo=render_slo,
            buckets=[
                MinuteSliBucket(minute_epoch=10, good_events=100, bad_events=0),
                MinuteSliBucket(minute_epoch=9, good_events=100, bad_events=0),
            ],
        )
    assert exc_unordered.value.status_code == 422

    with pytest.raises(SloValidationError) as exc_bad_gt:
        MinuteSliBucket(minute_epoch=10, total_events=5, bad_events=6)
    assert exc_bad_gt.value.status_code == 422


def test_wilson_lower_bound_prevents_low_traffic_night_false_pages() -> None:
    # 1 failed render out of 4 night renders = 25% raw failure = 25x naive burn on 99.0% SLO,
    # but Wilson 95% lower bound is ~0.0456 (4.56x < 14.4x and < 6.0x) and volume < min_events!
    lb = compute_wilson_bad_rate_lower_bound(bad_events=1, total_events=4, z=1.96)
    assert 0.04 < lb < 0.06
    assert compute_wilson_bad_rate_lower_bound(bad_events=0, total_events=0) == 0.0

    render_slo = DEFAULT_FILMFUSION_SLOS["render_job_completion"]
    night_buckets = [
        MinuteSliBucket(minute_epoch=900, good_events=2, bad_events=0),
        MinuteSliBucket(minute_epoch=958, good_events=1, bad_events=1),
    ]
    night_eval = evaluate_slo_burn_rate(
        slo=render_slo,
        buckets=night_buckets,
        evaluated_at_minute=960,
    )
    assert night_eval.verdict == "INSUFFICIENT_VOLUME_OBSERVE"


def test_evaluate_release_gate_decision_freeze_emergency_bypass_and_break_glass() -> None:
    api_slo = DEFAULT_FILMFUSION_SLOS["api_availability"]
    outage_eval = evaluate_slo_burn_rate(
        slo=api_slo,
        buckets=[MinuteSliBucket(minute_epoch=100 + m, good_events=970, bad_events=30) for m in range(1, 61)],
        evaluated_at_minute=160,
    )
    assert outage_eval.verdict == "PAGE_FAST_BURN"

    now_ts = datetime(2026, 11, 12, 6, 0, 0, tzinfo=UTC)

    # 1. Feature deploys, canary ramps, and A/B experiments are frozen during tier-0 burn!
    for blocked_kind in ("feature_deploy", "canary_ramp", "ab_experiment"):
        frozen = evaluate_release_gate_decision(
            change_id=f"chg-{blocked_kind}",
            change_kind=blocked_kind,  # type: ignore[arg-type]
            evaluations=[outage_eval],
            now_utc=now_ts,
        )
        assert frozen.verdict == "DEPLOY_FROZEN"
        assert frozen.allowed is False
        assert frozen.blocking_slo_ids == ("api_availability",)

    # 2. Rollbacks and incident hotfixes ALWAYS bypass freeze without needing break-glass.
    for emergency_kind in ("rollback", "incident_hotfix"):
        bypass = evaluate_release_gate_decision(
            change_id=f"chg-{emergency_kind}",
            change_kind=emergency_kind,  # type: ignore[arg-type]
            evaluations=[outage_eval],
            now_utc=now_ts,
        )
        assert bypass.verdict == "DEPLOY_ALLOWED_EMERGENCY_BYPASS"
        assert bypass.allowed is True

    # 3. Valid time-boxed operator Break-Glass Override (ttl <= 3600s) permits deploy with audit linkage.
    valid_override = BreakGlassOverride(
        override_id="bg-2026-01",
        operator_id="oncall-sre-primary",
        incident_ticket_id="INC-4821",
        justification="Shipping mitigation config toggle for upstream TTS timeout.",
        issued_at_utc=now_ts - timedelta(seconds=300),
        ttl_seconds=1800,
    )
    bg_decision = evaluate_release_gate_decision(
        change_id="chg-mitigation-flag",
        change_kind="feature_deploy",
        evaluations=[outage_eval],
        now_utc=now_ts,
        break_glass_override=valid_override,
    )
    assert bg_decision.verdict == "DEPLOY_ALLOWED_BREAK_GLASS"
    assert bg_decision.allowed is True
    assert bg_decision.applied_override_id == "bg-2026-01"

    # 4. Expired override -> 403; TTL > 3600 or blank justification -> 422.
    expired_override = BreakGlassOverride(
        override_id="bg-expired",
        operator_id="oncall-sre-primary",
        incident_ticket_id="INC-4821",
        justification="Previously approved window that has now elapsed.",
        issued_at_utc=now_ts - timedelta(seconds=2000),
        ttl_seconds=1800,
    )
    with pytest.raises(SloBreakGlassForbiddenError) as exc_exp:
        evaluate_release_gate_decision(
            change_id="chg-late",
            change_kind="feature_deploy",
            evaluations=[outage_eval],
            now_utc=now_ts,
            break_glass_override=expired_override,
        )
    assert exc_exp.value.status_code == 403

    with pytest.raises(SloValidationError) as exc_ttl:
        BreakGlassOverride(
            override_id="bg-too-long",
            operator_id="oncall-sre-primary",
            incident_ticket_id="INC-4821",
            justification="Attempting a 4 hour break glass window.",
            issued_at_utc=now_ts,
            ttl_seconds=7200,
        )
    assert exc_ttl.value.status_code == 422


def test_slo_burn_rate_store_wal_idempotent_buckets_receipt_tamper_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "slo_burn_gate.sqlite3"
    key = _synth_slo_key()
    store = SloBurnRateStore(db_path, signing_key=key)

    assert key.decode("utf-8") not in repr(store)
    assert key.decode("utf-8") not in str(store)
    assert "[REDACTED]" in repr(store)

    sym_db = tmp_path / "symlink_slo.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(SloValidationError) as exc_sym:
        SloBurnRateStore(sym_db, signing_key=key)
    assert exc_sym.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        disk_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(disk_mode).lower() == "wal"
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }

    # Idempotent bucket upsert succeeds; conflicting bucket counts for same minute -> 409.
    bkt = MinuteSliBucket(minute_epoch=501, good_events=970, bad_events=30)
    store.record_minute_bucket(tenant_id="tenant-alpha", slo_id="api_availability", bucket=bkt)
    store.record_minute_bucket(tenant_id="tenant-alpha", slo_id="api_availability", bucket=bkt)

    with pytest.raises(SloTelemetryConflictError) as exc_bkt_conflict:
        store.record_minute_bucket(
            tenant_id="tenant-alpha",
            slo_id="api_availability",
            bucket=MinuteSliBucket(minute_epoch=501, good_events=999, bad_events=1),
        )
    assert exc_bkt_conflict.value.status_code == 409

    store.record_minute_buckets(
        tenant_id="tenant-alpha",
        slo_id="api_availability",
        buckets=[MinuteSliBucket(minute_epoch=500 + m, good_events=970, bad_events=30) for m in range(2, 61)],
    )

    now_ts = datetime(2026, 11, 12, 7, 0, 0, tzinfo=UTC)
    idem_gate = "gate560"
    persisted = store.evaluate_and_persist_release_gate(
        tenant_id="tenant-alpha",
        gate_eval_id="eval-560",
        idempotency_key=idem_gate,
        change_id="pr-307-deploy",
        change_kind="feature_deploy",
        slos=[DEFAULT_FILMFUSION_SLOS["api_availability"]],
        evaluated_at_minute=560,
        now_utc=now_ts,
    )
    assert persisted.decision.verdict == "DEPLOY_FROZEN"
    assert persisted.decision.allowed is False
    assert verify_slo_gate_receipt(persisted.receipt, signing_key=key) is True

    # Idempotent gate replay returns identical HMAC; mutated change_id on same idempotency_key -> 409.
    replayed = store.evaluate_and_persist_release_gate(
        tenant_id="tenant-alpha",
        gate_eval_id="eval-560",
        idempotency_key=idem_gate,
        change_id="pr-307-deploy",
        change_kind="feature_deploy",
        slos=[DEFAULT_FILMFUSION_SLOS["api_availability"]],
        evaluated_at_minute=560,
        now_utc=now_ts,
    )
    assert replayed.receipt.hmac_sha256 == persisted.receipt.hmac_sha256

    with pytest.raises(SloTelemetryConflictError) as exc_gate_conflict:
        store.evaluate_and_persist_release_gate(
            tenant_id="tenant-alpha",
            gate_eval_id="eval-560",
            idempotency_key=idem_gate,
            change_id="different-change-999",
            change_kind="feature_deploy",
            slos=[DEFAULT_FILMFUSION_SLOS["api_availability"]],
            evaluated_at_minute=560,
            now_utc=now_ts,
        )
    assert exc_gate_conflict.value.status_code == 409

    # Cross-tenant isolation -> 404 SloTenantNotFoundError.
    with pytest.raises(SloTenantNotFoundError) as exc_404:
        store.get_gate_evaluation(tenant_id="tenant-bravo", gate_eval_id="eval-560")
    assert exc_404.value.status_code == 404

    # Direct & SQLite row tamper -> 422 SloValidationError.
    tampered_mem = persisted.receipt.model_copy(update={"allowed": True})
    with pytest.raises(SloValidationError) as exc_tamper_mem:
        verify_slo_gate_receipt(tampered_mem, signing_key=key)
    assert exc_tamper_mem.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE slo_gate_evaluations SET allowed = ? WHERE gate_eval_id = ?",
            (1, "eval-560"),
        )
        conn.commit()

    with pytest.raises(SloValidationError) as exc_tamper_db:
        store.get_gate_evaluation(tenant_id="tenant-alpha", gate_eval_id="eval-560")
    assert exc_tamper_db.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "slo_burn_rate_gate.py"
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
