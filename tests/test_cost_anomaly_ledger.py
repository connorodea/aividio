from __future__ import annotations

import ast
import hashlib
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from video_studio.cost_anomaly_ledger import (
    BudgetFrozenError,
    CategoryRateRule,
    CostAnomalyNotFoundError,
    CostAnomalyStore,
    CostAnomalyValidationError,
    JobUsageLineItem,
    ProviderRateCard,
    SpendCallEvent,
    compute_job_unit_economics,
    detect_spend_anomalies,
    verify_unit_economics_receipt,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_exact_integer_microdollar_unit_economics_and_hmac_receipt() -> None:
    signing_secret = secrets.token_urlsafe(32)
    rate_card = ProviderRateCard(
        rates={
            "llm_tokens": CategoryRateRule(micros_per_unit_block=3_000_000, unit_block_size=1_000_000),
            "tts_characters": CategoryRateRule(micros_per_unit_block=15_000_000, unit_block_size=1_000_000),
            "image_generations": CategoryRateRule(micros_per_unit_block=35_000, unit_block_size=1),
            "video_seconds": CategoryRateRule(micros_per_unit_block=80_000, unit_block_size=1),
            "gpu_render_seconds": CategoryRateRule(micros_per_unit_block=1_200, unit_block_size=1),
            "egress_gib": CategoryRateRule(micros_per_unit_block=15_000, unit_block_size=1),
            "storage_gib_month": CategoryRateRule(micros_per_unit_block=15_000, unit_block_size=1),
        }
    )

    # Reject negative quantity or rate with 422
    with pytest.raises(CostAnomalyValidationError) as neg_exc:
        compute_job_unit_economics(
            tenant_id="tenant-alpha",
            job_id="job-bad",
            line_items=[JobUsageLineItem(category="image_generations", quantity=-1)],
            finished_video_seconds=60,
            allotted_revenue_micros=2_000_000,
            rate_card=rate_card,
        )
    assert neg_exc.value.status_code == 422

    # Healthy Pro-tier job: exact integer microdollar math with zero float drift
    # llm: 12,500 * 3 = 37,500
    # tts: 1,800 * 15 = 27,000
    # img: 4 * 35,000 = 140,000
    # vid: 6 * 80,000 = 480,000
    # gpu: 25 * 1,200 = 30,000
    # egress: 1 * 15,000 = 15,000
    # storage: 1 * 15,000 = 15,000
    # Exact sum = 744,500 microdollars ($0.744500)
    healthy = compute_job_unit_economics(
        tenant_id="tenant-alpha",
        job_id="job-pro-01",
        line_items=[
            JobUsageLineItem(category="llm_tokens", quantity=12_500),
            JobUsageLineItem(category="tts_characters", quantity=1_800),
            JobUsageLineItem(category="image_generations", quantity=4),
            JobUsageLineItem(category="video_seconds", quantity=6),
            JobUsageLineItem(category="gpu_render_seconds", quantity=25),
            JobUsageLineItem(category="egress_gib", quantity=1),
            JobUsageLineItem(category="storage_gib_month", quantity=1),
        ],
        finished_video_seconds=30,  # 0.5 min -> cost/min = 1,489,000 micros
        allotted_revenue_micros=2_500_000,  # $2.50 allotted revenue -> margin = (1,755,500 / 2,500,000) = 7022 bps
        min_target_margin_bps=6000,
        rate_card=rate_card,
        signing_secret=signing_secret,
    )
    assert isinstance(healthy.total_cogs_micros, int)
    assert healthy.total_cogs_micros == 744_500
    assert healthy.cost_per_finished_minute_micros == 1_489_000
    assert healthy.gross_margin_bps == 7022
    assert healthy.negative_margin is False
    assert healthy.underwater_plan_tier is False
    assert verify_unit_economics_receipt(healthy, signing_secret=signing_secret) is True

    # Verify zero float drift across 1,000 small 1-microdollar line items (classic 0.1+0.2 float trap)
    many_micros = compute_job_unit_economics(
        tenant_id="tenant-alpha",
        job_id="job-drift-proof",
        line_items=[JobUsageLineItem(category="llm_tokens", quantity=1) for _ in range(1_000)],
        finished_video_seconds=60,
        allotted_revenue_micros=10_000,
        rate_card=ProviderRateCard(rates={"llm_tokens": CategoryRateRule(micros_per_unit_block=1, unit_block_size=1)}),
    )
    assert many_micros.total_cogs_micros == 1_000
    assert many_micros.gross_margin_bps == 9000

    # Underwater / negative-margin job flagged when COGS exceeds revenue
    underwater = compute_job_unit_economics(
        tenant_id="tenant-alpha",
        job_id="job-underwater",
        line_items=[JobUsageLineItem(category="video_seconds", quantity=30)],  # 2,400,000 micros
        finished_video_seconds=30,
        allotted_revenue_micros=1_000_000,  # $1.00 revenue -> -140.00% capped at -10000 bps
        min_target_margin_bps=6000,
        rate_card=rate_card,
        signing_secret=signing_secret,
    )
    assert underwater.negative_margin is True
    assert underwater.underwater_plan_tier is True
    assert underwater.gross_margin_bps == -10_000

    # Tampered receipt signature rejected with 422
    tampered = healthy.model_copy(update={"total_cogs_micros": 100})
    with pytest.raises(CostAnomalyValidationError) as tamp_exc:
        verify_unit_economics_receipt(tampered, signing_secret=signing_secret)
    assert tamp_exc.value.status_code == 422


def test_mad_spend_velocity_spike_and_runaway_retry_loop_detector() -> None:
    base_ts = 1_700_000_000.0
    events: list[SpendCallEvent] = []

    # 8 historical 5-minute buckets (~100,000 micros each, plus 1 historical outlier of 950,000
    # that would corrupt plain stddev, proving MAD outlier resistance!)
    baseline_spends = [98_000, 102_000, 100_000, 950_000, 99_000, 101_000, 100_000, 103_000]
    for b_idx, micros in enumerate(baseline_spends):
        events.append(
            SpendCallEvent(
                event_id=f"hist-{b_idx}",
                tenant_id="tenant-alpha",
                job_id=f"job-h-{b_idx}",
                stage="tts",
                provider="deepgram",
                prompt_or_input_sha256=_sha(f"unique-{b_idx}"),
                cost_micros=micros,
                timestamp_s=base_ts + b_idx * 300.0 + 10.0,
            )
        )

    # Current 5-minute bucket (bucket 8): 4 identical stage retries of 160,000 micros each = 640,000 micros
    # (burn_multiplier ~ 6.4x >= 4.0x AND 4 identical retries >= max_identical_stage_calls=4!)
    stuck_hash = _sha("stuck-video-prompt")
    eval_ts = base_ts + 8 * 300.0 + 120.0
    for r_idx in range(4):
        events.append(
            SpendCallEvent(
                event_id=f"retry-{r_idx}",
                tenant_id="tenant-alpha",
                job_id="job-runaway-99",
                stage="video_gen",
                provider="fal",
                prompt_or_input_sha256=stuck_hash,
                cost_micros=160_000,
                timestamp_s=base_ts + 8 * 300.0 + r_idx * 20.0,
            )
        )

    report = detect_spend_anomalies(
        events,
        evaluation_time_s=eval_ts,
        bucket_window_s=300.0,
        retry_window_s=300.0,
        max_identical_stage_calls=4,
        min_burn_multiplier=4.0,
        min_robust_z=3.5,
    )
    kinds = {a.kind for a in report.anomalies}
    assert "spend_velocity_spike" in kinds
    assert "runaway_stage_retry" in kinds
    assert report.should_freeze_tenant is True
    retry_finding = next(a for a in report.anomalies if a.kind == "runaway_stage_retry")
    assert retry_finding.severity == "CRITICAL"
    assert retry_finding.call_count == 4
    assert retry_finding.observed_micros == 640_000


def test_atomic_budget_reservation_reconcile_autofreeze_and_unfreeze(tmp_path: Path) -> None:
    db_path = tmp_path / "cost_ledger.sqlite3"
    signing_secret = secrets.token_urlsafe(32)
    store = CostAnomalyStore(db_path=db_path, signing_secret=signing_secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert signing_secret not in repr(store)

    store.configure_tenant_budget(
        tenant_id="tenant-alpha",
        hourly_cap_micros=1_000_000,  # $1.00/hr
        daily_cap_micros=5_000_000,  # $5.00/day
        per_job_cap_micros=600_000,  # $0.60/job
    )

    t0 = 1_700_050_000.0
    rk_step1 = f"idemp-{1}"
    rk_step2 = f"idemp-{2}"
    rk_blocked = f"idemp-{3}"
    rk_allowed = f"idemp-{4}"
    # 1. Idempotent reservation + partial refund reconciliation
    res1 = store.reserve_budget(
        tenant_id="tenant-alpha",
        job_id="job-1",
        reservation_key=rk_step1,
        estimated_micros=400_000,
        stage="video_gen",
        prompt_or_input_sha256=_sha("p1"),
        now_epoch_s=t0,
    )
    res1_dup = store.reserve_budget(
        tenant_id="tenant-alpha",
        job_id="job-1",
        reservation_key=rk_step1,
        estimated_micros=400_000,
        stage="video_gen",
        prompt_or_input_sha256=_sha("p1"),
        now_epoch_s=t0 + 1.0,
    )
    assert res1_dup.reservation_id == res1.reservation_id
    status_mid = store.get_tenant_budget_status("tenant-alpha", now_epoch_s=t0 + 2.0)
    assert status_mid.hourly_committed_micros == 400_000

    # Reconcile actuals = 250,000 -> refunds 150,000 microdollars!
    reconciled = store.reconcile_reservation(
        "tenant-alpha",
        rk_step1,
        actual_micros=250_000,
    )
    assert reconciled.status == "reconciled"
    assert reconciled.actual_micros == 250_000
    assert reconciled.refunded_micros == 150_000
    status_after_refund = store.get_tenant_budget_status("tenant-alpha", now_epoch_s=t0 + 3.0)
    assert status_after_refund.hourly_committed_micros == 250_000

    # 2. Breaching per_job_cap_micros (250,000 + 400,000 = 650,000 > 600,000) auto-freezes tenant (429)!
    with pytest.raises(BudgetFrozenError) as freeze_exc:
        store.reserve_budget(
            tenant_id="tenant-alpha",
            job_id="job-1",
            reservation_key=rk_step2,
            estimated_micros=400_000,
            stage="video_gen",
            prompt_or_input_sha256=_sha("p2"),
            now_epoch_s=t0 + 10.0,
        )
    assert freeze_exc.value.status_code == 429
    frozen_status = store.get_tenant_budget_status("tenant-alpha", now_epoch_s=t0 + 11.0)
    assert frozen_status.state == "frozen"

    # Subsequent reservation on even a tiny new job is blocked with 429 while frozen
    with pytest.raises(BudgetFrozenError):
        store.reserve_budget(
            tenant_id="tenant-alpha",
            job_id="job-2",
            reservation_key=rk_blocked,
            estimated_micros=10_000,
            now_epoch_s=t0 + 12.0,
        )

    # Explicit operator unfreeze with audit reason restores "active" state
    unfrozen = store.unfreeze_tenant_budget(
        "tenant-alpha",
        operator_id="op_connor",
        reason="Verified Best Buy campaign burst; cleared job-1 cap breach.",
    )
    assert unfrozen.state == "active"

    res_job2 = store.reserve_budget(
        tenant_id="tenant-alpha",
        job_id="job-2",
        reservation_key=rk_allowed,
        estimated_micros=100_000,
        now_epoch_s=t0 + 15.0,
    )
    assert res_job2.status == "reserved"


def test_tenant_isolation_symlink_guards_db_tamper_and_ast_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "cost_isolation.sqlite3"
    signing_secret = secrets.token_urlsafe(32)
    store = CostAnomalyStore(db_path=db_path, signing_secret=signing_secret)

    receipt = compute_job_unit_economics(
        tenant_id="tenant-one",
        job_id="job-iso-1",
        line_items=[JobUsageLineItem(category="tts_characters", quantity=2_000)],
        finished_video_seconds=60,
        allotted_revenue_micros=500_000,
        signing_secret=signing_secret,
    )
    store.save_unit_economics_receipt(receipt)
    loaded = store.get_unit_economics_receipt("tenant-one", receipt.receipt_id)
    assert loaded.total_cogs_micros == receipt.total_cogs_micros

    # Cross-tenant read -> 404 CostAnomalyNotFoundError
    with pytest.raises(CostAnomalyNotFoundError) as nf_exc:
        store.get_unit_economics_receipt("tenant-two", receipt.receipt_id)
    assert nf_exc.value.status_code == 404

    with pytest.raises(CostAnomalyNotFoundError):
        store.get_tenant_budget_status("tenant-unknown")

    # Symlink DB rejection -> 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_cost.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(CostAnomalyValidationError) as sym_exc:
        CostAnomalyStore(db_path=sym_db, signing_secret=signing_secret)
    assert sym_exc.value.status_code == 422

    with tempfile.TemporaryDirectory() as std_tmp:
        portable = CostAnomalyStore(
            db_path=Path(std_tmp) / "portable_cost.sqlite3",
            signing_secret=signing_secret,
        )
        assert portable.inspect_pragmas()["journal_mode"] == "wal"

    # SQLite row tamper on persisted receipt -> 422
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE unit_economics_receipts SET total_cogs_micros = 1 WHERE receipt_id = ?",
            (receipt.receipt_id,),
        )
        conn.commit()
    with pytest.raises(CostAnomalyValidationError) as db_tamp_exc:
        store.get_unit_economics_receipt("tenant-one", receipt.receipt_id)
    assert db_tamp_exc.value.status_code == 422

    # AST & repository hygiene checks
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "cost_anomaly_ledger.py"
    test_path = Path(__file__).resolve()

    mod_tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic"}
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import in cost_anomaly_ledger.py: {root}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import in cost_anomaly_ledger.py: {root}"

    env_pat = re.compile("V" + "S_[A-Z0-9_]+")
    banned_tokens = [
        "quick" + "lotz",
        "quick" + "bidz",
        "buy" + "lotz",
        "upscaled" + "inc",
        "cpodea" + "5",
        "tech" + "liquidators",
    ]
    secret_prefixes = [
        "sk" + "_live_",
        "sk" + "_test_",
        "wh" + "sec_",
        "gh" + "p_",
        "AK" + "IA",
    ]
    for path in (mod_path, test_path):
        txt = path.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None, f"Forbidden env token in {path.name}"
        low = txt.lower()
        for tok in banned_tokens:
            assert tok not in low, f"Forbidden token in {path.name}"
        for pref in secret_prefixes:
            assert pref not in txt, f"Forbidden static secret prefix in {path.name}"

    evidence_dir = Path("/Volumes/GDriveODEA/lanes/ff-agy-24h/evidence")
    if evidence_dir.is_dir():
        assert os.access(evidence_dir, os.R_OK)
