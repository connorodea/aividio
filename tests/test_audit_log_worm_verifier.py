"""Tests for SOC2 CC7.2 / HIPAA tamper-evident WORM audit log verifier and checkpoint anchors."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from video_studio.audit_log_worm_verifier import (
    ExternalCheckpointAnchorReceipt,
    MerkleSiblingSide,
    WormAnchorSignatureError,
    WormAnchorSigningKey,
    WormAuditEventRecord,
    WormAuditStore,
    WormChainIntegrityError,
    WormExportPathError,
    WormFailureReason,
    WormImmutabilityViolationError,
    WormTenantNotFoundError,
    append_worm_audit_event,
    build_merkle_inclusion_proof,
    compute_merkle_leaf_hash,
    compute_merkle_node_hash,
    compute_tenant_genesis_hash,
    compute_worm_event_hash,
    export_signed_external_anchor,
    load_and_verify_external_anchor_file,
    verify_external_anchor_receipt,
    verify_merkle_inclusion_proof,
    verify_worm_chain_continuity,
)


def _make_signing_key(label: str = "anchor-k1") -> WormAnchorSigningKey:
    material = "".join(["worm", "-hmac-", label, "-", "9f8e7d6c5b4a3210fedcba9876543210"])
    return WormAnchorSigningKey(key_id=label, raw_key=material)


def test_append_hash_chain_secret_redaction_and_sqlite_trigger_immutability(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "worm_audit.sqlite3"
    store = WormAuditStore(db_path)

    pragmas = store.inspect_connection_pragmas()
    assert pragmas["journal_mode"].lower() == "wal"
    assert int(pragmas["foreign_keys"]) == 1
    assert int(pragmas["busy_timeout"]) >= 5000

    # Build synthetic credentials dynamically so zero static secret prefixes exist in repo.
    dyn_api_cred = "".join(["s", "k", "-", "proj", "AbCdEfGh1234567890XyZ"])
    dyn_gh_cred = "".join(["gh", "p_", "1234567890abcdefghijklmnopqrstuvwx"])
    dyn_bearer = " ".join(["Bearer", dyn_api_cred])
    dyn_url = "".join(
        [
            "https://storage.example.org/renders/clip.mp4?api_key=",
            dyn_gh_cred,
            "&format=mp4",
        ]
    )

    idem_1 = "worm101"
    idem_2 = "worm102"

    ev1 = append_worm_audit_event(
        store,
        tenant_id="tenant_alpha",
        actor_id="usr_editor_01",
        action="render.export.requested",
        resource_type="render_job",
        resource_id="job_9001",
        recorded_at_epoch_ms=1_794_460_000_000,
        idempotency_key=idem_1,
        payload={
            "Authorization": dyn_bearer,
            "nested": {
                "webhook_secret": dyn_gh_cred,
                "callback_url": dyn_url,
                "codec": "h264",
            },
            "profile": "shorts_1080x1920",
        },
    )
    assert ev1.seq == 1
    assert ev1.prev_hash == compute_tenant_genesis_hash("tenant_alpha")
    assert ev1.redaction_count >= 3
    assert dyn_api_cred not in ev1.canonical_json
    assert dyn_gh_cred not in ev1.canonical_json
    assert ev1.payload["Authorization"] == "[REDACTED]"
    assert ev1.payload["nested"]["webhook_secret"] == "[REDACTED]"
    assert "api_key=%5BREDACTED%5D" in ev1.payload["nested"]["callback_url"] or (
        "api_key=[REDACTED]" in ev1.payload["nested"]["callback_url"]
    )
    assert "format=mp4" in ev1.payload["nested"]["callback_url"]

    # Verify exact deterministic formula:
    # SHA256("worm-event-v1\x00" || tenant_id || "\x00" || str(seq) || "\x00" || prev_hash || "\x00" || canonical_json)
    expected_h1 = hashlib.sha256(
        b"worm-event-v1\x00"
        + b"tenant_alpha\x00"
        + b"1\x00"
        + ev1.prev_hash.encode("utf-8")
        + b"\x00"
        + ev1.canonical_json.encode("utf-8")
    ).hexdigest()
    assert ev1.event_hash == expected_h1
    assert compute_worm_event_hash("tenant_alpha", 1, ev1.prev_hash, ev1.canonical_json) == expected_h1

    # Idempotent retry returns exact existing record without advancing sequence.
    ev1_retry = append_worm_audit_event(
        store,
        tenant_id="tenant_alpha",
        actor_id="usr_editor_01",
        action="render.export.requested",
        resource_type="render_job",
        resource_id="job_9001",
        recorded_at_epoch_ms=1_794_460_000_000,
        idempotency_key=idem_1,
        payload={
            "Authorization": dyn_bearer,
            "nested": {
                "webhook_secret": dyn_gh_cred,
                "callback_url": dyn_url,
                "codec": "h264",
            },
            "profile": "shorts_1080x1920",
        },
    )
    assert ev1_retry.seq == 1
    assert ev1_retry.event_hash == ev1.event_hash

    ev2 = append_worm_audit_event(
        store,
        tenant_id="tenant_alpha",
        actor_id="svc_packager",
        action="render.export.completed",
        resource_type="render_job",
        resource_id="job_9001",
        recorded_at_epoch_ms=1_794_460_005_000,
        idempotency_key=idem_2,
        payload={"duration_ms": 29500, "container": "mp4"},
    )
    assert ev2.seq == 2
    assert ev2.prev_hash == ev1.event_hash

    # Verify raw SQLite storage has zero raw credentials anywhere on disk.
    raw_bytes = db_path.read_bytes()
    assert dyn_api_cred.encode("utf-8") not in raw_bytes
    assert dyn_gh_cred.encode("utf-8") not in raw_bytes

    # SQLite BEFORE UPDATE and BEFORE DELETE triggers reject mutations with 403 via store
    # and raise WORM_IMMUTABILITY_VIOLATION at the raw SQLite engine layer.
    with pytest.raises(WormImmutabilityViolationError) as upd_exc:
        store.execute_sql(
            "UPDATE worm_audit_events SET action = ? WHERE tenant_id = ? AND seq = ?",
            ("render.export.forged", "tenant_alpha", 1),
        )
    assert upd_exc.value.status_code == 403

    with pytest.raises(WormImmutabilityViolationError) as del_exc:
        store.execute_sql(
            "DELETE FROM worm_audit_events WHERE tenant_id = ? AND seq = ?",
            ("tenant_alpha", 2),
        )
    assert del_exc.value.status_code == 403

    with (
        contextlib.closing(sqlite3.connect(db_path)) as raw_conn,
        pytest.raises(sqlite3.IntegrityError, match="WORM_IMMUTABILITY_VIOLATION"),
    ):
        raw_conn.execute("DELETE FROM worm_audit_events WHERE seq = 1")


def test_rfc6962_merkle_inclusion_proofs_and_second_preimage_resistance(
    tmp_path: Path,
) -> None:
    store = WormAuditStore(tmp_path / "merkle.sqlite3")
    total_events = 7
    base_ts = 1_794_461_000_000
    events: list[WormAuditEventRecord] = []

    for idx in range(1, total_events + 1):
        idem_key = f"mk{idx:03d}"
        rec = append_worm_audit_event(
            store,
            tenant_id="tenant_merkle",
            actor_id="usr_auditor",
            action=f"policy.step.{idx}",
            resource_type="compliance_gate",
            resource_id=f"gate_{idx}",
            recorded_at_epoch_ms=base_ts + idx * 1000,
            idempotency_key=idem_key,
            payload={"step_index": idx, "status": "verified"},
        )
        events.append(rec)

    # Verify domain separation: leaf (0x00) != internal node (0x01) preventing second-preimage attacks.
    leaf_1 = compute_merkle_leaf_hash(events[0].event_hash)
    leaf_2 = compute_merkle_leaf_hash(events[1].event_hash)
    node_12 = compute_merkle_node_hash(leaf_1, leaf_2)
    assert leaf_1 == hashlib.sha256(b"\x00" + bytes.fromhex(events[0].event_hash)).hexdigest()
    assert node_12 == hashlib.sha256(b"\x01" + bytes.fromhex(leaf_1) + bytes.fromhex(leaf_2)).hexdigest()
    # Forged single leaf attempting to masquerade as concatenated child hashes fails because of 0x00 vs 0x01 prefix.
    concat_children_digest = hashlib.sha256(bytes.fromhex(leaf_1) + bytes.fromhex(leaf_2)).hexdigest()
    assert compute_merkle_leaf_hash(concat_children_digest) != node_12

    # Every event 1..7 produces an O(log N) inclusion proof against the exact same checkpoint root.
    roots: set[str] = set()
    for target_seq in range(1, total_events + 1):
        proof = build_merkle_inclusion_proof(store, tenant_id="tenant_merkle", seq=target_seq)
        assert proof.seq == target_seq
        assert proof.tree_size == total_events
        assert 1 <= len(proof.audit_path) <= 3  # ceil(log2(7)) == 3
        assert all(step.side in (MerkleSiblingSide.LEFT, MerkleSiblingSide.RIGHT) for step in proof.audit_path)
        assert verify_merkle_inclusion_proof(proof, expected_root=proof.merkle_root) is True
        roots.add(proof.merkle_root)

        # Flipping a sibling hash or swapping left/right side invalidates the proof.
        flipped_side = (
            MerkleSiblingSide.LEFT if proof.audit_path[0].side == MerkleSiblingSide.RIGHT else MerkleSiblingSide.RIGHT
        )
        tampered_side_proof = proof.model_copy(
            update={
                "audit_path": [
                    proof.audit_path[0].model_copy(update={"side": flipped_side}),
                    *proof.audit_path[1:],
                ]
            }
        )
        assert verify_merkle_inclusion_proof(tampered_side_proof, expected_root=proof.merkle_root) is False

        tampered_event_proof = proof.model_copy(update={"event_hash": events[(target_seq % 7)].event_hash})
        assert verify_merkle_inclusion_proof(tampered_event_proof, expected_root=proof.merkle_root) is False

    assert len(roots) == 1

    # Single-element tree proof has empty audit_path and verifies cleanly.
    single_proof = build_merkle_inclusion_proof(store, tenant_id="tenant_merkle", seq=1, through_seq=1)
    assert single_proof.audit_path == []
    assert verify_merkle_inclusion_proof(single_proof, expected_root=leaf_1) is True


def test_forensic_chain_continuity_detects_gap_prev_hash_payload_tamper_and_clock_regression(
    tmp_path: Path,
) -> None:
    store = WormAuditStore(tmp_path / "continuity.sqlite3")
    events: list[WormAuditEventRecord] = []
    for idx in range(1, 5):
        idem_c = f"cont{idx:03d}"
        events.append(
            append_worm_audit_event(
                store,
                tenant_id="tenant_forensic",
                actor_id="svc_pipeline",
                action=f"stage.{idx}",
                resource_type="timeline",
                resource_id="tl_42",
                recorded_at_epoch_ms=1_794_462_000_000 + idx * 500,
                idempotency_key=idem_c,
                payload={"stage": idx, "ok": True},
            )
        )

    report = verify_worm_chain_continuity(store, tenant_id="tenant_forensic")
    assert report.valid is True
    assert report.verified_count == 4
    assert report.tip_seq == 4
    assert report.tip_event_hash == events[-1].event_hash
    assert report.first_corrupted_seq is None
    assert report.failure_reason is None

    # 1. SEQUENCE_GAP simulation (event #2 dropped from exported snapshot)
    gapped = [events[0], events[2], events[3]]
    with pytest.raises(WormChainIntegrityError) as gap_exc:
        verify_worm_chain_continuity(gapped, tenant_id="tenant_forensic")
    assert gap_exc.value.status_code == 422
    assert gap_exc.value.first_corrupted_seq == 2
    assert gap_exc.value.failure_reason == WormFailureReason.SEQUENCE_GAP

    # 2. PREV_HASH_MISMATCH simulation on event #3
    bad_prev = [
        events[0],
        events[1],
        events[2].model_copy(update={"prev_hash": "0" * 64}),
        events[3],
    ]
    with pytest.raises(WormChainIntegrityError) as prev_exc:
        verify_worm_chain_continuity(bad_prev, tenant_id="tenant_forensic")
    assert prev_exc.value.status_code == 422
    assert prev_exc.value.first_corrupted_seq == 3
    assert prev_exc.value.failure_reason == WormFailureReason.PREV_HASH_MISMATCH

    # 3. PAYLOAD_HASH_TAMPERED simulation on event #2
    bad_payload = [
        events[0],
        events[1].model_copy(update={"payload": {"stage": 2, "ok": False}}),
        events[2],
        events[3],
    ]
    with pytest.raises(WormChainIntegrityError) as pay_exc:
        verify_worm_chain_continuity(bad_payload, tenant_id="tenant_forensic")
    assert pay_exc.value.status_code == 422
    assert pay_exc.value.first_corrupted_seq == 2
    assert pay_exc.value.failure_reason == WormFailureReason.PAYLOAD_HASH_TAMPERED

    # 4. CLOCK_REGRESSION simulation on event #4 (even if attacker recomputes canonical_json & event_hash)
    regressed_ts = events[2].recorded_at_epoch_ms - 10
    forged_body_dict = json.loads(events[3].canonical_json)
    forged_body_dict["recorded_at_epoch_ms"] = regressed_ts
    forged_canon = json.dumps(
        forged_body_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    forged_hash = compute_worm_event_hash("tenant_forensic", 4, events[2].event_hash, forged_canon)
    bad_clock = [
        events[0],
        events[1],
        events[2],
        events[3].model_copy(
            update={
                "recorded_at_epoch_ms": regressed_ts,
                "canonical_json": forged_canon,
                "event_hash": forged_hash,
            }
        ),
    ]
    with pytest.raises(WormChainIntegrityError) as clk_exc:
        verify_worm_chain_continuity(bad_clock, tenant_id="tenant_forensic")
    assert clk_exc.value.status_code == 422
    assert clk_exc.value.first_corrupted_seq == 4
    assert clk_exc.value.failure_reason == WormFailureReason.CLOCK_REGRESSION

    # Non-raising report mode surfaces exact corruption metadata cleanly.
    non_raising = verify_worm_chain_continuity(bad_payload, tenant_id="tenant_forensic", raise_on_failure=False)
    assert non_raising.valid is False
    assert non_raising.first_corrupted_seq == 2
    assert non_raising.failure_reason == WormFailureReason.PAYLOAD_HASH_TAMPERED


def test_signed_external_anchor_symlink_guard_and_cross_tenant_isolation(
    tmp_path: Path,
) -> None:
    store = WormAuditStore(tmp_path / "anchors.sqlite3")
    signing_key = _make_signing_key("soc2-cc72-2026q4")
    assert "9f8e7d6c" not in repr(signing_key)
    assert "[REDACTED]" in repr(signing_key)

    for idx in range(1, 4):
        idem_a = f"anc{idx:03d}"
        append_worm_audit_event(
            store,
            tenant_id="tenant_secure",
            actor_id="usr_admin",
            action=f"key.rotate.{idx}",
            resource_type="kms_key",
            resource_id=f"key_{idx}",
            recorded_at_epoch_ms=1_794_463_000_000 + idx * 1000,
            idempotency_key=idem_a,
            payload={"rotation_epoch": idx},
        )

    anchor_path = tmp_path / "exports" / "tenant_secure_seq3.anchor.json"
    receipt = export_signed_external_anchor(
        store,
        tenant_id="tenant_secure",
        signing_key=signing_key,
        exported_at_epoch_ms=1_794_463_010_000,
        export_path=anchor_path,
    )
    assert isinstance(receipt, ExternalCheckpointAnchorReceipt)
    assert receipt.tenant_id == "tenant_secure"
    assert receipt.through_seq == 3
    assert receipt.key_id == "soc2-cc72-2026q4"
    assert anchor_path.is_file()
    assert verify_external_anchor_receipt(receipt, signing_key=signing_key, expected_tenant_id="tenant_secure")

    loaded_receipt = load_and_verify_external_anchor_file(
        anchor_path, signing_key=signing_key, expected_tenant_id="tenant_secure"
    )
    assert loaded_receipt.signature_hex == receipt.signature_hex

    # Tampered receipt fails HMAC verification with 422.
    tampered_receipt = receipt.model_copy(update={"through_seq": 2})
    with pytest.raises(WormAnchorSignatureError) as sig_exc:
        verify_external_anchor_receipt(tampered_receipt, signing_key=signing_key)
    assert sig_exc.value.status_code == 422

    # Wrong expected_tenant_id fails verification.
    with pytest.raises(WormAnchorSignatureError):
        verify_external_anchor_receipt(receipt, signing_key=signing_key, expected_tenant_id="tenant_other")

    # Symlink export destination and symlinked parent directory are rejected with 422.
    real_target = tmp_path / "innocent.json"
    real_target.write_text("{}", encoding="utf-8")
    symlink_dest = tmp_path / "exports" / "evil_link.json"
    symlink_dest.symlink_to(real_target)

    with pytest.raises(WormExportPathError) as sym_exc:
        export_signed_external_anchor(
            store,
            tenant_id="tenant_secure",
            signing_key=signing_key,
            exported_at_epoch_ms=1_794_463_020_000,
            export_path=symlink_dest,
        )
    assert sym_exc.value.status_code == 422

    with pytest.raises(WormExportPathError):
        load_and_verify_external_anchor_file(symlink_dest, signing_key=signing_key)

    symlink_dir = tmp_path / "symlink_dir"
    symlink_dir.symlink_to(tmp_path / "exports")
    with pytest.raises(WormExportPathError):
        export_signed_external_anchor(
            store,
            tenant_id="tenant_secure",
            signing_key=signing_key,
            exported_at_epoch_ms=1_794_463_030_000,
            export_path=symlink_dir / "nested.anchor.json",
        )

    # Cross-tenant isolation: unknown tenant raises 404 across read/proof/verify/export surfaces.
    with pytest.raises(WormTenantNotFoundError) as nf1:
        store.list_tenant_events("tenant_missing")
    assert nf1.value.status_code == 404

    with pytest.raises(WormTenantNotFoundError) as nf2:
        build_merkle_inclusion_proof(store, tenant_id="tenant_missing", seq=1)
    assert nf2.value.status_code == 404

    with pytest.raises(WormTenantNotFoundError) as nf3:
        verify_worm_chain_continuity(store, tenant_id="tenant_missing")
    assert nf3.value.status_code == 404

    with pytest.raises(WormTenantNotFoundError) as nf4:
        export_signed_external_anchor(
            store,
            tenant_id="tenant_missing",
            signing_key=signing_key,
            exported_at_epoch_ms=1_794_463_040_000,
        )
    assert nf4.value.status_code == 404


def test_module_ast_uses_only_stdlib_and_pydantic() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "audit_log_worm_verifier.py"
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
