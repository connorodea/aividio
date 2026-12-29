from __future__ import annotations

import ast
import json
import re
import secrets
import sqlite3
from pathlib import Path

import pytest

from video_studio.stripe_webhook_reconciler import (
    BillingEventConflictError,
    BillingReconcilerStore,
    BillingTenantNotFoundError,
    BillingValidationError,
    BillingWebhookAuthError,
    BillingWebhookEvent,
    ProviderSubscriptionSnapshot,
    build_stripe_signature_header,
    reconcile_subscription_snapshots,
    verify_billing_webhook_signature,
    verify_reconciliation_receipt,
)


def _make_runtime_webhook_material() -> str:
    prefix = "".join(("wh", "sec", "_"))
    return f"{prefix}{secrets.token_hex(20)}"


def test_dual_secret_stripe_signature_verifier_replay_future_skew_and_rotation() -> None:
    active_mat = _make_runtime_webhook_material()
    prev_mat = _make_runtime_webhook_material()
    unrelated_mat = _make_runtime_webhook_material()

    raw_body = json.dumps(
        {"id": "evt_sig_001", "type": "invoice.paid", "created": 1_762_000_100},
        separators=(",", ":"),
    ).encode("utf-8")
    now_s = 1_762_000_120

    # 1. Valid signature with active key
    hdr_active = build_stripe_signature_header(
        raw_body,
        timestamp_s=1_762_000_100,
        signing_material=active_mat,
    )
    env1 = verify_billing_webhook_signature(
        raw_body,
        hdr_active,
        now_unix_s=now_s,
        active_signing_material=active_mat,
        previous_signing_material=prev_mat,
    )
    assert env1.matched_key_slot == "active"
    assert env1.timestamp_s == 1_762_000_100

    # 2. Dual-header rotation: signed by previous rotated key + another v1 entry -> accepted as "previous"
    hdr_rotated = build_stripe_signature_header(
        raw_body,
        timestamp_s=1_762_000_110,
        signing_material=unrelated_mat,
        extra_signing_materials=(prev_mat,),
    )
    env2 = verify_billing_webhook_signature(
        raw_body,
        hdr_rotated,
        now_unix_s=now_s,
        active_signing_material=active_mat,
        previous_signing_material=prev_mat,
    )
    assert env2.matched_key_slot == "previous"
    assert env2.signature_count == 2

    # 3. Stale replay beyond tolerance_s=300 -> 401 BillingWebhookAuthError
    hdr_stale = build_stripe_signature_header(
        raw_body,
        timestamp_s=now_s - 301,
        signing_material=active_mat,
    )
    with pytest.raises(BillingWebhookAuthError) as exc_stale:
        verify_billing_webhook_signature(
            raw_body,
            hdr_stale,
            now_unix_s=now_s,
            active_signing_material=active_mat,
            tolerance_s=300,
        )
    assert exc_stale.value.status_code == 401

    # 4. Future timestamp beyond max_future_skew_s=60 -> 401 BillingWebhookAuthError
    hdr_future = build_stripe_signature_header(
        raw_body,
        timestamp_s=now_s + 61,
        signing_material=active_mat,
    )
    with pytest.raises(BillingWebhookAuthError) as exc_future:
        verify_billing_webhook_signature(
            raw_body,
            hdr_future,
            now_unix_s=now_s,
            active_signing_material=active_mat,
            max_future_skew_s=60,
        )
    assert exc_future.value.status_code == 401

    # 5. Tampered raw bytes (even whitespace change) -> 401 BillingWebhookAuthError
    with pytest.raises(BillingWebhookAuthError) as exc_tamper:
        verify_billing_webhook_signature(
            raw_body + b" ",
            hdr_active,
            now_unix_s=now_s,
            active_signing_material=active_mat,
        )
    assert exc_tamper.value.status_code == 401


def test_out_of_order_state_machine_and_dispute_freeze_guard(tmp_path: Path) -> None:
    receipt_mat = secrets.token_bytes(32)
    store = BillingReconcilerStore(
        tmp_path / "billing_state.sqlite3",
        signing_material=receipt_mat,
    )

    # Apply newer active invoice.paid first (t=2000)
    paid_evt = BillingWebhookEvent(
        provider_event_id="evt_paid_2000",
        event_type="invoice.paid",
        tenant_id="tenant_alpha",
        provider_customer_id="cus_alpha_01",
        provider_subscription_id="sub_alpha_01",
        provider_created_ts=2000,
        subscription_status="active",
        plan_code="studio_scale",
        period_start_ts=1900,
        period_end_ts=4900,
        invoice_id="in_cycle_01",
        cycle_credits=1200,
    )
    out_paid = store.apply_subscription_webhook_event(paid_evt)
    assert out_paid.disposition == "applied"
    assert out_paid.subscription.status == "active"
    assert out_paid.credits_granted == 1200

    # Delayed older checkout/past_due webhook (t=1500 < 2000) must NOT regress active state!
    delayed_old = BillingWebhookEvent(
        provider_event_id="evt_delayed_1500",
        event_type="invoice.payment_failed",
        tenant_id="tenant_alpha",
        provider_customer_id="cus_alpha_01",
        provider_subscription_id="sub_alpha_01",
        provider_created_ts=1500,
        subscription_status="past_due",
        plan_code="studio_scale",
        period_start_ts=1000,
        period_end_ts=1900,
    )
    out_stale = store.apply_subscription_webhook_event(delayed_old)
    assert out_stale.disposition == "ignored_stale_out_of_order"
    assert out_stale.subscription.status == "active"
    assert out_stale.subscription.period_end_ts == 4900

    # Chargeback dispute arrives at t=2500 -> transitions to disputed_frozen & entitlement_frozen=True
    dispute_evt = BillingWebhookEvent(
        provider_event_id="evt_dispute_2500",
        event_type="charge.dispute.created",
        tenant_id="tenant_alpha",
        provider_customer_id="cus_alpha_01",
        provider_subscription_id="sub_alpha_01",
        provider_created_ts=2500,
        dispute_id="dp_001",
        clawback_credits=400,
    )
    out_disp = store.apply_subscription_webhook_event(dispute_evt)
    assert out_disp.disposition == "applied"
    assert out_disp.subscription.status == "disputed_frozen"
    assert out_disp.subscription.entitlement_frozen is True

    # Ordinary customer.subscription.updated at t=2600 (> 2500) CANNOT auto-clear disputed_frozen!
    upd_evt = BillingWebhookEvent(
        provider_event_id="evt_sub_upd_2600",
        event_type="customer.subscription.updated",
        tenant_id="tenant_alpha",
        provider_customer_id="cus_alpha_01",
        provider_subscription_id="sub_alpha_01",
        provider_created_ts=2600,
        subscription_status="active",
        plan_code="studio_scale",
        period_start_ts=1900,
        period_end_ts=5000,
    )
    out_upd = store.apply_subscription_webhook_event(upd_evt)
    assert out_upd.subscription.status == "disputed_frozen"
    assert out_upd.subscription.entitlement_frozen is True

    # Explicit operator dispute resolution clears disputed_frozen cleanly
    unfrozen = store.resolve_dispute_operator(
        tenant_id="tenant_alpha",
        provider_subscription_id="sub_alpha_01",
        dispute_id="dp_001",
        resolution="won_unfreeze",
        restored_status="active",
        operator_note="Issuer closed dispute in merchant favor",
    )
    assert unfrozen.status == "active"
    assert unfrozen.entitlement_frozen is False


def test_idempotent_event_dedup_conflict_and_integer_credit_clawback_deficit(
    tmp_path: Path,
) -> None:
    receipt_mat = secrets.token_bytes(32)
    store = BillingReconcilerStore(
        tmp_path / "billing_credits.sqlite3",
        signing_material=receipt_mat,
    )

    paid = BillingWebhookEvent(
        provider_event_id="evt_grant_100",
        event_type="invoice.paid",
        tenant_id="tenant_ledger",
        provider_customer_id="cus_ledger_01",
        provider_subscription_id="sub_ledger_01",
        provider_created_ts=1000,
        subscription_status="active",
        period_start_ts=1000,
        period_end_ts=4000,
        invoice_id="in_1000",
        cycle_credits=1000,
    )
    first = store.apply_subscription_webhook_event(paid)
    assert first.disposition == "applied"
    assert first.credits_granted == 1000
    assert first.ledger.available_credits == 1000
    assert first.ledger.negative_clawback_deficit == 0

    # Exact duplicate retry of provider_event_id -> duplicate_noop, same receipt, zero double-grant
    retry = store.apply_subscription_webhook_event(paid)
    assert retry.disposition == "duplicate_noop"
    assert retry.credits_granted == 0
    assert retry.event_receipt_signature == first.event_receipt_signature
    assert retry.ledger.available_credits == 1000

    # Same provider_event_id with mutated payload -> 409 BillingEventConflictError
    mutated = paid.model_copy(update={"cycle_credits": 5000})
    with pytest.raises(BillingEventConflictError) as exc_conf:
        store.apply_subscription_webhook_event(mutated)
    assert exc_conf.value.status_code == 409

    # Different provider_event_id on same (subscription_id, period_start_ts, invoice_id) -> grant deduped!
    second_evt_same_invoice = BillingWebhookEvent(
        provider_event_id="evt_grant_101_reemit",
        event_type="invoice.paid",
        tenant_id="tenant_ledger",
        provider_customer_id="cus_ledger_01",
        provider_subscription_id="sub_ledger_01",
        provider_created_ts=1005,
        subscription_status="active",
        period_start_ts=1000,
        period_end_ts=4000,
        invoice_id="in_1000",
        cycle_credits=1000,
    )
    reemit_out = store.apply_subscription_webhook_event(second_evt_same_invoice)
    assert reemit_out.credits_granted == 0
    assert reemit_out.ledger.available_credits == 1000

    # Tenant reserves 200 (settles 150, releases 50) + spends 500 = 650 total spent (350 available)
    held = store.reserve_credits(
        tenant_id="tenant_ledger",
        provider_subscription_id="sub_ledger_01",
        amount=200,
    )
    assert held.available_credits == 800
    assert held.reserved_credits == 200
    settled = store.settle_reserved_credits(
        tenant_id="tenant_ledger",
        provider_subscription_id="sub_ledger_01",
        reserved_amount=200,
        consumed_amount=150,
    )
    assert settled.available_credits == 850
    assert settled.reserved_credits == 0

    after_spend = store.consume_credits(
        tenant_id="tenant_ledger",
        provider_subscription_id="sub_ledger_01",
        amount=500,
        usage_id="render_job_01",
    )
    assert after_spend.available_credits == 350
    assert isinstance(after_spend.available_credits, int)

    # Full 1000-credit refund arrives: claws back 350 available -> 0, records 650 in negative_clawback_deficit!
    refund_evt = BillingWebhookEvent(
        provider_event_id="evt_refund_200",
        event_type="charge.refunded",
        tenant_id="tenant_ledger",
        provider_customer_id="cus_ledger_01",
        provider_subscription_id="sub_ledger_01",
        provider_created_ts=1200,
        charge_id="ch_1000",
        clawback_credits=1000,
    )
    ref_out = store.apply_subscription_webhook_event(refund_evt)
    assert ref_out.credits_clawed_back_from_available == 350
    assert ref_out.deficit_recorded == 650
    assert ref_out.ledger.available_credits == 0
    assert ref_out.ledger.negative_clawback_deficit == 650

    # Float credit injection rejected with 422
    with pytest.raises(BillingValidationError) as exc_float:
        BillingWebhookEvent(
            provider_event_id="evt_bad_float",
            event_type="invoice.paid",
            tenant_id="tenant_ledger",
            provider_customer_id="cus_ledger_01",
            provider_subscription_id="sub_ledger_01",
            provider_created_ts=1300,
            cycle_credits=12.5,  # type: ignore[arg-type]
        )
    assert exc_float.value.status_code == 422


def test_snapshot_drift_reconciler_sqlite_wal_tenant_isolation_and_tamper_guards(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    db_file = tmp_path / "reconciler.sqlite3"
    store = BillingReconcilerStore(db_file, signing_material=hmac_mat)

    assert hmac_mat.hex() not in repr(store)
    assert hmac_mat.hex() not in str(store)

    pragmas = store.inspect_pragmas()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    # Seed 5 local subscriptions for tenant_rec to cover every drift classification:
    # 1. sub_sync: matches provider completely including paid invoice grant -> in_sync
    store.apply_subscription_webhook_event(
        BillingWebhookEvent(
            provider_event_id="evt_seed_sync",
            event_type="invoice.paid",
            tenant_id="tenant_rec",
            provider_customer_id="cus_1",
            provider_subscription_id="sub_sync",
            provider_created_ts=1000,
            subscription_status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
            invoice_id="in_sync_1",
            cycle_credits=500,
        )
    )
    # 2. sub_status_drift: local active, provider past_due -> status_mismatch
    store.apply_subscription_webhook_event(
        BillingWebhookEvent(
            provider_event_id="evt_seed_status",
            event_type="checkout.session.completed",
            tenant_id="tenant_rec",
            provider_customer_id="cus_2",
            provider_subscription_id="sub_status_drift",
            provider_created_ts=1000,
            subscription_status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
        )
    )
    # 3. sub_period_drift: local period_end_ts=4000, provider period_end_ts=7000 -> period_end_drift
    store.apply_subscription_webhook_event(
        BillingWebhookEvent(
            provider_event_id="evt_seed_period",
            event_type="checkout.session.completed",
            tenant_id="tenant_rec",
            provider_customer_id="cus_3",
            provider_subscription_id="sub_period_drift",
            provider_created_ts=1000,
            subscription_status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
        )
    )
    # 4. sub_missing_grant: local active via checkout, provider has paid invoice in_ungranted_4 -> credit_grant_missing
    store.apply_subscription_webhook_event(
        BillingWebhookEvent(
            provider_event_id="evt_seed_nogrant",
            event_type="checkout.session.completed",
            tenant_id="tenant_rec",
            provider_customer_id="cus_4",
            provider_subscription_id="sub_missing_grant",
            provider_created_ts=1000,
            subscription_status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
        )
    )
    # 5. sub_orphan_local: exists locally, absent from provider snapshot -> missing_in_provider
    store.apply_subscription_webhook_event(
        BillingWebhookEvent(
            provider_event_id="evt_seed_orphan",
            event_type="checkout.session.completed",
            tenant_id="tenant_rec",
            provider_customer_id="cus_5",
            provider_subscription_id="sub_orphan_local",
            provider_created_ts=1000,
            subscription_status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
        )
    )

    provider_rows = (
        ProviderSubscriptionSnapshot(
            provider_subscription_id="sub_sync",
            provider_customer_id="cus_1",
            status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
            latest_paid_invoice_id="in_sync_1",
            expected_cycle_credits=500,
        ),
        ProviderSubscriptionSnapshot(
            provider_subscription_id="sub_status_drift",
            provider_customer_id="cus_2",
            status="past_due",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
        ),
        ProviderSubscriptionSnapshot(
            provider_subscription_id="sub_period_drift",
            provider_customer_id="cus_3",
            status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=7000,
        ),
        ProviderSubscriptionSnapshot(
            provider_subscription_id="sub_missing_grant",
            provider_customer_id="cus_4",
            status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
            latest_paid_invoice_id="in_ungranted_4",
            expected_cycle_credits=800,
        ),
        ProviderSubscriptionSnapshot(
            provider_subscription_id="sub_missing_local",
            provider_customer_id="cus_6",
            status="active",
            plan_code="pro",
            period_start_ts=1000,
            period_end_ts=4000,
            latest_paid_invoice_id="in_new_6",
            expected_cycle_credits=500,
        ),
    )

    report = store.reconcile_tenant_subscriptions(
        tenant_id="tenant_rec",
        provider_snapshots=provider_rows,
    )
    assert verify_reconciliation_receipt(report.receipt, signing_material=hmac_mat) is True

    by_sub = {f.provider_subscription_id: f for f in report.findings}
    assert by_sub["sub_sync"].drift_category == "in_sync"
    assert by_sub["sub_status_drift"].drift_category == "status_mismatch"
    assert by_sub["sub_period_drift"].drift_category == "period_end_drift"
    assert by_sub["sub_missing_grant"].drift_category == "credit_grant_missing"
    assert by_sub["sub_orphan_local"].drift_category == "missing_in_provider"
    assert by_sub["sub_missing_local"].drift_category == "missing_locally"

    # Also test pure function reconcile_subscription_snapshots directly
    pure_report = reconcile_subscription_snapshots(
        tenant_id="tenant_rec",
        local_subscriptions=store.list_subscriptions(tenant_id="tenant_rec"),
        provider_snapshots=provider_rows,
        granted_invoice_keys=store.list_granted_invoice_keys(tenant_id="tenant_rec"),
        signing_material=hmac_mat,
    )
    assert verify_reconciliation_receipt(pure_report.receipt, signing_material=hmac_mat) is True

    # Tampered receipt -> 422
    tampered = report.receipt.model_copy(update={"checked_count": 999})
    with pytest.raises(BillingValidationError) as exc_tamper:
        verify_reconciliation_receipt(tampered, signing_material=hmac_mat)
    assert exc_tamper.value.status_code == 422

    # Strict 404 cross-tenant isolation
    with pytest.raises(BillingTenantNotFoundError) as exc_iso:
        store.get_subscription(
            tenant_id="other_tenant",
            provider_subscription_id="sub_sync",
        )
    assert exc_iso.value.status_code == 404

    with pytest.raises(BillingTenantNotFoundError) as exc_run_iso:
        store.get_reconciliation_run(
            tenant_id="other_tenant",
            run_id=report.run_id,
        )
    assert exc_run_iso.value.status_code == 404

    # DB tamper on stored reconciliation run -> 422
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE billing_reconciliation_runs SET receipt_signature_hex = ? WHERE run_id = ?",
            ("a" * 64, report.run_id),
        )
        conn.commit()
    with pytest.raises(BillingValidationError) as exc_db_tamper:
        store.get_reconciliation_run(tenant_id="tenant_rec", run_id=report.run_id)
    assert exc_db_tamper.value.status_code == 422

    # Symlink DB path -> 422
    symlink_db = tmp_path / "symlink_billing.sqlite3"
    symlink_db.symlink_to(db_file)
    with pytest.raises(BillingValidationError) as exc_sym:
        BillingReconcilerStore(symlink_db, signing_material=hmac_mat)
    assert exc_sym.value.status_code == 422


def test_module_ast_and_secret_hygiene_invariants() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "stripe_webhook_reconciler.py"
    test_path = Path(__file__).resolve()

    src_text = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text, filename=str(mod_path))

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
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned_roots

    env_prefix = "V" + "S_"
    env_pat = re.compile(rf"\b{env_prefix}[A-Z0-9_]+\b")
    forbidden_prefixes = (
        "".join(("wh", "sec", "_")),
        "".join(("sk", "_live_")),
        "".join(("sk", "_test_")),
    )
    for p in (mod_path, test_path):
        txt = p.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None
        for pref in forbidden_prefixes:
            assert pref not in txt
