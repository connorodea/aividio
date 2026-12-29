from __future__ import annotations

import ast
import json
import secrets
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.config import Config
from moto import mock_aws

from video_studio.media_backup import (
    MediaBackupEntry,
    MediaBackupError,
    MediaBackupManifest,
    MediaBackupNotFoundError,
    MediaBackupStore,
    backup_all_tenants_media,
    backup_tenant_media,
    compute_manifest_hmac,
    plan_media_backup_retention,
    restore_tenant_media,
)
from video_studio.objectstore import S3ObjectStore

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "media_backup.py"
TEST_PATH = Path(__file__).resolve()
BUCKET = "ff-offsite-backups"


@pytest.fixture()
def s3_env():
    with mock_aws():
        aws_key = "test-" + secrets.token_hex(6)
        aws_sec = "mock-" + secrets.token_hex(8)
        client = boto3.client(
            "s3",
            region_name="us-east-1",
            config=Config(signature_version="s3v4"),
            aws_access_key_id=aws_key,
            aws_secret_access_key=aws_sec,
        )
        store = S3ObjectStore(bucket=BUCKET, client=client)
        store.ensure_bucket()
        yield store, client


def _write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_nightly_incremental_deduplication_and_multi_tenant_backup(s3_env, tmp_path: Path) -> None:
    store, client = s3_env
    client.upload_file = MagicMock(wraps=client.upload_file)

    data_dir = tmp_path / "data"
    tenant_1 = uuid.uuid4()
    tenant_2 = uuid.uuid4()
    job_1 = uuid.uuid4()
    job_2 = uuid.uuid4()
    upload_1 = uuid.uuid4()
    sign_key = secrets.token_hex(24)

    t1_root = data_dir / "tenants" / str(tenant_1)
    _write_file(t1_root / "jobs" / str(job_1) / "output.mp4", b"\x00\x00\x00\x18ftypmp42-job1-video")
    _write_file(t1_root / "jobs" / str(job_1) / "captions.srt", b"1\n00:00:00,000 --> 00:00:01,500\nHello\n")
    _write_file(t1_root / "jobs" / str(job_1) / "cover.jpg", b"\xff\xd8\xff\xe0cover-jpeg-bytes")
    _write_file(t1_root / "uploads" / str(upload_1) / "source", b"raw-source-upload-stream")
    # Transient scratch artifacts that must be ignored:
    _write_file(t1_root / "jobs" / str(job_1) / "output.mp4.partial", b"incomplete-mp4")
    _write_file(t1_root / "jobs" / str(job_1) / "timeline.json.download", b"temp-download")
    _write_file(t1_root / "jobs" / str(job_1) / "work" / "scene_01.mp4", b"scratch-scene")
    _write_file(t1_root / "tmp" / "probe.tmp", b"scratch-probe")

    nightly_1 = backup_tenant_media(
        data_dir,
        tenant_1,
        object_store=store,
        signing_secret=sign_key,
        snapshot_id="nightly-20261111-01",
    )
    assert nightly_1.total_files == 4
    assert nightly_1.uploaded_files == 4
    assert nightly_1.deduplicated_files == 0
    rel_paths_1 = [e.rel_path for e in nightly_1.entries]
    assert rel_paths_1 == sorted(
        [
            f"jobs/{job_1}/output.mp4",
            f"jobs/{job_1}/captions.srt",
            f"jobs/{job_1}/cover.jpg",
            f"uploads/{upload_1}/source",
        ]
    )
    by_rel = {e.rel_path: e for e in nightly_1.entries}
    assert by_rel[f"jobs/{job_1}/output.mp4"].content_type == "video/mp4"
    assert by_rel[f"jobs/{job_1}/captions.srt"].content_type == "application/x-subrip"
    assert by_rel[f"jobs/{job_1}/cover.jpg"].content_type == "image/jpeg"
    # 4 unique blobs + 1 signed manifest JSON
    assert client.upload_file.call_count == 5

    # Simulate raw upload cleanup after render, leaving 3 unchanged job_1 files + 1 new job_2 file:
    (t1_root / "uploads" / str(upload_1) / "source").unlink()
    _write_file(t1_root / "jobs" / str(job_2) / "output.mp4", b"\x00\x00\x00\x18ftypmp42-job2-fresh")
    client.upload_file.reset_mock()

    nightly_2 = backup_tenant_media(
        data_dir,
        tenant_1,
        object_store=store,
        signing_secret=sign_key,
        snapshot_id="nightly-20261112-01",
    )
    assert nightly_2.total_files == 4
    assert nightly_2.deduplicated_files == 3
    assert nightly_2.uploaded_files == 1
    uploaded_s3_keys = [call.args[2] for call in client.upload_file.call_args_list]
    unchanged_blob_keys = {
        by_rel[f"jobs/{job_1}/output.mp4"].blob_key,
        by_rel[f"jobs/{job_1}/captions.srt"].blob_key,
        by_rel[f"jobs/{job_1}/cover.jpg"].blob_key,
    }
    assert unchanged_blob_keys.isdisjoint(uploaded_s3_keys)
    # Exactly 1 new blob + 1 manifest uploaded:
    assert len(uploaded_s3_keys) == 2

    # Multi-tenant sweep:
    _write_file(data_dir / "tenants" / str(tenant_2) / "jobs" / str(uuid.uuid4()) / "output.mp4", b"tenant2-mp4")
    all_manifests = backup_all_tenants_media(
        data_dir,
        object_store=store,
        signing_secret=sign_key,
    )
    assert {m.tenant_id for m in all_manifests} == {str(tenant_1), str(tenant_2)}


def test_aes256_gcm_encrypted_backup_point_in_time_restore_and_tamper_defenses(
    s3_env,
    tmp_path: Path,
) -> None:
    store, client = s3_env
    data_dir = tmp_path / "live_data"
    tenant_id = uuid.uuid4()
    job_id = uuid.uuid4()
    upload_id = uuid.uuid4()

    enc_key = secrets.token_bytes(32)
    sign_secret = secrets.token_hex(24)

    mp4_bytes = b"PLAINTEXT_MP4_MARKER_99887766" * 3000  # > 64 KiB multi-chunk streaming check
    meta_bytes = b'{"title": "CONFIDENTIAL_TENANT_VIDEO_TITLE", "hashtags": ["#ocean"]}'
    upload_bytes = b"SENSITIVE_VOICEOVER_WAV_PAYLOAD"

    t_root = data_dir / "tenants" / str(tenant_id)
    _write_file(t_root / "jobs" / str(job_id) / "output.mp4", mp4_bytes)
    _write_file(t_root / "jobs" / str(job_id) / "metadata.json", meta_bytes)
    _write_file(t_root / "uploads" / str(upload_id) / "source", upload_bytes)

    manifest = backup_tenant_media(
        data_dir,
        tenant_id,
        object_store=store,
        signing_secret=sign_secret,
        encryption_key=enc_key,
        snapshot_id="enc-snap-001",
    )
    assert manifest.encrypted is True
    assert manifest.uploaded_files == 3

    for entry in manifest.entries:
        assert entry.blob_key.endswith(".enc")
        raw_s3 = client.get_object(Bucket=BUCKET, Key=entry.blob_key)["Body"].read()
        assert b"PLAINTEXT_MP4_MARKER" not in raw_s3
        assert b"CONFIDENTIAL_TENANT_VIDEO_TITLE" not in raw_s3
        assert b"SENSITIVE_VOICEOVER_WAV_PAYLOAD" not in raw_s3

    # Wipe live local storage completely and verify clean point-in-time restore:
    shutil.rmtree(data_dir)
    restore_dir = tmp_path / "restored_data"
    receipt = restore_tenant_media(
        restore_dir,
        tenant_id,
        manifest.snapshot_id,
        object_store=store,
        signing_secret=sign_secret,
        encryption_key=enc_key,
    )
    assert receipt.restored_files == 3
    assert receipt.encrypted is True
    restored_tenant = restore_dir / "tenants" / str(tenant_id)
    assert (restored_tenant / "jobs" / str(job_id) / "output.mp4").read_bytes() == mp4_bytes
    assert (restored_tenant / "jobs" / str(job_id) / "metadata.json").read_bytes() == meta_bytes
    assert (restored_tenant / "uploads" / str(upload_id) / "source").read_bytes() == upload_bytes

    # 1. Wrong encryption key -> 422, 0 files written
    bad_key_dir = tmp_path / "bad_enc"
    with pytest.raises(MediaBackupError) as exc_key:
        restore_tenant_media(
            bad_key_dir,
            tenant_id,
            manifest.snapshot_id,
            object_store=store,
            signing_secret=sign_secret,
            encryption_key=secrets.token_bytes(32),
        )
    assert exc_key.value.status_code == 422
    assert list(bad_key_dir.rglob("*")) == [] or all(p.is_dir() for p in bad_key_dir.rglob("*"))

    # 2. Wrong signing secret -> 422, 0 files written
    bad_sig_dir = tmp_path / "bad_sig"
    with pytest.raises(MediaBackupError) as exc_sig:
        restore_tenant_media(
            bad_sig_dir,
            tenant_id,
            manifest.snapshot_id,
            object_store=store,
            signing_secret=secrets.token_hex(24),
            encryption_key=enc_key,
        )
    assert exc_sig.value.status_code == 422
    assert not bad_sig_dir.exists() or all(p.is_dir() for p in bad_sig_dir.rglob("*"))

    # 3. Signed malicious manifest with path traversal "../escape" -> 422, 0 files written anywhere
    traversal_snap = "traversal-snap-002"
    evil_entry_dict = {
        "rel_path": "../escape.txt",
        "plaintext_sha256": manifest.entries[0].plaintext_sha256,
        "size_bytes": manifest.entries[0].size_bytes,
        "blob_key": manifest.entries[0].blob_key,
        "content_type": "text/plain",
    }
    evil_hmac = compute_manifest_hmac(
        snapshot_id=traversal_snap,
        tenant_id=str(tenant_id),
        created_at=manifest.created_at,
        encrypted=True,
        entries=[evil_entry_dict],
        signing_secret=sign_secret,
    )
    evil_manifest_payload = {
        "snapshot_id": traversal_snap,
        "tenant_id": str(tenant_id),
        "scope_id": "default",
        "created_at": manifest.created_at,
        "encrypted": True,
        "manifest_key": f"tenants/{tenant_id}/backups/manifests/{traversal_snap}.json",
        "total_files": 1,
        "total_bytes": manifest.entries[0].size_bytes,
        "uploaded_files": 1,
        "uploaded_bytes": manifest.entries[0].size_bytes,
        "deduplicated_files": 0,
        "deduplicated_bytes": 0,
        "entries": [evil_entry_dict],
        "manifest_hmac": evil_hmac,
    }
    client.put_object(
        Bucket=BUCKET,
        Key=evil_manifest_payload["manifest_key"],
        Body=json.dumps(evil_manifest_payload).encode("utf-8"),
        ContentType="application/json",
    )
    traversal_target = tmp_path / "traversal_restore"
    with pytest.raises(MediaBackupError) as exc_trav:
        restore_tenant_media(
            traversal_target,
            tenant_id,
            traversal_snap,
            object_store=store,
            signing_secret=sign_secret,
            encryption_key=enc_key,
        )
    assert exc_trav.value.status_code == 422
    assert not (traversal_target / "tenants" / "escape.txt").exists()
    assert not (tmp_path / "escape.txt").exists()

    # 4. Corrupted S3 blob -> 422, 0 partial files left behind
    corrupt_blob_key = manifest.entries[0].blob_key
    raw_cipher = bytearray(client.get_object(Bucket=BUCKET, Key=corrupt_blob_key)["Body"].read())
    raw_cipher[-1] ^= 0xFF
    client.put_object(Bucket=BUCKET, Key=corrupt_blob_key, Body=bytes(raw_cipher))

    corrupt_dir = tmp_path / "corrupt_restore"
    with pytest.raises(MediaBackupError) as exc_corrupt:
        restore_tenant_media(
            corrupt_dir,
            tenant_id,
            manifest.snapshot_id,
            object_store=store,
            signing_secret=sign_secret,
            encryption_key=enc_key,
        )
    assert exc_corrupt.value.status_code == 422
    files_written = [p for p in corrupt_dir.rglob("*") if p.is_file()] if corrupt_dir.exists() else []
    assert files_written == []


def test_gdpr_tenant_delete_prefix_compatibility_and_retention_reference_counting(
    s3_env,
    tmp_path: Path,
) -> None:
    store, client = s3_env
    data_dir = tmp_path / "gdpr_data"
    tenant_erase = uuid.uuid4()
    tenant_keep = uuid.uuid4()
    sign_secret = secrets.token_hex(24)

    _write_file(data_dir / "tenants" / str(tenant_erase) / "jobs" / str(uuid.uuid4()) / "output.mp4", b"erase-me-mp4")
    _write_file(data_dir / "tenants" / str(tenant_keep) / "jobs" / str(uuid.uuid4()) / "output.mp4", b"keep-me-mp4")

    m_erase = backup_tenant_media(
        data_dir,
        tenant_erase,
        object_store=store,
        signing_secret=sign_secret,
        snapshot_id="erase-snap",
    )
    m_keep = backup_tenant_media(
        data_dir,
        tenant_keep,
        object_store=store,
        signing_secret=sign_secret,
        snapshot_id="keep-snap",
    )

    removed = store.delete_prefix(f"tenants/{tenant_erase}/")
    assert removed == 2  # 1 blob + 1 manifest
    assert not store.exists(m_erase.manifest_key)
    assert not store.exists(m_erase.entries[0].blob_key)
    assert not client.list_objects_v2(Bucket=BUCKET, Prefix=f"tenants/{tenant_erase}/").get("Contents")

    # Neighboring tenant backup remains 100% intact and restorable:
    assert store.exists(m_keep.manifest_key)
    assert store.exists(m_keep.entries[0].blob_key)
    verify_restore = tmp_path / "keep_restored"
    rec = restore_tenant_media(
        verify_restore,
        tenant_keep,
        "keep-snap",
        object_store=store,
        signing_secret=sign_secret,
    )
    assert rec.restored_files == 1

    # Retention planner reference-counting proof:
    base_dt = datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
    t_ret = str(uuid.uuid4())
    shared_blob = f"tenants/{t_ret}/backups/blobs/aa/{'a' * 64}"
    orphan_blob = f"tenants/{t_ret}/backups/blobs/bb/{'b' * 64}"
    newest_blob = f"tenants/{t_ret}/backups/blobs/cc/{'c' * 64}"

    def _mk_manifest(snap_id: str, days_ago: int, blob_keys: list[str]) -> MediaBackupManifest:
        entries = [
            MediaBackupEntry(
                rel_path=f"jobs/file_{idx}.mp4",
                plaintext_sha256=bk.rsplit("/", 1)[-1],
                size_bytes=1024,
                blob_key=bk,
                content_type="video/mp4",
            )
            for idx, bk in enumerate(blob_keys)
        ]
        ts = (base_dt - timedelta(days=days_ago)).isoformat()
        mac = compute_manifest_hmac(
            snapshot_id=snap_id,
            tenant_id=t_ret,
            created_at=ts,
            encrypted=False,
            entries=[e.model_dump() for e in entries],
            signing_secret=sign_secret,
        )
        return MediaBackupManifest(
            snapshot_id=snap_id,
            tenant_id=t_ret,
            created_at=ts,
            encrypted=False,
            manifest_key=f"tenants/{t_ret}/backups/manifests/{snap_id}.json",
            total_files=len(entries),
            total_bytes=1024 * len(entries),
            uploaded_files=len(entries),
            uploaded_bytes=1024 * len(entries),
            deduplicated_files=0,
            deduplicated_bytes=0,
            entries=entries,
            manifest_hmac=mac,
        )

    # 30 days ago (expired under keep_daily=2, keep_weekly=1): holds orphan_blob + shared_blob
    old_snap = _mk_manifest("snap-old-30d", 30, [orphan_blob, shared_blob])
    # 1 day ago (retained): holds shared_blob
    yesterday_snap = _mk_manifest("snap-1d", 1, [shared_blob])
    # Today (retained): holds shared_blob + newest_blob
    today_snap = _mk_manifest("snap-0d", 0, [shared_blob, newest_blob])

    plan = plan_media_backup_retention([old_snap, yesterday_snap, today_snap], keep_daily=2, keep_weekly=1)
    assert set(plan.retained_snapshot_ids) == {"snap-0d", "snap-1d"}
    assert plan.expired_snapshot_ids == ["snap-old-30d"]
    assert plan.orphan_blob_keys == [orphan_blob]
    assert shared_blob not in plan.orphan_blob_keys
    assert shared_blob in plan.protected_shared_blob_keys


def test_symlink_containment_sqlite_wal_store_scope_isolation_and_ast_guards(
    s3_env,
    tmp_path: Path,
) -> None:
    store, client = s3_env
    sign_secret = secrets.token_hex(24)
    tenant_id = uuid.uuid4()

    host_secret_file = tmp_path / "host_outside.txt"
    host_secret_file.write_bytes(b"DO_NOT_EXFILTRATE_HOST_FILE")

    # 1. Symlinked data_dir rejected (422)
    real_data = tmp_path / "real_data"
    _write_file(real_data / "tenants" / str(tenant_id) / "jobs" / "j1" / "output.mp4", b"ok-video")
    sym_data = tmp_path / "sym_data"
    sym_data.symlink_to(real_data)
    with pytest.raises(MediaBackupError) as exc_sym_root:
        backup_tenant_media(sym_data, tenant_id, object_store=store, signing_secret=sign_secret)
    assert exc_sym_root.value.status_code == 422

    # 2. Symlinked file inside tenant directory rejected (422) and zero host bytes uploaded
    evil_link = real_data / "tenants" / str(tenant_id) / "jobs" / "j1" / "leak.mp4"
    evil_link.symlink_to(host_secret_file)
    with pytest.raises(MediaBackupError) as exc_sym_file:
        backup_tenant_media(real_data, tenant_id, object_store=store, signing_secret=sign_secret)
    assert exc_sym_file.value.status_code == 422
    assert not client.list_objects_v2(Bucket=BUCKET, Prefix=f"tenants/{tenant_id}/").get("Contents")
    evil_link.unlink()

    # Clean backup now succeeds:
    clean_manifest = backup_tenant_media(
        real_data,
        tenant_id,
        object_store=store,
        signing_secret=sign_secret,
        snapshot_id="clean-snap-1",
        scope_id="ops-alpha",
    )

    # 3. Symlinked restore target directory rejected (422)
    real_restore = tmp_path / "real_restore"
    real_restore.mkdir()
    sym_restore = tmp_path / "sym_restore"
    sym_restore.symlink_to(real_restore)
    with pytest.raises(MediaBackupError) as exc_sym_restore:
        restore_tenant_media(
            sym_restore,
            tenant_id,
            clean_manifest.snapshot_id,
            object_store=store,
            signing_secret=sign_secret,
        )
    assert exc_sym_restore.value.status_code == 422

    # 4. Pre-existing symlink inside restore target tenant tree rejected (422)
    planted_restore = tmp_path / "planted_restore"
    planted_target = planted_restore / "tenants" / str(tenant_id) / "jobs" / "j1" / "output.mp4"
    planted_target.parent.mkdir(parents=True, exist_ok=True)
    planted_target.symlink_to(host_secret_file)
    with pytest.raises(MediaBackupError) as exc_planted:
        restore_tenant_media(
            planted_restore,
            tenant_id,
            clean_manifest.snapshot_id,
            object_store=store,
            signing_secret=sign_secret,
        )
    assert exc_planted.value.status_code == 422
    assert host_secret_file.read_bytes() == b"DO_NOT_EXFILTRATE_HOST_FILE"

    # 5. SQLite WAL MediaBackupStore & 404 cross-scope isolation
    real_db = tmp_path / "real_store.db"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym_store.db"
    sym_db.symlink_to(real_db)
    with pytest.raises(MediaBackupError) as exc_sym_db:
        MediaBackupStore(sym_db)
    assert exc_sym_db.value.status_code == 422

    backup_store = MediaBackupStore(tmp_path / "media_backup.sqlite3")
    assert backup_store.wal_mode() == "wal"

    clean_receipt = restore_tenant_media(
        real_restore,
        tenant_id,
        clean_manifest.snapshot_id,
        object_store=store,
        signing_secret=sign_secret,
        scope_id="ops-alpha",
    )
    backup_store.save_manifest(clean_manifest)
    backup_store.save_restore_receipt(clean_receipt)

    assert backup_store.get_manifest(clean_manifest.snapshot_id, scope_id="ops-alpha").total_files == 1
    assert backup_store.get_restore_receipt(clean_receipt.receipt_id, scope_id="ops-alpha").restored_files == 1
    assert len(backup_store.list_manifests(tenant_id=tenant_id, scope_id="ops-alpha")) == 1
    assert backup_store.list_manifests(tenant_id=tenant_id, scope_id="ops-beta") == []

    with pytest.raises(MediaBackupNotFoundError) as exc_404_m:
        backup_store.get_manifest(clean_manifest.snapshot_id, scope_id="ops-beta")
    assert exc_404_m.value.status_code == 404

    with pytest.raises(MediaBackupNotFoundError) as exc_404_r:
        backup_store.get_restore_receipt(clean_receipt.receipt_id, scope_id="ops-beta")
    assert exc_404_r.value.status_code == 404

    with pytest.raises(MediaBackupNotFoundError) as exc_404_del:
        backup_store.delete_manifest(clean_manifest.snapshot_id, scope_id="ops-beta")
    assert exc_404_del.value.status_code == 404

    backup_store.delete_manifest(clean_manifest.snapshot_id, scope_id="ops-alpha")
    with pytest.raises(MediaBackupNotFoundError):
        backup_store.get_manifest(clean_manifest.snapshot_id, scope_id="ops-alpha")

    # 6. AST import boundary & token guards
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic", "cryptography", "video_studio"}
    allowed_vs_modules = {"video_studio.objectstore", "video_studio.storage"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
                if root == "video_studio":
                    assert alias.name in allowed_vs_modules
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
            if root == "video_studio":
                assert node.module in allowed_vs_modules

    forbidden_env_prefix = "V" + "S_"
    for path in (MODULE_PATH, TEST_PATH):
        content = path.read_text(encoding="utf-8")
        assert forbidden_env_prefix not in content
