"""Tests for pre-exec SIGKILL/OOM crash-loop detector, poison quarantine, and fenced replay."""

from __future__ import annotations

import ast
import contextlib
import sqlite3
from pathlib import Path

import pytest

from video_studio.poison_job_quarantine import (
    FailureSignal,
    PatchedSafeLimits,
    PoisonQuarantineStore,
    QuarantineNotFoundError,
    QuarantineReplayConflictError,
    QuarantineValidationError,
    classify_failure_disposition,
    inspect_quarantined_job,
    reap_vanished_worker_attempts,
    record_pre_exec_attempt,
    replay_quarantined_job,
    verify_quarantine_receipt,
)


def test_pre_exec_wal_claim_sigkill_and_vanished_heartbeat_auto_quarantine(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "quarantine.sqlite3"
    hmac_key = b"poison-quarantine-hmac-key-material-32b!"
    store = PoisonQuarantineStore(
        db_path=db_file,
        signing_key=hmac_key,
        key_id="dlq-v1",
        max_tenant_quarantined_jobs=5,
    )

    assert "key-material" not in repr(store)
    assert "key-material" not in str(store)
    assert "[REDACTED]" in repr(store)

    pragmas = store.pragmas_snapshot()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    toxic_payload = {
        "scene_id": "scene_corrupt_hevc",
        "source_url": "https://cdn.example.org/clips/corrupt.mov?X-Amz-Signature=sig_one",
        "codec_hint": "hevc_10bit",
    }

    # Attempt 1: pre-exec WAL claim committed before heavy stage starts, then worker dies with -9 (SIGKILL OOM)
    claim1 = record_pre_exec_attempt(
        store,
        tenant_id="tenant_alpha",
        job_id="job_oom_01",
        payload=toxic_payload,
        worker_id="worker_gpu_01",
        now_ts=1_000.0,
        max_hard_crashes=2,
    )
    assert claim1.allowed is True
    assert claim1.status == "IN_FLIGHT"
    assert claim1.hard_crash_count == 0

    exit1 = store.record_worker_exit(
        tenant_id="tenant_alpha",
        job_id="job_oom_01",
        lease_token=claim1.lease_token,
        exit_code=-9,
        now_ts=1_012.0,
        max_hard_crashes=2,
    )
    assert exit1.hard_crash_count == 1
    assert exit1.status == "CRASH_RETRYABLE"

    # Attempt 2: Celery redelivers; worker vanishes silently past heartbeat_timeout_s=30.0
    claim2 = record_pre_exec_attempt(
        store,
        tenant_id="tenant_alpha",
        job_id="job_oom_01",
        payload=toxic_payload,
        worker_id="worker_gpu_02",
        now_ts=1_020.0,
        max_hard_crashes=2,
    )
    assert claim2.allowed is True
    assert claim2.hard_crash_count == 1

    reaped = reap_vanished_worker_attempts(
        store,
        now_ts=1_060.0,
        heartbeat_timeout_s=30.0,
        max_hard_crashes=2,
    )
    assert len(reaped) == 1
    assert reaped[0].job_id == "job_oom_01"
    assert reaped[0].hard_crash_count == 2
    assert reaped[0].status == "QUARANTINED_CRASH_LOOP"
    assert reaped[0].receipt is not None
    assert verify_quarantine_receipt(reaped[0].receipt, signing_key=hmac_key) is True

    # Attempt 3: brand-new job_id carrying identical toxic payload (even with rotated presigned sig)
    # is immediately blocked by payload_fingerprint_sha256 crash count without risking a 3rd worker!
    rotated_url_payload = {
        "scene_id": "scene_corrupt_hevc",
        "source_url": "https://cdn.example.org/clips/corrupt.mov?X-Amz-Signature=sig_rotated_999",
        "codec_hint": "hevc_10bit",
    }
    claim3 = record_pre_exec_attempt(
        store,
        tenant_id="tenant_alpha",
        job_id="job_oom_duplicate_payload",
        payload=rotated_url_payload,
        worker_id="worker_gpu_03",
        now_ts=1_065.0,
        max_hard_crashes=2,
    )
    assert claim3.allowed is False
    assert claim3.status == "QUARANTINED_CRASH_LOOP"
    assert claim3.payload_fingerprint_sha256 == claim1.payload_fingerprint_sha256

    # Healthy tenant_bravo is completely isolated from tenant_alpha's poison fingerprint & quota
    bravo_claim = record_pre_exec_attempt(
        store,
        tenant_id="tenant_bravo",
        job_id="job_bravo_ok",
        payload={"scene_id": "scene_clean", "source_url": "https://cdn.example.org/clips/ok.mp4"},
        worker_id="worker_gpu_03",
        now_ts=1_066.0,
    )
    assert bravo_claim.allowed is True


def test_classify_failure_disposition_fleet_brownout_vs_deterministic_poison() -> None:
    now = 5_000.0
    # Correlated upstream_503 / redis_timeout across >= 3 distinct tenants & fingerprints in 60s window
    brownout_window = [
        FailureSignal(
            tenant_id="tenant_1",
            job_id="j1",
            payload_fingerprint_sha256="fp_aaa111",
            failure_code="upstream_503",
            occurred_ts=4_965.0,
        ),
        FailureSignal(
            tenant_id="tenant_2",
            job_id="j2",
            payload_fingerprint_sha256="fp_bbb222",
            failure_code="redis_timeout",
            occurred_ts=4_980.0,
        ),
        FailureSignal(
            tenant_id="tenant_3",
            job_id="j3",
            payload_fingerprint_sha256="fp_ccc333",
            failure_code="spot_preemption",
            occurred_ts=4_992.0,
        ),
    ]
    brownout_decision = classify_failure_disposition(
        failure_code="db_conn_reset",
        tenant_id="tenant_4",
        job_id="j4",
        payload_fingerprint_sha256="fp_ddd444",
        hard_crash_count=0,
        recent_failures=brownout_window,
        now_ts=now,
        window_s=60.0,
    )
    assert brownout_decision.disposition == "RETRY_WITH_BACKOFF"
    assert brownout_decision.is_fleet_brownout is True
    assert brownout_decision.increment_hard_crash is False
    assert brownout_decision.recommended_backoff_s > 0.0

    # Deterministic malformed input / decompression bomb -> QUARANTINE_IMMEDIATELY even during brownout
    for poison_code in ("invalid_media_container", "decompression_bomb"):
        poison_decision = classify_failure_disposition(
            failure_code=poison_code,
            tenant_id="tenant_4",
            job_id="j_bad",
            payload_fingerprint_sha256="fp_bad999",
            hard_crash_count=0,
            recent_failures=brownout_window,
            now_ts=now,
            window_s=60.0,
        )
        assert poison_decision.disposition == "QUARANTINE_IMMEDIATELY"
        assert poison_decision.is_fleet_brownout is False

    # Isolated repeated OOM/SIGKILL at threshold -> QUARANTINE_IMMEDIATELY
    oom_decision = classify_failure_disposition(
        failure_code="repeated_oom_sigkill",
        tenant_id="tenant_solo",
        job_id="j_oom",
        payload_fingerprint_sha256="fp_oom777",
        hard_crash_count=2,
        recent_failures=(),
        now_ts=now,
        window_s=60.0,
        max_hard_crashes=2,
    )
    assert oom_decision.disposition == "QUARANTINE_IMMEDIATELY"


def test_dlq_secret_scrubbing_iterdump_zero_leaks_and_fenced_operator_replay(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "dlq_replay.sqlite3"
    hmac_key = b"dlq-replay-signing-key-material-32bytes!"
    store = PoisonQuarantineStore(db_path=db_file, signing_key=hmac_key)

    # Assemble synthetic credentials dynamically so zero static secret tokens exist in source
    synth_bearer = "".join(["brr", "_cred_", "alpha987654321"])
    synth_api_cred = "".join(["api", "_cred_", "zeta123456789"])
    synth_amz_sig = "".join(["amz", "sig", "998877aabbccdd"])
    synth_url_tok = "".join(["url", "tok", "5544332211ff"])

    sensitive_payload = {
        "scene_id": "scene_4k_hdr",
        "headers": {
            "Authorization": f"Bearer {synth_bearer}",
            "X-Api-Key": synth_api_cred,
        },
        "nested": {
            "download_url": (
                f"https://storage.example.net/raw/clip.mp4?X-Amz-Signature={synth_amz_sig}"
                f"&token={synth_url_tok}&sig=inline_sig_val&key=inline_key_val&res=2160p"
            ),
            "token": synth_url_tok,
        },
    }

    c1 = record_pre_exec_attempt(
        store,
        tenant_id="tenant_sec",
        job_id="job_sec_01",
        payload=sensitive_payload,
        worker_id="w1",
        now_ts=2_000.0,
        max_hard_crashes=1,
    )
    store.record_worker_exit(
        tenant_id="tenant_sec",
        job_id="job_sec_01",
        lease_token=c1.lease_token,
        exit_code=137,
        now_ts=2_005.0,
        max_hard_crashes=1,
    )

    # Verify SQLite iterdump() contains ZERO plaintext credentials anywhere on disk
    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        full_sql_dump = "\n".join(conn.iterdump())
    for sensitive_piece in (
        synth_bearer,
        synth_api_cred,
        synth_amz_sig,
        synth_url_tok,
        "inline_sig_val",
        "inline_key_val",
    ):
        assert sensitive_piece not in full_sql_dump

    # Inspect quarantined job (and verify cross-tenant 404 isolation)
    with pytest.raises(QuarantineNotFoundError) as nf_exc:
        inspect_quarantined_job(store, tenant_id="tenant_intruder", job_id="job_sec_01")
    assert nf_exc.value.status_code == 404

    inspection = inspect_quarantined_job(store, tenant_id="tenant_sec", job_id="job_sec_01")
    assert inspection.status == "QUARANTINED_CRASH_LOOP"
    assert synth_bearer not in repr(inspection)
    assert "res=2160p" in str(inspection.sanitized_payload["nested"]["download_url"])

    # Operator replay requires valid operator_id + reason, issues fenced replay_generation=1,
    # and blocks concurrent duplicate replay with 409 QuarantineReplayConflictError!
    with pytest.raises(QuarantineValidationError):
        replay_quarantined_job(
            store,
            tenant_id="tenant_sec",
            job_id="job_sec_01",
            operator_id="op_connor",
            reason="",
        )

    grant1 = replay_quarantined_job(
        store,
        tenant_id="tenant_sec",
        job_id="job_sec_01",
        operator_id="op_connor",
        reason="Downscale 4K HDR input to 1080p with 4096MB cap",
        patched_safe_limits=PatchedSafeLimits(max_memory_mb=4096, downscale_max_px=1080),
        now_ts=2_100.0,
    )
    assert grant1.replay_generation == 1
    assert grant1.patched_safe_limits == PatchedSafeLimits(max_memory_mb=4096, downscale_max_px=1080)
    assert verify_quarantine_receipt(grant1.receipt, signing_key=hmac_key) is True

    # Concurrent duplicate replay while generation 1 is active -> 409
    with pytest.raises(QuarantineReplayConflictError) as dup_replay_exc:
        replay_quarantined_job(
            store,
            tenant_id="tenant_sec",
            job_id="job_sec_01",
            operator_id="op_other",
            reason="Duplicate concurrent click",
            now_ts=2_101.0,
        )
    assert dup_replay_exc.value.status_code == 409

    # Pre-exec claim with stale/wrong replay_generation is rejected (409), matching generation succeeds!
    with pytest.raises(QuarantineReplayConflictError):
        record_pre_exec_attempt(
            store,
            tenant_id="tenant_sec",
            job_id="job_sec_01",
            payload=sensitive_payload,
            worker_id="w2",
            now_ts=2_102.0,
            replay_generation=99,
        )

    replayed_claim = record_pre_exec_attempt(
        store,
        tenant_id="tenant_sec",
        job_id="job_sec_01",
        payload=sensitive_payload,
        worker_id="w2",
        now_ts=2_103.0,
        replay_generation=grant1.replay_generation,
    )
    assert replayed_claim.allowed is True
    assert replayed_claim.replay_generation == 1


def test_quarantine_receipt_tamper_noisy_tenant_quota_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "quota_tamper.sqlite3"
    hmac_key = b"quota-tamper-hmac-signing-key-32bytes!!"
    store = PoisonQuarantineStore(
        db_path=db_file,
        signing_key=hmac_key,
        max_tenant_quarantined_jobs=2,
    )

    # Quarantine 2 distinct poison jobs for tenant_noisy -> hits max_tenant_quarantined_jobs=2
    for idx in range(2):
        claim = record_pre_exec_attempt(
            store,
            tenant_id="tenant_noisy",
            job_id=f"job_noisy_{idx}",
            payload={"bad_blob": f"corrupt_{idx}"},
            worker_id="w_noisy",
            now_ts=3_000.0 + idx,
            max_hard_crashes=1,
        )
        store.record_worker_exit(
            tenant_id="tenant_noisy",
            job_id=f"job_noisy_{idx}",
            lease_token=claim.lease_token,
            exit_code=139,
            now_ts=3_005.0 + idx,
            max_hard_crashes=1,
        )

    metrics = store.get_tenant_metrics(tenant_id="tenant_noisy")
    assert metrics.quarantined_jobs_count == 2
    assert metrics.noisy_tenant_throttled is True

    # 3rd submission from tenant_noisy is throttled while tenant_quiet remains allowed
    throttled_claim = record_pre_exec_attempt(
        store,
        tenant_id="tenant_noisy",
        job_id="job_noisy_overflow",
        payload={"bad_blob": "corrupt_overflow"},
        worker_id="w_noisy",
        now_ts=3_020.0,
    )
    assert throttled_claim.allowed is False
    assert throttled_claim.status == "THROTTLED_QUOTA_EXCEEDED"

    quiet_claim = record_pre_exec_attempt(
        store,
        tenant_id="tenant_quiet",
        job_id="job_quiet_01",
        payload={"ok_blob": "healthy"},
        worker_id="w_quiet",
        now_ts=3_021.0,
    )
    assert quiet_claim.allowed is True

    # Verify direct receipt tamper and SQLite row tamper -> 422
    insp = inspect_quarantined_job(store, tenant_id="tenant_noisy", job_id="job_noisy_0")
    assert insp.receipt is not None
    tampered = insp.receipt.model_copy(update={"hard_crash_count": 99})
    with pytest.raises(QuarantineValidationError) as tamp_exc:
        verify_quarantine_receipt(tampered, signing_key=hmac_key)
    assert tamp_exc.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "UPDATE poison_jobs SET hard_crash_count = 77 WHERE job_id = ?",
            ("job_noisy_0",),
        )
        conn.commit()
    with pytest.raises(QuarantineValidationError) as db_tamp_exc:
        inspect_quarantined_job(store, tenant_id="tenant_noisy", job_id="job_noisy_0")
    assert db_tamp_exc.value.status_code == 422

    # Symlink DB path guard -> 422
    sym_db = tmp_path / "sym_quarantine.sqlite3"
    sym_db.symlink_to(db_file)
    with pytest.raises(QuarantineValidationError) as sym_exc:
        PoisonQuarantineStore(db_path=sym_db, signing_key=hmac_key)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    module_path = repo_root / "src" / "video_studio" / "poison_job_quarantine.py"
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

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
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        for mod_name in imported:
            top = mod_name.split(".")[0]
            assert top not in banned_roots, f"Banned import {mod_name}"
            assert "anim" not in mod_name.split("."), f"Forbidden anim import {mod_name}"
            assert mod_name != "video_studio.db", "Forbidden ORM import"
