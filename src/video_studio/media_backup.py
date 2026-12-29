"""Content-addressed off-site tenant media backup, AES-256-GCM encryption, and verified point-in-time restore.

Closes ``prod-readiness-2026-11-11.json`` Top Blocker #2 (lines 283-284) and Data Safety gap (line 141):
- Replicates ``<data_dir>/tenants/<tenant_uuid>/`` media artifacts off-site to S3-compatible object storage
  under ``tenants/<tenant_uuid>/backups/...`` (compatible with ``S3ObjectStore.delete_prefix`` GDPR erasure).
- Deduplicates unchanged content-addressed SHA-256 blobs across nightly runs (zero redundant uploads).
- Supports client-side AES-256-GCM authenticated encryption binding ``(tenant_id, plaintext_sha256)`` as AAD
  and HMAC-SHA256 signed manifests verified prior to atomic point-in-time restore.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import stat
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from video_studio.objectstore import ObjectStore, S3ObjectStore
from video_studio.storage import DOWNLOADABLE

CHUNK_SIZE_BYTES = 64 * 1024
AES_KEY_BYTES = 32
AES_GCM_NONCE_BYTES = 12
AES_GCM_TAG_BYTES = 16
ENVELOPE_MAGIC = b"FFMB1"
MIN_SIGNING_SECRET_LEN = 16

TRANSIENT_DIR_NAMES = frozenset({"work", "tmp", "__pycache__"})
TRANSIENT_FILE_SUFFIXES = (".partial", ".download", ".tmp", ".part")

_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class MediaBackupError(ValueError):
    """Raised when backup/restore input, integrity, signature, or symlink checks fail (HTTP 422)."""

    status_code: int = 422

    def __init__(self, message: str, *, code: str = "media_backup_error") -> None:
        super().__init__(message)
        self.code = code
        self.status_code = 422


class MediaBackupNotFoundError(LookupError):
    """Raised when a backup manifest or restore receipt is absent in the caller's scope (HTTP 404)."""

    status_code: int = 404

    def __init__(self, message: str, *, code: str = "media_backup_not_found") -> None:
        super().__init__(message)
        self.code = code
        self.status_code = 404


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _default_snapshot_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"snap_{stamp}_{secrets.token_hex(4)}"


def _validate_scope_id(scope_id: str) -> str:
    if not isinstance(scope_id, str) or not _SCOPE_ID_RE.fullmatch(scope_id):
        raise MediaBackupError("scope_id must be 1..128 safe ASCII characters")
    return scope_id


def _validate_snapshot_id(snapshot_id: str) -> str:
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id) or ".." in snapshot_id:
        raise MediaBackupError(f"Invalid snapshot_id: {snapshot_id!r}")
    return snapshot_id


def _parse_tenant_uuid(tenant_id: uuid.UUID | str) -> uuid.UUID:
    if isinstance(tenant_id, uuid.UUID):
        return tenant_id
    if not isinstance(tenant_id, str):
        raise MediaBackupError("tenant_id must be a UUID or UUID string")
    try:
        return uuid.UUID(tenant_id)
    except ValueError as exc:
        raise MediaBackupError(f"Invalid tenant UUID: {tenant_id!r}") from exc


def _validate_signing_secret(signing_secret: str) -> bytes:
    if not isinstance(signing_secret, str) or len(signing_secret.strip()) < MIN_SIGNING_SECRET_LEN:
        raise MediaBackupError(f"signing_secret must be at least {MIN_SIGNING_SECRET_LEN} non-whitespace characters")
    return signing_secret.encode("utf-8")


def _validate_encryption_key(encryption_key: bytes | None) -> bytes | None:
    if encryption_key is None:
        return None
    if not isinstance(encryption_key, bytes) or len(encryption_key) != AES_KEY_BYTES:
        raise MediaBackupError("encryption_key must be exact 32-byte key material for AES-256-GCM")
    return encryption_key


def _validate_rel_path(rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path:
        raise MediaBackupError("rel_path must be a non-empty relative POSIX path", code="path_traversal_rejected")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise MediaBackupError(f"Unsafe rel_path rejected: {rel_path!r}", code="path_traversal_rejected")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MediaBackupError(f"Traversal segment in rel_path rejected: {rel_path!r}", code="path_traversal_rejected")
    return "/".join(parts)


def _infer_content_type(filename: str) -> str:
    known = DOWNLOADABLE.get(filename)
    if known is not None:
        return known
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _build_aad(tenant_uuid: uuid.UUID, plaintext_sha256: str) -> bytes:
    return f"tenant:{tenant_uuid}:sha256:{plaintext_sha256}".encode("ascii")


def _blob_object_key(tenant_uuid: uuid.UUID, plaintext_sha256: str, *, encrypted: bool) -> str:
    suffix = ".enc" if encrypted else ""
    return f"tenants/{tenant_uuid}/backups/blobs/{plaintext_sha256[:2]}/{plaintext_sha256}{suffix}"


def _manifest_object_key(tenant_uuid: uuid.UUID, snapshot_id: str) -> str:
    return f"tenants/{tenant_uuid}/backups/manifests/{snapshot_id}.json"


# ---------------------------------------------------------------------------
# Data Models & Canonical HMAC Signing
# ---------------------------------------------------------------------------


class MediaBackupEntry(BaseModel):
    """Single content-addressed tenant file entry in a signed backup manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: str
    plaintext_sha256: str
    size_bytes: int = Field(ge=0)
    blob_key: str
    content_type: str


class MediaBackupManifest(BaseModel):
    """Signed point-in-time off-site backup manifest for one tenant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str
    tenant_id: str
    scope_id: str = "default"
    created_at: str
    encrypted: bool
    manifest_key: str
    total_files: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    uploaded_files: int = Field(ge=0)
    uploaded_bytes: int = Field(ge=0)
    deduplicated_files: int = Field(ge=0)
    deduplicated_bytes: int = Field(ge=0)
    entries: list[MediaBackupEntry]
    manifest_hmac: str


class MediaRestoreReceipt(BaseModel):
    """Verified point-in-time restore receipt for a tenant media snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str = Field(default_factory=lambda: f"rst_{uuid.uuid4().hex[:16]}")
    scope_id: str = "default"
    tenant_id: str
    snapshot_id: str
    restored_at: str = Field(default_factory=_utc_now_iso)
    target_tenant_dir: str
    encrypted: bool
    restored_files: int = Field(ge=0)
    restored_bytes: int = Field(ge=0)
    restored_paths: list[str]


class MediaRetentionPlan(BaseModel):
    """Reference-safe GFS snapshot retention plan protecting shared deduplicated blobs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    keep_daily: int
    keep_weekly: int
    retained_snapshot_ids: list[str]
    expired_snapshot_ids: list[str]
    expired_manifest_keys: list[str]
    retained_blob_keys: list[str]
    protected_shared_blob_keys: list[str]
    orphan_blob_keys: list[str]


def compute_manifest_hmac(
    *,
    snapshot_id: str,
    tenant_id: str,
    created_at: str,
    encrypted: bool,
    entries: Sequence[MediaBackupEntry | Mapping[str, Any]],
    signing_secret: str,
) -> str:
    """Compute canonical HMAC-SHA256 signature binding snapshot metadata and every file entry."""
    key_bytes = _validate_signing_secret(signing_secret)
    normalized_entries: list[dict[str, Any]] = []
    for item in entries:
        data = item.model_dump() if isinstance(item, MediaBackupEntry) else dict(item)
        normalized_entries.append(
            {
                "blob_key": str(data["blob_key"]),
                "content_type": str(data["content_type"]),
                "plaintext_sha256": str(data["plaintext_sha256"]),
                "rel_path": str(data["rel_path"]),
                "size_bytes": int(data["size_bytes"]),
            }
        )
    canonical_payload = json.dumps(
        {
            "created_at": created_at,
            "encrypted": bool(encrypted),
            "entries": normalized_entries,
            "snapshot_id": snapshot_id,
            "tenant_id": tenant_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key_bytes, canonical_payload, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Safe Filesystem Traversal & Streaming Hash / Crypto Helpers
# ---------------------------------------------------------------------------


def _ensure_no_symlink_data_root(data_dir: Path, *, must_exist: bool) -> Path:
    if data_dir.is_symlink() or data_dir.parent.is_symlink():
        raise MediaBackupError(f"data_dir must not be a symbolic link: {data_dir}", code="symlink_rejected")
    if must_exist:
        try:
            resolved = data_dir.resolve(strict=True)
        except OSError as exc:
            raise MediaBackupError(f"data_dir does not exist: {data_dir}") from exc
        if not resolved.is_dir():
            raise MediaBackupError(f"data_dir is not a directory: {data_dir}")
        return resolved

    data_dir.mkdir(parents=True, exist_ok=True)
    if data_dir.is_symlink():
        raise MediaBackupError(f"data_dir must not be a symbolic link: {data_dir}", code="symlink_rejected")
    return data_dir.resolve(strict=True)


def _is_transient_file(filename: str) -> bool:
    return filename.endswith(TRANSIENT_FILE_SUFFIXES) or filename.startswith(".tmp")


def _collect_tenant_files(tenant_dir: Path, resolved_tenant_dir: Path) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []

    def _walk(current_dir: Path, rel_parts: tuple[str, ...]) -> None:
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise MediaBackupError(f"Failed scanning tenant directory {current_dir}") from exc

        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink() or entry_path.is_symlink():
                raise MediaBackupError(
                    f"Symbolic link refused inside tenant media tree: {entry_path}",
                    code="symlink_rejected",
                )
            next_parts = (*rel_parts, entry.name)
            if entry.is_dir(follow_symlinks=False):
                if entry.name in TRANSIENT_DIR_NAMES:
                    continue
                resolved_sub = entry_path.resolve(strict=True)
                if not resolved_sub.is_relative_to(resolved_tenant_dir):
                    raise MediaBackupError(
                        f"Directory escaped tenant root containment: {entry_path}",
                        code="path_traversal_rejected",
                    )
                _walk(entry_path, next_parts)
            elif entry.is_file(follow_symlinks=False):
                if _is_transient_file(entry.name):
                    continue
                resolved_file = entry_path.resolve(strict=True)
                if not resolved_file.is_relative_to(resolved_tenant_dir):
                    raise MediaBackupError(
                        f"File escaped tenant root containment: {entry_path}",
                        code="path_traversal_rejected",
                    )
                collected.append(("/".join(next_parts), entry_path))
            else:
                raise MediaBackupError(f"Unsupported special filesystem entry refused: {entry_path}")

    _walk(tenant_dir, ())
    collected.sort(key=lambda pair: pair[0])
    return collected


def _stage_and_hash_file(src_path: Path, staged_dest: Path) -> tuple[str, int]:
    if src_path.is_symlink():
        raise MediaBackupError(f"Symbolic link refused: {src_path}", code="symlink_rejected")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(src_path, flags)
    except OSError as exc:
        raise MediaBackupError(f"Failed opening tenant file with O_NOFOLLOW: {src_path}") from exc

    digest = hashlib.sha256()
    total_bytes = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MediaBackupError(f"Tenant media entry must be a regular file: {src_path}")
        with staged_dest.open("wb") as out_f:
            while True:
                chunk = os.read(fd, CHUNK_SIZE_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                out_f.write(chunk)
                total_bytes += len(chunk)
    finally:
        os.close(fd)

    return digest.hexdigest(), total_bytes


def _encrypt_file_aes256_gcm(
    plain_path: Path,
    enc_dest: Path,
    *,
    encryption_key: bytes,
    tenant_uuid: uuid.UUID,
    plaintext_sha256: str,
) -> None:
    nonce = secrets.token_bytes(AES_GCM_NONCE_BYTES)
    aad = _build_aad(tenant_uuid, plaintext_sha256)
    plaintext = plain_path.read_bytes()
    ciphertext = AESGCM(encryption_key).encrypt(nonce, plaintext, aad)
    enc_dest.write_bytes(ENVELOPE_MAGIC + nonce + ciphertext)


def _decrypt_bytes_aes256_gcm(
    raw_envelope: bytes,
    *,
    encryption_key: bytes,
    tenant_uuid: uuid.UUID,
    plaintext_sha256: str,
) -> bytes:
    min_len = len(ENVELOPE_MAGIC) + AES_GCM_NONCE_BYTES + AES_GCM_TAG_BYTES
    if len(raw_envelope) < min_len or not raw_envelope.startswith(ENVELOPE_MAGIC):
        raise MediaBackupError("Malformed encrypted backup blob envelope", code="decryption_failed")
    nonce_start = len(ENVELOPE_MAGIC)
    ct_start = nonce_start + AES_GCM_NONCE_BYTES
    nonce = raw_envelope[nonce_start:ct_start]
    ciphertext = raw_envelope[ct_start:]
    aad = _build_aad(tenant_uuid, plaintext_sha256)
    try:
        return AESGCM(encryption_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise MediaBackupError(
            "AES-256-GCM authentication tag verification failed on backup blob",
            code="decryption_failed",
        ) from exc


def _store_exists(object_store: ObjectStore | S3ObjectStore, key: str) -> bool:
    try:
        return bool(object_store.exists(key))
    except Exception as exc:
        raise MediaBackupError(f"Object store exists() check failed for {key!r}") from exc


def _store_put_and_verify(
    object_store: ObjectStore | S3ObjectStore,
    key: str,
    local_path: Path,
    content_type: str,
) -> None:
    try:
        object_store.put_file(key, local_path, content_type)
    except Exception as exc:
        raise MediaBackupError(f"Object store put_file() failed for {key!r}") from exc
    if not _store_exists(object_store, key):
        raise MediaBackupError(
            f"Post-upload verification failed: object {key!r} missing after put_file()",
            code="upload_verification_failed",
        )


def _store_get(object_store: ObjectStore | S3ObjectStore, key: str, dest: Path) -> None:
    try:
        object_store.get_file(key, dest)
    except Exception as exc:
        raise MediaBackupError(f"Object store get_file() failed for {key!r}") from exc


# ---------------------------------------------------------------------------
# Backup & Restore Entrypoints
# ---------------------------------------------------------------------------


def backup_tenant_media(
    data_dir: Path | str,
    tenant_id: uuid.UUID | str,
    *,
    object_store: ObjectStore | S3ObjectStore,
    signing_secret: str,
    encryption_key: bytes | None = None,
    snapshot_id: str | None = None,
    scope_id: str = "default",
) -> MediaBackupManifest:
    """Incrementally back up one tenant's local media directory to content-addressed object storage."""
    validated_scope = _validate_scope_id(scope_id)
    tenant_uuid = _parse_tenant_uuid(tenant_id)
    _validate_signing_secret(signing_secret)
    enc_key = _validate_encryption_key(encryption_key)
    snap_id = _validate_snapshot_id(snapshot_id) if snapshot_id is not None else _default_snapshot_id()

    raw_data_dir = Path(data_dir)
    resolved_data_dir = _ensure_no_symlink_data_root(raw_data_dir, must_exist=True)

    tenants_root = raw_data_dir / "tenants"
    if tenants_root.is_symlink():
        raise MediaBackupError("tenants directory must not be a symbolic link", code="symlink_rejected")
    tenant_dir = tenants_root / str(tenant_uuid)
    if tenant_dir.is_symlink():
        raise MediaBackupError(f"Tenant directory must not be a symbolic link: {tenant_dir}", code="symlink_rejected")
    if not tenant_dir.exists():
        raise MediaBackupError(f"Tenant media directory does not exist: {tenant_dir}")
    resolved_tenant_dir = tenant_dir.resolve(strict=True)
    if not resolved_tenant_dir.is_relative_to(resolved_data_dir):
        raise MediaBackupError("Tenant directory escaped data_dir containment", code="path_traversal_rejected")

    files_to_backup = _collect_tenant_files(tenant_dir, resolved_tenant_dir)
    encrypted = enc_key is not None

    entries: list[MediaBackupEntry] = []
    total_bytes = 0
    uploaded_files = 0
    uploaded_bytes = 0
    deduplicated_files = 0
    deduplicated_bytes = 0
    uploaded_keys_in_run: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="ff_media_bkp_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        os.chmod(tmp_dir, 0o700)

        for idx, (rel_path, src_file) in enumerate(files_to_backup):
            staged_plain = tmp_dir / f"plain_{idx}.bin"
            sha256_hex, size_bytes = _stage_and_hash_file(src_file, staged_plain)
            content_type = _infer_content_type(src_file.name)
            blob_key = _blob_object_key(tenant_uuid, sha256_hex, encrypted=encrypted)
            total_bytes += size_bytes

            if blob_key in uploaded_keys_in_run or _store_exists(object_store, blob_key):
                deduplicated_files += 1
                deduplicated_bytes += size_bytes
            else:
                if enc_key is not None:
                    staged_enc = tmp_dir / f"enc_{idx}.bin"
                    _encrypt_file_aes256_gcm(
                        staged_plain,
                        staged_enc,
                        encryption_key=enc_key,
                        tenant_uuid=tenant_uuid,
                        plaintext_sha256=sha256_hex,
                    )
                    _store_put_and_verify(object_store, blob_key, staged_enc, "application/octet-stream")
                    staged_enc.unlink(missing_ok=True)
                else:
                    _store_put_and_verify(object_store, blob_key, staged_plain, content_type)
                uploaded_keys_in_run.add(blob_key)
                uploaded_files += 1
                uploaded_bytes += size_bytes

            staged_plain.unlink(missing_ok=True)
            entries.append(
                MediaBackupEntry(
                    rel_path=rel_path,
                    plaintext_sha256=sha256_hex,
                    size_bytes=size_bytes,
                    blob_key=blob_key,
                    content_type=content_type,
                )
            )

        created_at = _utc_now_iso()
        manifest_key = _manifest_object_key(tenant_uuid, snap_id)
        manifest_hmac = compute_manifest_hmac(
            snapshot_id=snap_id,
            tenant_id=str(tenant_uuid),
            created_at=created_at,
            encrypted=encrypted,
            entries=entries,
            signing_secret=signing_secret,
        )
        manifest = MediaBackupManifest(
            snapshot_id=snap_id,
            tenant_id=str(tenant_uuid),
            scope_id=validated_scope,
            created_at=created_at,
            encrypted=encrypted,
            manifest_key=manifest_key,
            total_files=len(entries),
            total_bytes=total_bytes,
            uploaded_files=uploaded_files,
            uploaded_bytes=uploaded_bytes,
            deduplicated_files=deduplicated_files,
            deduplicated_bytes=deduplicated_bytes,
            entries=entries,
            manifest_hmac=manifest_hmac,
        )

        manifest_file = tmp_dir / "manifest.json"
        manifest_file.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
        _store_put_and_verify(object_store, manifest_key, manifest_file, "application/json")

    return manifest


def backup_all_tenants_media(
    data_dir: Path | str,
    *,
    object_store: ObjectStore | S3ObjectStore,
    signing_secret: str,
    encryption_key: bytes | None = None,
    scope_id: str = "default",
) -> list[MediaBackupManifest]:
    """Back up every tenant media subtree under ``<data_dir>/tenants/`` in deterministic UUID order."""
    validated_scope = _validate_scope_id(scope_id)
    _validate_signing_secret(signing_secret)
    _validate_encryption_key(encryption_key)

    raw_data_dir = Path(data_dir)
    _ensure_no_symlink_data_root(raw_data_dir, must_exist=True)
    tenants_root = raw_data_dir / "tenants"
    if tenants_root.is_symlink():
        raise MediaBackupError("tenants directory must not be a symbolic link", code="symlink_rejected")
    if not tenants_root.exists():
        return []

    tenant_uuids: list[uuid.UUID] = []
    with os.scandir(tenants_root) as it:
        for entry in sorted(it, key=lambda e: e.name):
            if entry.is_symlink():
                raise MediaBackupError(
                    f"Symbolic link refused in tenants root: {entry.path}",
                    code="symlink_rejected",
                )
            if not entry.is_dir(follow_symlinks=False):
                continue
            tenant_uuids.append(_parse_tenant_uuid(entry.name))

    manifests: list[MediaBackupManifest] = []
    for t_uuid in tenant_uuids:
        manifests.append(
            backup_tenant_media(
                raw_data_dir,
                t_uuid,
                object_store=object_store,
                signing_secret=signing_secret,
                encryption_key=encryption_key,
                scope_id=validated_scope,
            )
        )
    return manifests


def _ensure_safe_restore_destination(
    target_data_dir: Path,
    resolved_data_dir: Path,
    tenant_uuid: uuid.UUID,
    rel_path: str,
) -> Path:
    clean_rel = _validate_rel_path(rel_path)
    tenants_dir = target_data_dir / "tenants"
    if tenants_dir.is_symlink():
        raise MediaBackupError("Restore tenants root must not be a symbolic link", code="symlink_rejected")
    tenant_root = tenants_dir / str(tenant_uuid)
    if tenant_root.is_symlink():
        raise MediaBackupError("Restore tenant directory must not be a symbolic link", code="symlink_rejected")

    cur = tenant_root
    parts = clean_rel.split("/")
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise MediaBackupError(
                f"Refusing to restore over symbolic link: {cur}",
                code="symlink_rejected",
            )

    resolved_parent_probe = tenant_root
    if tenant_root.exists():
        resolved_parent_probe = tenant_root.resolve(strict=True)
        if not resolved_parent_probe.is_relative_to(resolved_data_dir):
            raise MediaBackupError("Restore tenant root escaped target_data_dir", code="path_traversal_rejected")

    return cur


def restore_tenant_media(
    target_data_dir: Path | str,
    tenant_id: uuid.UUID | str,
    snapshot_id: str,
    *,
    object_store: ObjectStore | S3ObjectStore,
    signing_secret: str,
    encryption_key: bytes | None = None,
    scope_id: str = "default",
) -> MediaRestoreReceipt:
    """Verify manifest HMAC, decrypt/verify every blob in staging, and atomically restore tenant media."""
    validated_scope = _validate_scope_id(scope_id)
    tenant_uuid = _parse_tenant_uuid(tenant_id)
    snap_id = _validate_snapshot_id(snapshot_id)
    _validate_signing_secret(signing_secret)
    enc_key = _validate_encryption_key(encryption_key)

    raw_target = Path(target_data_dir)
    if raw_target.is_symlink() or raw_target.parent.is_symlink():
        raise MediaBackupError(
            f"Restore target_data_dir must not be a symbolic link: {raw_target}",
            code="symlink_rejected",
        )

    manifest_key = _manifest_object_key(tenant_uuid, snap_id)

    with tempfile.TemporaryDirectory(prefix="ff_media_rst_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        os.chmod(tmp_dir, 0o700)

        manifest_path = tmp_dir / "manifest.json"
        _store_get(object_store, manifest_key, manifest_path)

        try:
            raw_json = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MediaBackupError("Manifest payload is not valid JSON", code="manifest_invalid") from exc

        if not isinstance(raw_json, dict):
            raise MediaBackupError("Manifest payload must be a JSON object", code="manifest_invalid")

        claimed_hmac = raw_json.get("manifest_hmac")
        raw_entries = raw_json.get("entries")
        if not isinstance(claimed_hmac, str) or not isinstance(raw_entries, list):
            raise MediaBackupError("Manifest is missing manifest_hmac or entries list", code="manifest_invalid")

        try:
            expected_hmac = compute_manifest_hmac(
                snapshot_id=str(raw_json.get("snapshot_id", "")),
                tenant_id=str(raw_json.get("tenant_id", "")),
                created_at=str(raw_json.get("created_at", "")),
                encrypted=bool(raw_json.get("encrypted", False)),
                entries=raw_entries,
                signing_secret=signing_secret,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise MediaBackupError("Malformed manifest entry fields", code="manifest_invalid") from exc

        if not hmac.compare_digest(claimed_hmac, expected_hmac):
            raise MediaBackupError(
                "Manifest HMAC-SHA256 signature verification failed",
                code="manifest_hmac_invalid",
            )

        try:
            manifest = MediaBackupManifest.model_validate(raw_json)
        except ValidationError as exc:
            raise MediaBackupError("Manifest schema validation failed", code="manifest_invalid") from exc

        if manifest.tenant_id != str(tenant_uuid) or manifest.snapshot_id != snap_id:
            raise MediaBackupError(
                "Manifest tenant_id or snapshot_id does not match requested restore target",
                code="manifest_mismatch",
            )
        if manifest.encrypted and enc_key is None:
            raise MediaBackupError("encryption_key is required to restore an encrypted snapshot")
        if not manifest.encrypted and enc_key is not None:
            raise MediaBackupError("encryption_key was supplied for an unencrypted snapshot")

        expected_blob_prefix = f"tenants/{tenant_uuid}/backups/blobs/"
        for entry in manifest.entries:
            _validate_rel_path(entry.rel_path)
            if not _SHA256_HEX_RE.fullmatch(entry.plaintext_sha256):
                raise MediaBackupError(f"Invalid plaintext_sha256 in manifest: {entry.plaintext_sha256!r}")
            if not entry.blob_key.startswith(expected_blob_prefix) or ".." in entry.blob_key:
                raise MediaBackupError(
                    f"Manifest blob_key escapes tenant backup prefix: {entry.blob_key!r}",
                    code="path_traversal_rejected",
                )

        # Validate pre-existing target paths BEFORE creating directories or writing files:
        if raw_target.exists():
            resolved_existing = _ensure_no_symlink_data_root(raw_target, must_exist=True)
            for entry in manifest.entries:
                _ensure_safe_restore_destination(raw_target, resolved_existing, tenant_uuid, entry.rel_path)

        # Phase 1: Download, decrypt, and verify size + SHA-256 of EVERY blob inside tmp_dir first!
        verified_staged: list[tuple[MediaBackupEntry, Path]] = []
        for idx, entry in enumerate(manifest.entries):
            dl_path = tmp_dir / f"dl_{idx}.bin"
            _store_get(object_store, entry.blob_key, dl_path)
            raw_bytes = dl_path.read_bytes()
            dl_path.unlink(missing_ok=True)

            if manifest.encrypted:
                if enc_key is None:
                    raise MediaBackupError("encryption_key is required to restore an encrypted snapshot")
                plaintext = _decrypt_bytes_aes256_gcm(
                    raw_bytes,
                    encryption_key=enc_key,
                    tenant_uuid=tenant_uuid,
                    plaintext_sha256=entry.plaintext_sha256,
                )
            else:
                plaintext = raw_bytes

            if len(plaintext) != entry.size_bytes:
                raise MediaBackupError(
                    f"Restored blob size mismatch for {entry.rel_path!r}: "
                    f"expected {entry.size_bytes}, got {len(plaintext)}",
                    code="integrity_mismatch",
                )
            actual_sha256 = hashlib.sha256(plaintext).hexdigest()
            if actual_sha256 != entry.plaintext_sha256:
                raise MediaBackupError(
                    f"Restored blob SHA-256 mismatch for {entry.rel_path!r}",
                    code="integrity_mismatch",
                )

            verified_path = tmp_dir / f"verified_{idx}.bin"
            verified_path.write_bytes(plaintext)
            verified_staged.append((entry, verified_path))

        # Phase 2: All blobs verified intact -> create target directories and atomically replace!
        resolved_target = _ensure_no_symlink_data_root(raw_target, must_exist=False)
        tenant_root = raw_target / "tenants" / str(tenant_uuid)
        restored_paths: list[str] = []
        restored_bytes = 0

        for entry, verified_path in verified_staged:
            dest_path = _ensure_safe_restore_destination(
                raw_target,
                resolved_target,
                tenant_uuid,
                entry.rel_path,
            )
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            if dest_path.parent.is_symlink() or dest_path.is_symlink():
                raise MediaBackupError(
                    f"Symbolic link detected during restore write: {dest_path}",
                    code="symlink_rejected",
                )
            resolved_parent = dest_path.parent.resolve(strict=True)
            if not resolved_parent.is_relative_to(resolved_target):
                raise MediaBackupError(
                    f"Restore destination escaped target_data_dir: {dest_path}",
                    code="path_traversal_rejected",
                )

            atomic_tmp = dest_path.parent / f".restore_{secrets.token_hex(8)}.tmp"
            try:
                atomic_tmp.write_bytes(verified_path.read_bytes())
                os.replace(atomic_tmp, dest_path)
            finally:
                atomic_tmp.unlink(missing_ok=True)

            restored_paths.append(entry.rel_path)
            restored_bytes += entry.size_bytes

    return MediaRestoreReceipt(
        scope_id=validated_scope,
        tenant_id=str(tenant_uuid),
        snapshot_id=snap_id,
        target_tenant_dir=str(tenant_root.resolve()),
        encrypted=manifest.encrypted,
        restored_files=len(restored_paths),
        restored_bytes=restored_bytes,
        restored_paths=restored_paths,
    )


# ---------------------------------------------------------------------------
# Reference-Safe Snapshot Retention Planner
# ---------------------------------------------------------------------------


def _parse_iso_utc(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError as exc:
        raise MediaBackupError(f"Invalid manifest created_at ISO timestamp: {ts!r}") from exc
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def plan_media_backup_retention(
    manifests: Sequence[MediaBackupManifest],
    *,
    keep_daily: int = 7,
    keep_weekly: int = 4,
) -> MediaRetentionPlan:
    """Select retained vs expired snapshots per tenant and compute unreferenced orphan blobs."""
    if keep_daily < 0 or keep_weekly < 0 or (keep_daily == 0 and keep_weekly == 0):
        raise MediaBackupError("keep_daily and keep_weekly must be non-negative with at least one > 0")

    by_tenant: dict[str, list[MediaBackupManifest]] = {}
    for manifest in manifests:
        by_tenant.setdefault(manifest.tenant_id, []).append(manifest)

    retained: list[MediaBackupManifest] = []
    expired: list[MediaBackupManifest] = []

    for tenant_id in sorted(by_tenant.keys()):
        ordered = sorted(
            by_tenant[tenant_id],
            key=lambda m: (_parse_iso_utc(m.created_at), m.snapshot_id),
            reverse=True,
        )
        seen_days: set[str] = set()
        seen_weeks: set[tuple[int, int]] = set()
        kept_ids: set[str] = set()

        for m in ordered:
            dt = _parse_iso_utc(m.created_at)
            day_key = dt.strftime("%Y-%m-%d")
            iso_cal = dt.isocalendar()
            week_key = (iso_cal.year, iso_cal.week)

            keep = False
            if len(seen_days) < keep_daily and day_key not in seen_days:
                seen_days.add(day_key)
                keep = True
            if len(seen_weeks) < keep_weekly and week_key not in seen_weeks:
                seen_weeks.add(week_key)
                keep = True

            if keep:
                kept_ids.add(m.snapshot_id)
                retained.append(m)
            else:
                expired.append(m)

    retained_blobs = {entry.blob_key for m in retained for entry in m.entries}
    expired_blobs = {entry.blob_key for m in expired for entry in m.entries}
    orphan_blobs = sorted(expired_blobs - retained_blobs)
    protected_shared = sorted(expired_blobs & retained_blobs)

    return MediaRetentionPlan(
        keep_daily=keep_daily,
        keep_weekly=keep_weekly,
        retained_snapshot_ids=[m.snapshot_id for m in retained],
        expired_snapshot_ids=[m.snapshot_id for m in expired],
        expired_manifest_keys=[m.manifest_key for m in expired],
        retained_blob_keys=sorted(retained_blobs),
        protected_shared_blob_keys=protected_shared,
        orphan_blob_keys=orphan_blobs,
    )


# ---------------------------------------------------------------------------
# SQLite WAL MediaBackupStore
# ---------------------------------------------------------------------------


class MediaBackupStore:
    """SQLite WAL metadata store for off-site media backup manifests and restore receipts."""

    def __init__(self, db_path: Path | str) -> None:
        raw = Path(db_path)
        if raw.is_symlink() or raw.parent.is_symlink():
            raise MediaBackupError(f"SQLite path must not be a symbolic link: {raw}", code="symlink_rejected")
        raw.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = raw
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink() or self._db_path.parent.is_symlink():
            raise MediaBackupError(
                f"SQLite path must not be a symbolic link: {self._db_path}",
                code="symlink_rejected",
            )
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_backup_manifests (
                    snapshot_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    encrypted INTEGER NOT NULL CHECK (encrypted IN (0, 1)),
                    total_files INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_backup_manifests_scope_tenant
                ON media_backup_manifests (scope_id, tenant_id, created_at DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_restore_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    snapshot_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    restored_at TEXT NOT NULL,
                    restored_files INTEGER NOT NULL,
                    restored_bytes INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_restore_receipts_scope_tenant
                ON media_restore_receipts (scope_id, tenant_id, restored_at DESC)
                """
            )

    def wal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def save_manifest(self, manifest: MediaBackupManifest) -> str:
        validated_scope = _validate_scope_id(manifest.scope_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_backup_manifests (
                    snapshot_id, tenant_id, scope_id, created_at, encrypted,
                    total_files, total_bytes, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_id) DO UPDATE SET
                    tenant_id = excluded.tenant_id,
                    created_at = excluded.created_at,
                    encrypted = excluded.encrypted,
                    total_files = excluded.total_files,
                    total_bytes = excluded.total_bytes,
                    payload_json = excluded.payload_json
                WHERE media_backup_manifests.scope_id = excluded.scope_id
                """,
                (
                    manifest.snapshot_id,
                    manifest.tenant_id,
                    validated_scope,
                    manifest.created_at,
                    int(manifest.encrypted),
                    manifest.total_files,
                    manifest.total_bytes,
                    manifest.model_dump_json(),
                ),
            )
        return manifest.snapshot_id

    def get_manifest(self, snapshot_id: str, *, scope_id: str = "default") -> MediaBackupManifest:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM media_backup_manifests
                WHERE snapshot_id = ? AND scope_id = ?
                """,
                (snapshot_id, validated_scope),
            ).fetchone()
        if row is None:
            raise MediaBackupNotFoundError(f"Backup manifest {snapshot_id!r} not found in scope {validated_scope!r}")
        return MediaBackupManifest.model_validate_json(str(row["payload_json"]))

    def list_manifests(
        self,
        *,
        tenant_id: uuid.UUID | str | None = None,
        scope_id: str = "default",
        limit: int = 100,
    ) -> list[MediaBackupManifest]:
        validated_scope = _validate_scope_id(scope_id)
        if limit < 1 or limit > 500:
            raise MediaBackupError("limit must be between 1 and 500")
        with self._connect() as conn:
            if tenant_id is not None:
                t_uuid = str(_parse_tenant_uuid(tenant_id))
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM media_backup_manifests
                    WHERE scope_id = ? AND tenant_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (validated_scope, t_uuid, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM media_backup_manifests
                    WHERE scope_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (validated_scope, limit),
                ).fetchall()
        return [MediaBackupManifest.model_validate_json(str(r["payload_json"])) for r in rows]

    def delete_manifest(self, snapshot_id: str, *, scope_id: str = "default") -> None:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM media_backup_manifests
                WHERE snapshot_id = ? AND scope_id = ?
                """,
                (snapshot_id, validated_scope),
            )
        if cur.rowcount == 0:
            raise MediaBackupNotFoundError(f"Backup manifest {snapshot_id!r} not found in scope {validated_scope!r}")

    def save_restore_receipt(self, receipt: MediaRestoreReceipt) -> str:
        validated_scope = _validate_scope_id(receipt.scope_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO media_restore_receipts (
                    receipt_id, snapshot_id, tenant_id, scope_id, restored_at,
                    restored_files, restored_bytes, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(receipt_id) DO UPDATE SET
                    snapshot_id = excluded.snapshot_id,
                    tenant_id = excluded.tenant_id,
                    restored_at = excluded.restored_at,
                    restored_files = excluded.restored_files,
                    restored_bytes = excluded.restored_bytes,
                    payload_json = excluded.payload_json
                WHERE media_restore_receipts.scope_id = excluded.scope_id
                """,
                (
                    receipt.receipt_id,
                    receipt.snapshot_id,
                    receipt.tenant_id,
                    validated_scope,
                    receipt.restored_at,
                    receipt.restored_files,
                    receipt.restored_bytes,
                    receipt.model_dump_json(),
                ),
            )
        return receipt.receipt_id

    def get_restore_receipt(self, receipt_id: str, *, scope_id: str = "default") -> MediaRestoreReceipt:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM media_restore_receipts
                WHERE receipt_id = ? AND scope_id = ?
                """,
                (receipt_id, validated_scope),
            ).fetchone()
        if row is None:
            raise MediaBackupNotFoundError(f"Restore receipt {receipt_id!r} not found in scope {validated_scope!r}")
        return MediaRestoreReceipt.model_validate_json(str(row["payload_json"]))

    def list_restore_receipts(
        self,
        *,
        tenant_id: uuid.UUID | str | None = None,
        scope_id: str = "default",
        limit: int = 100,
    ) -> list[MediaRestoreReceipt]:
        validated_scope = _validate_scope_id(scope_id)
        if limit < 1 or limit > 500:
            raise MediaBackupError("limit must be between 1 and 500")
        with self._connect() as conn:
            if tenant_id is not None:
                t_uuid = str(_parse_tenant_uuid(tenant_id))
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM media_restore_receipts
                    WHERE scope_id = ? AND tenant_id = ?
                    ORDER BY restored_at DESC
                    LIMIT ?
                    """,
                    (validated_scope, t_uuid, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT payload_json
                    FROM media_restore_receipts
                    WHERE scope_id = ?
                    ORDER BY restored_at DESC
                    LIMIT ?
                    """,
                    (validated_scope, limit),
                ).fetchall()
        return [MediaRestoreReceipt.model_validate_json(str(r["payload_json"])) for r in rows]

    def delete_restore_receipt(self, receipt_id: str, *, scope_id: str = "default") -> None:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM media_restore_receipts
                WHERE receipt_id = ? AND scope_id = ?
                """,
                (receipt_id, validated_scope),
            )
        if cur.rowcount == 0:
            raise MediaBackupNotFoundError(f"Restore receipt {receipt_id!r} not found in scope {validated_scope!r}")


__all__ = [
    "MediaBackupEntry",
    "MediaBackupError",
    "MediaBackupManifest",
    "MediaBackupNotFoundError",
    "MediaBackupStore",
    "MediaRestoreReceipt",
    "MediaRetentionPlan",
    "backup_all_tenants_media",
    "backup_tenant_media",
    "compute_manifest_hmac",
    "plan_media_backup_retention",
    "restore_tenant_media",
]
