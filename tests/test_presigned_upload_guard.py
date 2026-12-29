from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from video_studio.presigned_upload_guard import (
    MIB,
    CompletedPartRecord,
    PartChecksumSpec,
    PresignedUploadStore,
    StorageSignerConfig,
    UploadMimeSpoofError,
    UploadQuotaExceededError,
    UploadSecurityValidationError,
    UploadSessionConflictError,
    UploadSessionNotFoundError,
    inspect_upload_header_bytes,
    issue_presigned_multipart_plan,
    reap_abandoned_multipart_uploads,
    verify_complete_multipart_manifest,
    verify_presigned_part_url_signature,
    verify_upload_clearance_receipt,
)


def _synth_signer_config() -> StorageSignerConfig:
    access_id = "".join(["R2", "TEST", "ACCESS", "9001"])
    key_mat = "".join(["r2_", "sigv4_", "unit_", "material_", "2026_v1"])
    return StorageSignerConfig(
        endpoint_url="https://media-ingest.r2.cloudflarestorage.com",
        bucket_name="ff-studio-ingest",
        region="auto",
        access_key_id=access_id,
        signing_key_material=key_mat,
    )


def _synth_receipt_key() -> bytes:
    return "".join(["receipt_", "hmac_", "upload_", "guard_2026"]).encode("utf-8")


def _b64_sha256(payload: bytes) -> str:
    return base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")


def test_issue_presigned_multipart_plan_tenant_key_isolation_part_bounds_and_sigv4() -> None:
    signer = _synth_signer_config()
    now_ts = datetime(2026, 11, 12, 5, 0, 0, tzinfo=UTC)

    part1_len = 5 * MIB
    part2_len = 2 * MIB
    total_len = part1_len + part2_len
    chk1 = _b64_sha256(b"A" * 64)
    chk2 = _b64_sha256(b"B" * 64)

    plan = issue_presigned_multipart_plan(
        tenant_id="tenant-alpha",
        upload_id="up-20261112-01",
        s3_upload_token="mpu-session-77",
        filename="Studio Master Edit (Final)!.MP4",
        declared_mime_type="video/mp4",
        total_size_bytes=total_len,
        part_size_bytes=5 * MIB,
        part_checksums=[
            PartChecksumSpec(part_number=1, content_length=part1_len, sha256_base64=chk1),
            PartChecksumSpec(part_number=2, content_length=part2_len, sha256_base64=chk2),
        ],
        tenant_max_upload_bytes=50 * MIB,
        ttl_seconds=600,
        signer_config=signer,
        now_utc=now_ts,
    )

    assert plan.object_key == "tenants/tenant-alpha/uploads/up-20261112-01/studio-master-edit-final.mp4"
    assert plan.part_count == 2
    assert len(plan.parts) == 2

    p1 = plan.parts[0]
    parsed = urlparse(p1.url)
    qs = parse_qs(parsed.query)
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-Expires"] == ["600"]
    assert qs["X-Amz-SignedHeaders"] == ["content-length;host;x-amz-checksum-sha256"]
    assert qs["partNumber"] == ["1"]
    assert p1.required_headers["Content-Length"] == str(part1_len)
    assert p1.required_headers["x-amz-checksum-sha256"] == chk1

    # SigV4 verification succeeds for exact headers and fails when Content-Length or checksum is tampered.
    assert (
        verify_presigned_part_url_signature(
            p1,
            signer_config=signer,
            content_length=part1_len,
            checksum_sha256_b64=chk1,
        )
        is True
    )
    with pytest.raises(UploadSecurityValidationError) as exc_sig:
        verify_presigned_part_url_signature(
            p1,
            signer_config=signer,
            content_length=part1_len + 1024,
            checksum_sha256_b64=chk1,
        )
    assert exc_sig.value.status_code == 422

    # Reject path traversal, null bytes, cross-tenant prefix, and double-extension tricks with 422.
    bad_filenames = [
        "../../etc/passwd.mp4",
        "clip\x00evil.mp4",
        "clip.mp4.html",
        "thumb.png.svg",
        "tenants/tenant-bravo/uploads/steal.mp4",
        "wrong_ext.png",
    ]
    for bad_name in bad_filenames:
        with pytest.raises(UploadSecurityValidationError) as exc_bad:
            issue_presigned_multipart_plan(
                tenant_id="tenant-alpha",
                upload_id="up-bad",
                s3_upload_token="mpu-bad",
                filename=bad_name,
                declared_mime_type="video/mp4",
                total_size_bytes=total_len,
                part_size_bytes=5 * MIB,
                part_checksums=[
                    PartChecksumSpec(part_number=1, content_length=part1_len, sha256_base64=chk1),
                    PartChecksumSpec(part_number=2, content_length=part2_len, sha256_base64=chk2),
                ],
                tenant_max_upload_bytes=50 * MIB,
                ttl_seconds=600,
                signer_config=signer,
                now_utc=now_ts,
            )
        assert exc_bad.value.status_code == 422

    # Reject TTL > 900s, part_size < 5 MiB, part_size > 100 MiB, part_count > 1000, or total > tenant cap.
    for bad_ttl, bad_part_sz, bad_total in [
        (901, 5 * MIB, total_len),
        (300, 4 * MIB, 4 * MIB),
        (300, 101 * MIB, 101 * MIB),
        (300, 5 * MIB, 60 * MIB),  # > 50 MiB tenant_max_upload_bytes
        (300, 5 * MIB, 5005 * MIB),  # 1001 parts > 1000 max
    ]:
        with pytest.raises(UploadSecurityValidationError) as exc_bounds:
            issue_presigned_multipart_plan(
                tenant_id="tenant-alpha",
                upload_id="up-bounds",
                s3_upload_token="mpu-bounds",
                filename="clean.mp4",
                declared_mime_type="video/mp4",
                total_size_bytes=bad_total,
                part_size_bytes=bad_part_sz,
                part_checksums=[PartChecksumSpec(part_number=1, content_length=bad_total, sha256_base64=chk1)],
                tenant_max_upload_bytes=50 * MIB if bad_total != 5005 * MIB else 6000 * MIB,
                ttl_seconds=bad_ttl,
                signer_config=signer,
                now_utc=now_ts,
            )
        assert exc_bounds.value.status_code == 422


def test_inspect_upload_header_bytes_authentic_containers_and_polyglot_spoof_blocker() -> None:
    valid_headers: list[tuple[str, bytes]] = [
        ("video/mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64),
        ("video/quicktime", b"\x00\x00\x00\x14ftypqt  \x20\x05\x03\x00qt  " + b"\x00" * 64),
        ("video/webm", b"\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm\x42\x87\x81\x02" + b"\x00" * 64),
        ("audio/wav", b"RIFF\x24\x80\x00\x00WAVEfmt \x10\x00\x00\x00" + b"\x00" * 64),
        ("audio/mpeg", b"ID3\x04\x00\x00\x00\x00\x00\x21TIT2" + b"\x00" * 64),
        ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 64),
        ("image/jpeg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x00" * 64),
        ("image/webp", b"RIFF\x40\x01\x00\x00WEBPVP8 " + b"\x00" * 64),
    ]
    for mime, hdr in valid_headers:
        res = inspect_upload_header_bytes(hdr, declared_mime_type=mime)
        assert res.safe is True
        assert res.detected_mime_type == mime

    # Polyglot & spoofed payloads MUST raise UploadMimeSpoofError (415 / 422).
    spoof_cases: list[tuple[str, bytes]] = [
        ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32 + b"<svg onload=alert(1)>"),
        ("video/mp4", b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"<script>fetch('/')</script>"),
        ("image/jpeg", b"<!DOCTYPE html><html><body>not a jpeg</body></html>"),
        ("video/mp4", b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64),
        ("audio/mpeg", b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64),
        ("audio/wav", b"#!/bin/sh\necho pwned\n" + b"\x00" * 64),
        ("image/jpeg", b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 40 + b"PK\x01\x02\x14\x03"),
        ("video/mp4", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 64),  # PNG disguised as MP4
    ]
    for declared_mime, bad_hdr in spoof_cases:
        with pytest.raises(UploadMimeSpoofError) as exc_spoof:
            inspect_upload_header_bytes(bad_hdr, declared_mime_type=declared_mime)
        assert exc_spoof.value.status_code in (415, 422)


def test_verify_complete_multipart_manifest_contiguity_min_part_size_and_composite_etag() -> None:
    p1_md5 = hashlib.md5(b"part-one", usedforsecurity=False).digest()
    p2_md5 = hashlib.md5(b"part-two", usedforsecurity=False).digest()
    expected_etag = f"{hashlib.md5(p1_md5 + p2_md5, usedforsecurity=False).hexdigest()}-2"

    p1_sha = hashlib.sha256(b"part-one").hexdigest()
    p2_sha = hashlib.sha256(b"part-two").hexdigest()

    verified = verify_complete_multipart_manifest(
        upload_id="up-manifest-01",
        declared_total_bytes=(5 * MIB) + (1 * MIB),
        completed_parts=[
            CompletedPartRecord(part_number=1, size_bytes=5 * MIB, etag=f'"{p1_md5.hex()}"', sha256_hex=p1_sha),
            CompletedPartRecord(part_number=2, size_bytes=1 * MIB, etag=f'"{p2_md5.hex()}"', sha256_hex=p2_sha),
        ],
        expected_composite_etag=expected_etag,
        expected_part_sha256_hex=(p1_sha, p2_sha),
    )
    assert verified.composite_etag == expected_etag
    assert verified.part_count == 2
    assert verified.total_size_bytes == 6 * MIB

    # Gap in part numbers (1, 3) -> 422
    with pytest.raises(UploadSecurityValidationError) as exc_gap:
        verify_complete_multipart_manifest(
            upload_id="up-gap",
            declared_total_bytes=6 * MIB,
            completed_parts=[
                CompletedPartRecord(part_number=1, size_bytes=5 * MIB, etag=p1_md5.hex(), sha256_hex=p1_sha),
                CompletedPartRecord(part_number=3, size_bytes=1 * MIB, etag=p2_md5.hex(), sha256_hex=p2_sha),
            ],
        )
    assert exc_gap.value.status_code == 422

    # Non-final part < 5 MiB -> 422
    with pytest.raises(UploadSecurityValidationError) as exc_small:
        verify_complete_multipart_manifest(
            upload_id="up-small-part",
            declared_total_bytes=5 * MIB,
            completed_parts=[
                CompletedPartRecord(part_number=1, size_bytes=3 * MIB, etag=p1_md5.hex(), sha256_hex=p1_sha),
                CompletedPartRecord(part_number=2, size_bytes=2 * MIB, etag=p2_md5.hex(), sha256_hex=p2_sha),
            ],
        )
    assert exc_small.value.status_code == 422

    # Size over-delivery or composite ETag tamper -> 422
    with pytest.raises(UploadSecurityValidationError) as exc_over:
        verify_complete_multipart_manifest(
            upload_id="up-over",
            declared_total_bytes=6 * MIB,
            completed_parts=[
                CompletedPartRecord(part_number=1, size_bytes=5 * MIB, etag=p1_md5.hex(), sha256_hex=p1_sha),
                CompletedPartRecord(part_number=2, size_bytes=2 * MIB, etag=p2_md5.hex(), sha256_hex=p2_sha),
            ],
        )
    assert exc_over.value.status_code == 422

    with pytest.raises(UploadSecurityValidationError) as exc_etag:
        verify_complete_multipart_manifest(
            upload_id="up-bad-etag",
            declared_total_bytes=6 * MIB,
            completed_parts=[
                CompletedPartRecord(part_number=1, size_bytes=5 * MIB, etag=p1_md5.hex(), sha256_hex=p1_sha),
                CompletedPartRecord(part_number=2, size_bytes=1 * MIB, etag=p2_md5.hex(), sha256_hex=p2_sha),
            ],
            expected_composite_etag="0" * 32 + "-2",
        )
    assert exc_etag.value.status_code == 422


def test_presigned_upload_store_wal_quotas_reaper_isolation_receipt_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "presigned_uploads.sqlite3"
    signer = _synth_signer_config()
    receipt_key = _synth_receipt_key()

    store = PresignedUploadStore(
        db_path,
        receipt_signing_key=receipt_key,
        signer_config=signer,
    )

    # Secret redaction in repr and str for both store and signer_config.
    for rendered in (repr(store), str(store), repr(signer), str(signer)):
        assert receipt_key.decode("utf-8") not in rendered
        assert signer.signing_key_material not in rendered
    assert "[REDACTED]" in repr(store)

    # Symlink DB path rejected with 422.
    sym_db = tmp_path / "symlink_uploads.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(UploadSecurityValidationError) as exc_sym:
        PresignedUploadStore(sym_db, receipt_signing_key=receipt_key, signer_config=signer)
    assert exc_sym.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        disk_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(disk_mode).lower() == "wal"
    pragmas = store.inspect_connection_pragmas()
    assert pragmas == {"journal_mode": "wal", "busy_timeout": 5000, "foreign_keys": 1}

    t0 = datetime(2026, 11, 12, 6, 0, 0, tzinfo=UTC)
    p1_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"X" * 128
    p2_bytes = b"Y" * 128
    p1_sha_b64 = _b64_sha256(p1_bytes)
    p2_sha_b64 = _b64_sha256(p2_bytes)
    p1_sha_hex = hashlib.sha256(p1_bytes).hexdigest()
    p2_sha_hex = hashlib.sha256(p2_bytes).hexdigest()
    p1_md5_hex = hashlib.md5(p1_bytes, usedforsecurity=False).hexdigest()
    p2_md5_hex = hashlib.md5(p2_bytes, usedforsecurity=False).hexdigest()

    idem_1 = "init101"
    idem_2 = "init102"
    idem_3 = "init103"

    # Initiate 8 MiB upload against 10 MiB concurrent tenant quota.
    sess_1 = store.initiate_upload(
        tenant_id="tenant-alpha",
        upload_id="up-101",
        idempotency_key=idem_1,
        filename="episode_cut.mp4",
        declared_mime_type="video/mp4",
        total_size_bytes=8 * MIB,
        part_size_bytes=5 * MIB,
        part_checksums=[
            PartChecksumSpec(part_number=1, content_length=5 * MIB, sha256_base64=p1_sha_b64),
            PartChecksumSpec(part_number=2, content_length=3 * MIB, sha256_base64=p2_sha_b64),
        ],
        tenant_max_upload_bytes=50 * MIB,
        tenant_concurrent_quota_bytes=10 * MIB,
        ttl_seconds=600,
        now_utc=t0,
    )
    assert sess_1.status == "IN_PROGRESS"

    # Idempotent replay succeeds; mutated payload on same idempotency_key -> 409.
    replay_1 = store.initiate_upload(
        tenant_id="tenant-alpha",
        upload_id="up-101",
        idempotency_key=idem_1,
        filename="episode_cut.mp4",
        declared_mime_type="video/mp4",
        total_size_bytes=8 * MIB,
        part_size_bytes=5 * MIB,
        part_checksums=[
            PartChecksumSpec(part_number=1, content_length=5 * MIB, sha256_base64=p1_sha_b64),
            PartChecksumSpec(part_number=2, content_length=3 * MIB, sha256_base64=p2_sha_b64),
        ],
        tenant_max_upload_bytes=50 * MIB,
        tenant_concurrent_quota_bytes=10 * MIB,
        ttl_seconds=600,
        now_utc=t0,
    )
    assert replay_1.plan.s3_upload_token == sess_1.plan.s3_upload_token

    with pytest.raises(UploadSessionConflictError) as exc_conflict:
        store.initiate_upload(
            tenant_id="tenant-alpha",
            upload_id="up-101",
            idempotency_key=idem_1,
            filename="different_file.mp4",
            declared_mime_type="video/mp4",
            total_size_bytes=8 * MIB,
            part_size_bytes=5 * MIB,
            part_checksums=[
                PartChecksumSpec(part_number=1, content_length=5 * MIB, sha256_base64=p1_sha_b64),
                PartChecksumSpec(part_number=2, content_length=3 * MIB, sha256_base64=p2_sha_b64),
            ],
            tenant_max_upload_bytes=50 * MIB,
            tenant_concurrent_quota_bytes=10 * MIB,
            ttl_seconds=600,
            now_utc=t0,
        )
    assert exc_conflict.value.status_code == 409

    # Concurrent active upload quota exceeded (8 MiB + 4 MiB > 10 MiB) -> 429 UploadQuotaExceededError!
    with pytest.raises(UploadQuotaExceededError) as exc_quota:
        store.initiate_upload(
            tenant_id="tenant-alpha",
            upload_id="up-102",
            idempotency_key=idem_2,
            filename="second_clip.mp4",
            declared_mime_type="video/mp4",
            total_size_bytes=4 * MIB,
            part_size_bytes=5 * MIB,
            part_checksums=[
                PartChecksumSpec(part_number=1, content_length=4 * MIB, sha256_base64=p1_sha_b64),
            ],
            tenant_max_upload_bytes=50 * MIB,
            tenant_concurrent_quota_bytes=10 * MIB,
            ttl_seconds=600,
            now_utc=t0,
        )
    assert exc_quota.value.status_code == 429

    # Reaping abandoned IN_PROGRESS upload past abandon_timeout_s frees tenant quota!
    reap_report = reap_abandoned_multipart_uploads(
        store,
        now_utc=t0 + timedelta(seconds=1801),
        abandon_timeout_s=1800,
    )
    assert reap_report.reaped_upload_ids == ("up-101",)
    assert reap_report.total_freed_bytes == 8 * MIB

    # Now initiating up-103 (8 MiB) succeeds cleanly and completes with verified header + manifest!
    sess_3 = store.initiate_upload(
        tenant_id="tenant-alpha",
        upload_id="up-103",
        idempotency_key=idem_3,
        filename="verified_master.mp4",
        declared_mime_type="video/mp4",
        total_size_bytes=8 * MIB,
        part_size_bytes=5 * MIB,
        part_checksums=[
            PartChecksumSpec(part_number=1, content_length=5 * MIB, sha256_base64=p1_sha_b64),
            PartChecksumSpec(part_number=2, content_length=3 * MIB, sha256_base64=p2_sha_b64),
        ],
        tenant_max_upload_bytes=50 * MIB,
        tenant_concurrent_quota_bytes=10 * MIB,
        ttl_seconds=600,
        now_utc=t0 + timedelta(seconds=1900),
    )
    assert sess_3.status == "IN_PROGRESS"

    completed = store.complete_upload(
        tenant_id="tenant-alpha",
        upload_id="up-103",
        header_bytes=p1_bytes,
        completed_parts=[
            CompletedPartRecord(part_number=1, size_bytes=5 * MIB, etag=p1_md5_hex, sha256_hex=p1_sha_hex),
            CompletedPartRecord(part_number=2, size_bytes=3 * MIB, etag=p2_md5_hex, sha256_hex=p2_sha_hex),
        ],
        now_utc=t0 + timedelta(seconds=1950),
    )
    assert completed.status == "COMPLETED"
    assert completed.receipt is not None
    assert verify_upload_clearance_receipt(completed.receipt, signing_key=receipt_key) is True

    # Cross-tenant isolation -> 404 UploadSessionNotFoundError.
    with pytest.raises(UploadSessionNotFoundError) as exc_404:
        store.get_upload_session(tenant_id="tenant-bravo", upload_id="up-103")
    assert exc_404.value.status_code == 404

    # Direct receipt tamper and SQLite row tamper -> 422 UploadSecurityValidationError.
    tampered_receipt = completed.receipt.model_copy(update={"total_size_bytes": 999})
    with pytest.raises(UploadSecurityValidationError) as exc_tamper_mem:
        verify_upload_clearance_receipt(tampered_receipt, signing_key=receipt_key)
    assert exc_tamper_mem.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE upload_sessions SET composite_etag = ? WHERE upload_id = ?",
            ("tampered-etag-99", "up-103"),
        )
        conn.commit()

    with pytest.raises(UploadSecurityValidationError) as exc_tamper_db:
        store.get_upload_session(tenant_id="tenant-alpha", upload_id="up-103")
    assert exc_tamper_db.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "presigned_upload_guard.py"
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
