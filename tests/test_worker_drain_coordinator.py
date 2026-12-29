from __future__ import annotations

import ast
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from video_studio.worker_drain_coordinator import (
    DrainIdempotencyConflictError,
    DrainQuorumViolationError,
    DrainSigningKey,
    FleetQuorumPolicy,
    InflightJobSpec,
    StaleWorkerLeaseError,
    WorkerCordonedError,
    WorkerDrainNotFoundError,
    WorkerDrainStore,
    WorkerDrainValidationError,
    admit_job_on_worker,
    claim_handed_off_lease,
    cordon_worker_for_drain,
    execute_lease_handoff,
    plan_inflight_lease_drain_actions,
    verify_drain_clearance_receipt,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def test_cordon_quorum_gate_and_admission_rejection_503(tmp_path: Path) -> None:
    store = WorkerDrainStore(tmp_path / "drain_quorum.sqlite3")
    policy = FleetQuorumPolicy(
        min_active_workers=3,
        max_concurrent_draining_pct=0.34,
        flush_safety_margin_s=12.0,
    )
    for idx in range(1, 5):
        store.register_worker(
            tenant_id="tenant_render_prod",
            cluster_id="cluster_us_west",
            worker_id=f"worker_{idx:02d}",
            registered_at_ts=1_000.0,
        )

    # Admit an active job on worker_01 before SIGTERM arrives
    lease_1 = admit_job_on_worker(
        store,
        tenant_id="tenant_render_prod",
        cluster_id="cluster_us_west",
        worker_id="worker_01",
        job=InflightJobSpec(
            job_id="job_mux_near_done",
            attempt_count=1,
            current_stage_index=3,
            stage_name="ffmpeg_final_mux",
            is_preemptible=False,
            estimated_remaining_stage_s=18.0,
            completed_stage_artifact_sha256s=(_sha("s0"), _sha("s1"), _sha("s2")),
        ),
    )
    assert lease_1.lease_epoch == 1

    # Cordon worker_01 (1 of 4 = 25% <= 34%, remaining ACTIVE = 3 >= min_active_workers=3)
    idem_c1 = "cordon01"
    node_1 = cordon_worker_for_drain(
        store,
        tenant_id="tenant_render_prod",
        cluster_id="cluster_us_west",
        worker_id="worker_01",
        sigterm_ts=1_050.0,
        grace_period_s=60.0,
        drain_reason="rolling_deploy_v0_7",
        policy=policy,
        idempotency_key=idem_c1,
    )
    assert node_1.state == "CORDONED_DRAINING"

    # Idempotent replay returns identical cordoned state; different payload raises 409
    replay_1 = cordon_worker_for_drain(
        store,
        tenant_id="tenant_render_prod",
        cluster_id="cluster_us_west",
        worker_id="worker_01",
        sigterm_ts=1_050.0,
        grace_period_s=60.0,
        drain_reason="rolling_deploy_v0_7",
        policy=policy,
        idempotency_key=idem_c1,
    )
    assert replay_1.state == "CORDONED_DRAINING"

    with pytest.raises(DrainIdempotencyConflictError) as idem_exc:
        cordon_worker_for_drain(
            store,
            tenant_id="tenant_render_prod",
            cluster_id="cluster_us_west",
            worker_id="worker_01",
            sigterm_ts=1_050.0,
            grace_period_s=120.0,
            drain_reason="different_deploy",
            policy=policy,
            idempotency_key=idem_c1,
        )
    assert idem_exc.value.status_code == 409

    # New job claim on cordoned worker_01 MUST immediately fail with 503 + retry_on_healthy_worker=True
    with pytest.raises(WorkerCordonedError) as cordoned_exc:
        admit_job_on_worker(
            store,
            tenant_id="tenant_render_prod",
            cluster_id="cluster_us_west",
            worker_id="worker_01",
            job=InflightJobSpec(
                job_id="job_late_arrival",
                attempt_count=0,
                current_stage_index=0,
                stage_name="tts_synthesis",
                is_preemptible=True,
                estimated_remaining_stage_s=30.0,
                completed_stage_artifact_sha256s=(),
            ),
        )
    assert cordoned_exc.value.status_code == 503
    assert cordoned_exc.value.retry_on_healthy_worker is True

    # Cordoning worker_02 concurrently (2 of 4 = 50% > 34% AND remaining ACTIVE = 2 < 3) -> 409 quorum block
    idem_c2 = "cordon02"
    with pytest.raises(DrainQuorumViolationError) as quorum_exc:
        cordon_worker_for_drain(
            store,
            tenant_id="tenant_render_prod",
            cluster_id="cluster_us_west",
            worker_id="worker_02",
            sigterm_ts=1_055.0,
            grace_period_s=60.0,
            drain_reason="rolling_deploy_v0_7",
            policy=policy,
            idempotency_key=idem_c2,
        )
    assert quorum_exc.value.status_code == 409


def test_sigterm_finish_vs_checkpoint_planner_and_epoch_fenced_handoff(tmp_path: Path) -> None:
    store = WorkerDrainStore(tmp_path / "drain_handoff.sqlite3")
    policy = FleetQuorumPolicy(
        min_active_workers=2,
        max_concurrent_draining_pct=0.34,
        flush_safety_margin_s=15.0,
    )
    for wid in ("worker_a", "worker_b", "worker_c"):
        store.register_worker(
            tenant_id="tenant_studio_x",
            cluster_id="cluster_eu_central",
            worker_id=wid,
            registered_at_ts=2_000.0,
        )

    # Job 1: Final ffmpeg mux with 18s remaining (<= available grace 45s, non-preemptible) -> FINISH_BEFORE_DEADLINE
    mux_lease = admit_job_on_worker(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        job=InflightJobSpec(
            job_id="job_fast_mux",
            attempt_count=2,
            current_stage_index=4,
            stage_name="ffmpeg_mux",
            is_preemptible=False,
            estimated_remaining_stage_s=18.0,
            completed_stage_artifact_sha256s=(_sha("a0"), _sha("a1"), _sha("a2"), _sha("a3")),
        ),
    )
    # Job 2: Heavy scene render with 95s remaining (> available grace 45s, preemptible) -> CHECKPOINT_AND_HANDOFF
    heavy_lease = admit_job_on_worker(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        job=InflightJobSpec(
            job_id="job_long_render",
            attempt_count=2,
            current_stage_index=2,
            stage_name="scene_compositing",
            is_preemptible=True,
            estimated_remaining_stage_s=95.0,
            completed_stage_artifact_sha256s=(_sha("b0"), _sha("b1")),
        ),
    )

    idem_drain_a = "draina01"
    cordon_worker_for_drain(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        sigterm_ts=2_100.0,
        grace_period_s=60.0,
        drain_reason="spot_interruption_notice",
        policy=policy,
        idempotency_key=idem_drain_a,
    )

    plan = plan_inflight_lease_drain_actions(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        flush_safety_margin_s=15.0,
        current_ts=2_100.0,
    )
    assert plan.termination_deadline_ts == pytest.approx(2_160.0)
    assert plan.available_grace_s == pytest.approx(45.0)
    by_job = {d.job_id: d for d in plan.decisions}
    assert by_job["job_fast_mux"].action == "FINISH_BEFORE_DEADLINE"
    assert by_job["job_long_render"].action == "CHECKPOINT_AND_HANDOFF"
    assert by_job["job_long_render"].preserve_retry_budget is True
    assert by_job["job_long_render"].resume_from_stage_index == 2
    assert by_job["job_long_render"].completed_stage_artifact_sha256s == (_sha("b0"), _sha("b1"))

    # Execute atomic epoch-fenced handoff for job_long_render (epoch 1 -> 2, attempt_count stays 2!)
    handoff_ticket = execute_lease_handoff(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        job_id="job_long_render",
        lease_handle=heavy_lease.lease_handle,
        lease_epoch=heavy_lease.lease_epoch,
        resume_from_stage_index=2,
        completed_stage_artifact_sha256s=(_sha("b0"), _sha("b1")),
        handoff_ts=2_104.0,
    )
    assert handoff_ticket.fenced_lease_epoch == 2
    assert handoff_ticket.attempt_count == 2
    assert handoff_ticket.preserve_retry_budget is True

    # Late write by old draining worker_a using old lease_handle / epoch 1 MUST raise 409 StaleWorkerLeaseError!
    with pytest.raises(StaleWorkerLeaseError) as stale_exc:
        store.complete_inflight_lease(
            tenant_id="tenant_studio_x",
            cluster_id="cluster_eu_central",
            worker_id="worker_a",
            job_id="job_long_render",
            lease_handle=heavy_lease.lease_handle,
            lease_epoch=heavy_lease.lease_epoch,
            completed_at_ts=2_106.0,
        )
    assert stale_exc.value.status_code == 409

    # Healthy ACTIVE worker_b claims the handed-off lease; attempt_count remains 2 (zero burned retry!)
    reclaimed = claim_handed_off_lease(
        store,
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        replacement_worker_id="worker_b",
        job_id="job_long_render",
        expected_checkpoint_sha256=handoff_ticket.checkpoint_sha256,
        claimed_at_ts=2_105.0,
    )
    assert reclaimed.worker_id == "worker_b"
    assert reclaimed.lease_epoch == 2
    assert reclaimed.attempt_count == 2
    assert reclaimed.current_stage_index == 2
    assert reclaimed.completed_stage_artifact_sha256s == (_sha("b0"), _sha("b1"))
    assert reclaimed.lease_handle != heavy_lease.lease_handle

    # Complete job_fast_mux on worker_a before deadline so active_inflight_leases == 0 on worker_a
    store.complete_inflight_lease(
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        job_id="job_fast_mux",
        lease_handle=mux_lease.lease_handle,
        lease_epoch=mux_lease.lease_epoch,
        completed_at_ts=2_118.0,
    )

    signing_key = DrainSigningKey.from_raw_bytes(
        key_id="drain-hmac-2026",
        raw_key=b"worker-drain-clearance-hmac-32b!",
    )
    assert "REDACTED" in repr(signing_key)
    assert "REDACTED" in str(signing_key)

    receipt = store.finalize_worker_drain(
        tenant_id="tenant_studio_x",
        cluster_id="cluster_eu_central",
        worker_id="worker_a",
        finalized_at_ts=2_119.0,
        signing_key=signing_key,
    )
    assert receipt.safe_to_terminate_process is True
    assert receipt.active_inflight_leases == 0
    assert receipt.completed_before_deadline_count == 1
    assert receipt.handed_off_lease_count == 1
    assert verify_drain_clearance_receipt(receipt, signing_key=signing_key) is True

    # Tampering with DrainClearanceReceipt raises 422 WorkerDrainValidationError
    tampered = receipt.model_copy(update={"handed_off_lease_count": 99})
    with pytest.raises(WorkerDrainValidationError) as tamper_exc:
        verify_drain_clearance_receipt(tampered, signing_key=signing_key)
    assert tamper_exc.value.status_code == 422


def test_premature_finalize_blocked_expired_deadline_and_store_isolation_wal_symlinks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wal_check" / "worker_drain.sqlite3"
    store = WorkerDrainStore(db_path)
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    with closing(sqlite3.connect(db_path)) as raw_conn:
        assert str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

    policy = FleetQuorumPolicy(min_active_workers=1, max_concurrent_draining_pct=0.34)
    for wid in ("w1", "w2", "w3"):
        store.register_worker(
            tenant_id="tenant_alpha",
            cluster_id="cluster_main",
            worker_id=wid,
            registered_at_ts=500.0,
        )

    admit_job_on_worker(
        store,
        tenant_id="tenant_alpha",
        cluster_id="cluster_main",
        worker_id="w1",
        job=InflightJobSpec(
            job_id="job_stuck",
            attempt_count=1,
            current_stage_index=1,
            stage_name="render_pass",
            is_preemptible=True,
            estimated_remaining_stage_s=50.0,
            completed_stage_artifact_sha256s=(_sha("p0"),),
        ),
    )
    idem_w1 = "drainw1"
    cordon_worker_for_drain(
        store,
        tenant_id="tenant_alpha",
        cluster_id="cluster_main",
        worker_id="w1",
        sigterm_ts=600.0,
        grace_period_s=30.0,
        drain_reason="node_upgrade",
        policy=policy,
        idempotency_key=idem_w1,
    )

    signing_key = DrainSigningKey.from_raw_bytes(
        key_id="drain-k1",
        raw_key=b"0123456789abcdef0123456789abcdef",
    )

    # Cannot finalize while active_inflight_leases > 0!
    with pytest.raises(WorkerDrainValidationError) as active_exc:
        store.finalize_worker_drain(
            tenant_id="tenant_alpha",
            cluster_id="cluster_main",
            worker_id="w1",
            finalized_at_ts=610.0,
            signing_key=signing_key,
        )
    assert active_exc.value.status_code == 422

    # Deadline expiry transitions worker to FORCED_DEADLINE_EXPIRED
    expired_node = store.mark_worker_deadline_expired(
        tenant_id="tenant_alpha",
        cluster_id="cluster_main",
        worker_id="w1",
        observed_at_ts=635.0,
    )
    assert expired_node.state == "FORCED_DEADLINE_EXPIRED"

    # Cross-tenant / cross-cluster lookup raises 404 WorkerDrainNotFoundError
    with pytest.raises(WorkerDrainNotFoundError) as nf_exc:
        store.get_worker_node(
            tenant_id="tenant_intruder",
            cluster_id="cluster_main",
            worker_id="w1",
        )
    assert nf_exc.value.status_code == 404

    # flush_safety_margin_s < 10.0 raises 422 WorkerDrainValidationError
    with pytest.raises(WorkerDrainValidationError) as margin_exc:
        FleetQuorumPolicy(
            min_active_workers=1,
            max_concurrent_draining_pct=0.34,
            flush_safety_margin_s=5.0,
        )
    assert margin_exc.value.status_code == 422

    # Symlink db_path raises 422 WorkerDrainValidationError
    sym_db = tmp_path / "symlink_drain.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(WorkerDrainValidationError) as sym_exc:
        WorkerDrainStore(sym_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "worker_drain_coordinator.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {
        "__future__",
        "contextlib",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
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
