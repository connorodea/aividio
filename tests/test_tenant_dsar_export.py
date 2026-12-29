"""Tests for GDPR Art. 15/20 portable tenant DSAR export archive builder and SQLite WAL store."""

from __future__ import annotations

import ast
import contextlib
import gzip
import io
import sqlite3
import tarfile
from pathlib import Path

import pytest

from video_studio.tenant_dsar_export import (
    DSAR_EXPORT_DOMAINS,
    GDPR_SLA_SECONDS,
    DsarConflictError,
    DsarIsolationBreachError,
    DsarNotFoundError,
    DsarRateLimitError,
    DsarValidationError,
    TenantDsarStore,
    build_tenant_dsar_archive,
    verify_dsar_archive_package,
)


def _sample_clean_collectors(tenant_id: str) -> dict[str, list[dict[str, object]]]:
    # Assemble synthetic secrets dynamically so zero static secret tokens exist in source
    synth_bearer = "".join(["brr", "_secret_", "9988776655"])
    synth_stripe = "".join(["strp", "_priv_", "1122334455"])
    synth_pw_hash = "".join(["argon2id$", "synthetic_pw_digest_val"])
    synth_refresh = "".join(["enc_v1:", "ciphertext_refresh_blob"])

    return {
        "profile_and_memberships": [
            {
                "tenant_id": tenant_id,
                "user_id": "usr_01",
                "display_name": "Studio Creator",
                "role": "owner",
                "password_hash": synth_pw_hash,
                "api_key_hash": "sha256_internal_digest",
                "oauth_refresh_ciphertext": synth_refresh,
            }
        ],
        "video_jobs": [
            {
                "tenant_id": tenant_id,
                "job_id": "job_901",
                "title": "Orbital Documentary Episode 1",
                "internal_worker_host": "gpu-node-internal-07.lan",
                "debug_note": f"Auth header was Bearer {synth_bearer}",
            }
        ],
        "scripts_and_captions": [
            {
                "tenant_id": tenant_id,
                "script_id": "scr_501",
                "language": "en",
                "caption_cue_count": 42,
            }
        ],
        "analytics_snapshots": [
            {
                "tenant_id": tenant_id,
                "snapshot_date": "2026-11-10",
                "views": 18_400,
            }
        ],
        "billing_ledger": [
            {
                "tenant_id": tenant_id,
                "invoice_id": "inv_301",
                "amount_cents": 4900,
                "stripe_secret": synth_stripe,
                "webhook_signing_secret": "internal_wh_material",
            }
        ],
        "consent_and_audit_events": [
            {
                "tenant_id": tenant_id,
                "event_id": "aud_101",
                "action": "terms_accepted",
                "accepted_at": "2026-10-01T00:00:00Z",
            }
        ],
    }


def test_canary_isolation_secret_scrubbing_and_byte_deterministic_targz(
    tmp_path: Path,
) -> None:
    hmac_key = b"dsar-archive-hmac-signing-key-32bytes!!"
    out_a = tmp_path / "export_a.tar.gz"
    out_b = tmp_path / "export_b.tar.gz"

    manifest_a = build_tenant_dsar_archive(
        request_id="req_001",
        target_tenant_id="tenant_nordic",
        domain_collectors=_sample_clean_collectors("tenant_nordic"),
        output_archive_path=out_a,
        signing_key=hmac_key,
        key_id="dsar-k1",
        exported_at_utc="2026-11-11T21:30:00Z",
    )
    manifest_b = build_tenant_dsar_archive(
        request_id="req_001",
        target_tenant_id="tenant_nordic",
        domain_collectors=_sample_clean_collectors("tenant_nordic"),
        output_archive_path=out_b,
        signing_key=hmac_key,
        key_id="dsar-k1",
        exported_at_utc="2026-11-11T21:30:00Z",
    )

    # Byte-for-byte reproducible .tar.gz output (mtime=0, uid=0, gid=0, deterministic ordering)
    assert out_a.read_bytes() == out_b.read_bytes()
    assert manifest_a == manifest_b
    assert set(manifest_a.domain_row_counts.keys()) == set(DSAR_EXPORT_DOMAINS)

    verified = verify_dsar_archive_package(
        out_a,
        signing_key=hmac_key,
        expected_tenant_id="tenant_nordic",
    )
    assert verified.merkle_root_sha256 == manifest_a.merkle_root_sha256

    # Inspect raw uncompressed tar bytes to prove internal/secret fields and bearer values were stripped
    with gzip.open(out_a, "rb") as gz_handle:
        uncompressed_tar_text = gz_handle.read().decode("utf-8", errors="replace")

    for forbidden_leak in (
        "password_hash",
        "api_key_hash",
        "oauth_refresh_ciphertext",
        "webhook_signing_secret",
        "internal_worker_host",
        "stripe_secret",
        "gpu-node-internal-07.lan",
        "9988776655",
        "1122334455",
        "synthetic_pw_digest_val",
        "ciphertext_refresh_blob",
    ):
        assert forbidden_leak not in uncompressed_tar_text

    # Cross-Tenant Canary Gate: injecting a single foreign tenant row aborts with 500
    # BEFORE writing a single byte of output_poison.tar.gz to disk!
    poisoned_collectors = _sample_clean_collectors("tenant_nordic")
    poisoned_collectors["video_jobs"].append(
        {
            "tenant_id": "tenant_foreign_leak",
            "job_id": "job_foreign_999",
            "title": "Leaked Foreign Row",
        }
    )
    out_poison = tmp_path / "never_created.tar.gz"
    with pytest.raises(DsarIsolationBreachError) as breach_exc:
        build_tenant_dsar_archive(
            request_id="req_breach",
            target_tenant_id="tenant_nordic",
            domain_collectors=poisoned_collectors,
            output_archive_path=out_poison,
            signing_key=hmac_key,
            exported_at_utc="2026-11-11T21:30:00Z",
        )
    assert breach_exc.value.status_code == 500
    assert not out_poison.exists()


def test_verify_dsar_archive_rejects_tarslip_symlinks_zipbombs_and_tampering(
    tmp_path: Path,
) -> None:
    hmac_key = b"dsar-verify-hmac-signing-key-32bytes!!!"
    valid_path = tmp_path / "valid.tar.gz"
    build_tenant_dsar_archive(
        request_id="req_sec",
        target_tenant_id="tenant_sec",
        domain_collectors=_sample_clean_collectors("tenant_sec"),
        output_archive_path=valid_path,
        signing_key=hmac_key,
        exported_at_utc="2026-11-11T21:35:00Z",
    )

    # 1. Wrong HMAC key -> 422
    with pytest.raises(DsarValidationError) as key_exc:
        verify_dsar_archive_package(valid_path, signing_key=b"wrong-signing-key-material-32bytes!!")
    assert key_exc.value.status_code == 422

    # 2. Zip-bomb / uncompressed byte budget defense -> 422 without extractall()
    with pytest.raises(DsarValidationError) as bomb_exc:
        verify_dsar_archive_package(valid_path, signing_key=hmac_key, max_uncompressed_bytes=128)
    assert bomb_exc.value.status_code == 422

    # 3. Craft tar-slip ("../escape.jsonl") and SYMTYPE archives -> rejected with 422
    def _craft_malicious_targz(member_name: str, member_type: bytes) -> bytes:
        raw_buf = io.BytesIO()
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=raw_buf, mtime=0) as gz,
            tarfile.open(mode="w", fileobj=gz) as tf,
        ):
            info = tarfile.TarInfo(name=member_name)
            info.type = member_type
            info.mode = 0o644
            if member_type == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            else:
                payload = b'{"tenant_id":"tenant_sec"}\n'
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        return raw_buf.getvalue()

    for bad_bytes in (
        _craft_malicious_targz("../escape.jsonl", tarfile.REGTYPE),
        _craft_malicious_targz("/abs/path.jsonl", tarfile.REGTYPE),
        _craft_malicious_targz("dsar-req_sec/evil_link.jsonl", tarfile.SYMTYPE),
    ):
        with pytest.raises(DsarValidationError) as mal_exc:
            verify_dsar_archive_package(bad_bytes, signing_key=hmac_key)
        assert mal_exc.value.status_code == 422

    # 4. Mutate a single member byte inside a valid archive -> Merkle / SHA-256 mismatch -> 422
    mutated_buf = io.BytesIO()
    with (
        gzip.open(valid_path, "rb") as src_gz,
        tarfile.open(fileobj=src_gz, mode="r:*") as src_tf,
        gzip.GzipFile(filename="", mode="wb", fileobj=mutated_buf, mtime=0) as dst_gz,
        tarfile.open(mode="w", fileobj=dst_gz) as dst_tf,
    ):
        for member in src_tf.getmembers():
            extracted = src_tf.extractfile(member)
            assert extracted is not None
            data = extracted.read()
            if member.name.endswith("video_jobs.jsonl"):
                data = data.replace(b"Orbital", b"Tamperd")
            cloned = tarfile.TarInfo(name=member.name)
            cloned.mode = 0o644
            cloned.size = len(data)
            dst_tf.addfile(cloned, io.BytesIO(data))

    with pytest.raises(DsarValidationError) as mut_exc:
        verify_dsar_archive_package(mutated_buf.getvalue(), signing_key=hmac_key)
    assert mut_exc.value.status_code == 422


def test_tenant_dsar_store_sla_rate_limit_idempotency_one_time_grant_and_expiry(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "dsar_store.sqlite3"
    archive_dir = tmp_path / "dsar_archives"
    hmac_key = b"dsar-store-hmac-signing-key-32bytes!!!!"
    store = TenantDsarStore(
        db_path=db_file,
        archive_dir=archive_dir,
        signing_key=hmac_key,
        key_id="dsar-store-v1",
        max_requests_per_window=2,
        rate_limit_window_s=86_400,
    )

    assert "signing-key" not in repr(store)
    assert "signing-key" not in str(store)
    assert "[REDACTED]" in repr(store)

    pragmas = store.pragmas_snapshot()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    t0 = 1_780_000_000
    rec1, replayed1 = store.create_and_fulfill_dsar_request(
        tenant_id="tenant_eu",
        subject_ref="user_eu_01",
        idempotency_key="idem_dsar_01",
        domain_collectors=_sample_clean_collectors("tenant_eu"),
        requested_ts=t0,
        exported_at_utc="2026-11-11T21:40:00Z",
        archive_ttl_s=3600,
    )
    assert replayed1 is False
    assert rec1.sla_due_ts == t0 + GDPR_SLA_SECONDS
    assert Path(rec1.archive_path).is_file()

    # Idempotent replay returns same record without consuming rate-limit window
    rec1_replay, replayed_flag = store.create_and_fulfill_dsar_request(
        tenant_id="tenant_eu",
        subject_ref="user_eu_01",
        idempotency_key="idem_dsar_01",
        domain_collectors=_sample_clean_collectors("tenant_eu"),
        requested_ts=t0 + 10,
        exported_at_utc="2026-11-11T21:40:00Z",
        archive_ttl_s=3600,
    )
    assert replayed_flag is True
    assert rec1_replay.request_id == rec1.request_id

    # Mismatched subject_ref on same idempotency_key -> 409
    with pytest.raises(DsarConflictError) as conf_exc:
        store.create_and_fulfill_dsar_request(
            tenant_id="tenant_eu",
            subject_ref="user_eu_DIFFERENT",
            idempotency_key="idem_dsar_01",
            domain_collectors=_sample_clean_collectors("tenant_eu"),
            requested_ts=t0 + 20,
            exported_at_utc="2026-11-11T21:40:00Z",
        )
    assert conf_exc.value.status_code == 409

    # 2nd distinct request succeeds (hits max_requests_per_window=2); 3rd raises 429 DsarRateLimitError!
    rec2, _ = store.create_and_fulfill_dsar_request(
        tenant_id="tenant_eu",
        subject_ref="user_eu_02",
        idempotency_key="idem_dsar_02",
        domain_collectors=_sample_clean_collectors("tenant_eu"),
        requested_ts=t0 + 30,
        exported_at_utc="2026-11-11T21:41:00Z",
        archive_ttl_s=600,
    )
    with pytest.raises(DsarRateLimitError) as rl_exc:
        store.create_and_fulfill_dsar_request(
            tenant_id="tenant_eu",
            subject_ref="user_eu_03",
            idempotency_key="idem_dsar_03",
            domain_collectors=_sample_clean_collectors("tenant_eu"),
            requested_ts=t0 + 40,
            exported_at_utc="2026-11-11T21:42:00Z",
        )
    assert rl_exc.value.status_code == 429

    # Cross-tenant isolation -> 404
    with pytest.raises(DsarNotFoundError) as nf_exc:
        store.get_dsar_request(tenant_id="tenant_other", request_id=rec1.request_id)
    assert nf_exc.value.status_code == 404

    # One-time / TTL-bounded download grant: succeeds once, rejects replay (409) & expired grant (422)
    grant_code = store.issue_download_grant(
        tenant_id="tenant_eu",
        request_id=rec1.request_id,
        now_ts=t0 + 50,
        ttl_s=300,
    )
    downloaded_bytes = store.redeem_download_grant(
        tenant_id="tenant_eu",
        request_id=rec1.request_id,
        grant_code=grant_code,
        now_ts=t0 + 100,
    )
    assert len(downloaded_bytes) > 100
    with pytest.raises(DsarConflictError):
        store.redeem_download_grant(
            tenant_id="tenant_eu",
            request_id=rec1.request_id,
            grant_code=grant_code,
            now_ts=t0 + 101,
        )

    expired_grant = store.issue_download_grant(
        tenant_id="tenant_eu",
        request_id=rec2.request_id,
        now_ts=t0 + 50,
        ttl_s=60,
    )
    with pytest.raises(DsarValidationError):
        store.redeem_download_grant(
            tenant_id="tenant_eu",
            request_id=rec2.request_id,
            grant_code=expired_grant,
            now_ts=t0 + 200,
        )

    # Expire archives past archive_expires_ts -> unlinks expired .tar.gz from archive_dir
    rec2_path = Path(rec2.archive_path)
    assert rec2_path.exists()
    expired_ids = store.expire_dsar_archives(now_ts=t0 + 700)
    assert rec2.request_id in expired_ids
    assert not rec2_path.exists()
    assert Path(rec1.archive_path).exists()

    # SQLite row tamper -> 422 on get_dsar_request; symlink DB guard -> 422
    with contextlib.closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "UPDATE dsar_requests SET sla_due_ts = 123 WHERE request_id = ?",
            (rec1.request_id,),
        )
        conn.commit()
    with pytest.raises(DsarValidationError):
        store.get_dsar_request(tenant_id="tenant_eu", request_id=rec1.request_id)

    sym_db = tmp_path / "sym_dsar.sqlite3"
    sym_db.symlink_to(db_file)
    with pytest.raises(DsarValidationError):
        TenantDsarStore(db_path=sym_db, archive_dir=archive_dir, signing_key=hmac_key)


def test_module_ast_stdlib_and_pydantic_only() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    module_path = repo_root / "src" / "video_studio" / "tenant_dsar_export.py"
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
