"""Tenant-scoped S3/R2 SigV4 presigned multipart upload security gate and orphan reaper.

Implements Lane A97 deliverables using Python 3.13 stdlib and Pydantic only:
1. ``issue_presigned_multipart_plan``: Canonical path-traversal-proof object keys isolated under
   ``tenants/<tenant_id>/uploads/<upload_id>/<sanitized_slug>.<ext>``, strict part-size/count/TTL
   bounds, and AWS SigV4 ``HMAC-SHA256`` presigned ``PUT`` URLs bound to ``Content-Length`` and
   ``x-amz-checksum-sha256``.
2. ``inspect_upload_header_bytes``: First-4096-byte container magic-signature sniffer across
   ``video/mp4``, ``video/quicktime``, ``video/webm``, ``audio/wav``, ``audio/mpeg``,
   ``image/png``, ``image/jpeg``, and ``image/webp`` plus polyglot XSS/PE/ELF/shebang/ZIP blocker.
3. ``verify_complete_multipart_manifest`` & ``reap_abandoned_multipart_uploads``: Contiguous
   ``1..N`` part verification, ``>= 5 MiB`` non-final part floor, exact byte-sum check, composite
   ETag + SHA-256 tree verification, and abandoned ``IN_PROGRESS`` session reaping.
4. ``PresignedUploadStore`` & ``UploadClearanceReceipt``: SQLite WAL persistence with
   per-tenant concurrent active upload byte quotas (``429``), idempotent replay + ``409`` conflict,
   cross-tenant ``404`` isolation, ``O_NOFOLLOW``/symlink ``422`` guards, and HMAC-SHA256 receipts.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, quote, urlencode, urlparse

from pydantic import BaseModel, ConfigDict, model_validator

MIB: int = 1024 * 1024
MIN_MULTIPART_PART_BYTES: int = 5 * MIB
MAX_MULTIPART_PART_BYTES: int = 100 * MIB
MAX_MULTIPART_PART_COUNT: int = 1000
MAX_PRESIGN_TTL_S: int = 900
HEADER_INSPECT_WINDOW_BYTES: int = 4096

_REDACTED_MARKER = "[REDACTED]"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
_SLUG_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

ALLOWED_MIME_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "video/mp4": ("mp4", "m4v"),
    "video/quicktime": ("mov",),
    "video/webm": ("webm",),
    "audio/wav": ("wav",),
    "audio/mpeg": ("mp3",),
    "image/png": ("png",),
    "image/jpeg": ("jpg", "jpeg"),
    "image/webp": ("webp",),
}

_MP4_BRANDS: frozenset[bytes] = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso4",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"avc1",
        b"M4V ",
        b"M4A ",
        b"dash",
        b"msdh",
        b"f4v ",
    }
)
_QUICKTIME_ATOMS: frozenset[bytes] = frozenset({b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})

_POLYGLOT_LOWER_MARKERS: tuple[bytes, ...] = (
    b"<svg",
    b"<script",
    b"<!doctype html",
    b"<html",
    b"<iframe",
    b"javascript:",
    b"onerror=",
    b"onload=",
)
_ZIP_SMUGGLE_MARKERS: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x01\x02",
    b"PK\x05\x06",
)

_SQL_CREATE_SESSIONS = """
CREATE TABLE IF NOT EXISTS upload_sessions (
    upload_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    bucket_name TEXT NOT NULL,
    object_key TEXT NOT NULL,
    declared_mime_type TEXT NOT NULL,
    detected_mime_type TEXT,
    total_size_bytes INTEGER NOT NULL,
    part_size_bytes INTEGER NOT NULL,
    part_count INTEGER NOT NULL,
    plan_json TEXT NOT NULL,
    header_verified INTEGER NOT NULL DEFAULT 0,
    composite_etag TEXT,
    merkle_root_sha256 TEXT,
    completed_at_utc TEXT,
    payload_sha256 TEXT,
    hmac_sha256 TEXT,
    initiated_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    UNIQUE(tenant_id, idempotency_key)
)
"""

_SQL_CREATE_SESSION_PARTS = """
CREATE TABLE IF NOT EXISTS upload_session_parts (
    upload_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    part_number INTEGER NOT NULL,
    content_length INTEGER NOT NULL,
    sha256_base64 TEXT NOT NULL,
    sha256_hex TEXT NOT NULL,
    PRIMARY KEY (upload_id, part_number),
    FOREIGN KEY (upload_id) REFERENCES upload_sessions(upload_id) ON DELETE CASCADE
)
"""

_SQL_CREATE_TENANT_STATUS_IDX = """
CREATE INDEX IF NOT EXISTS idx_upload_sessions_tenant_status
ON upload_sessions (tenant_id, status)
"""

_SQL_SELECT_BY_IDEM = """
SELECT upload_id, request_sha256
FROM upload_sessions
WHERE tenant_id = ? AND idempotency_key = ?
"""

_SQL_SELECT_EXISTING_ID = """
SELECT tenant_id, idempotency_key
FROM upload_sessions
WHERE upload_id = ?
"""

_SQL_SUM_ACTIVE_BYTES = """
SELECT COALESCE(SUM(total_size_bytes), 0) AS active_bytes
FROM upload_sessions
WHERE tenant_id = ? AND status = 'IN_PROGRESS'
"""

_SQL_INSERT_SESSION = """
INSERT INTO upload_sessions (
    upload_id,
    tenant_id,
    idempotency_key,
    request_sha256,
    status,
    bucket_name,
    object_key,
    declared_mime_type,
    detected_mime_type,
    total_size_bytes,
    part_size_bytes,
    part_count,
    plan_json,
    header_verified,
    composite_etag,
    merkle_root_sha256,
    completed_at_utc,
    payload_sha256,
    hmac_sha256,
    initiated_at_utc,
    expires_at_utc,
    updated_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_INSERT_PART = """
INSERT INTO upload_session_parts (
    upload_id,
    tenant_id,
    part_number,
    content_length,
    sha256_base64,
    sha256_hex
) VALUES (?, ?, ?, ?, ?, ?)
"""

_SQL_SELECT_SESSION = """
SELECT
    upload_id,
    tenant_id,
    idempotency_key,
    status,
    bucket_name,
    object_key,
    declared_mime_type,
    detected_mime_type,
    total_size_bytes,
    part_size_bytes,
    part_count,
    plan_json,
    header_verified,
    composite_etag,
    merkle_root_sha256,
    completed_at_utc,
    payload_sha256,
    hmac_sha256,
    initiated_at_utc,
    expires_at_utc,
    updated_at_utc
FROM upload_sessions
WHERE tenant_id = ? AND upload_id = ?
"""

_SQL_SELECT_PARTS = """
SELECT part_number, content_length, sha256_base64, sha256_hex
FROM upload_session_parts
WHERE tenant_id = ? AND upload_id = ?
ORDER BY part_number ASC
"""

_SQL_MARK_COMPLETED = """
UPDATE upload_sessions
SET
    status = 'COMPLETED',
    detected_mime_type = ?,
    header_verified = 1,
    composite_etag = ?,
    merkle_root_sha256 = ?,
    completed_at_utc = ?,
    payload_sha256 = ?,
    hmac_sha256 = ?,
    updated_at_utc = ?
WHERE tenant_id = ? AND upload_id = ?
"""

_SQL_SELECT_IN_PROGRESS = """
SELECT upload_id, tenant_id, total_size_bytes, initiated_at_utc
FROM upload_sessions
WHERE status = 'IN_PROGRESS'
ORDER BY initiated_at_utc ASC, upload_id ASC
"""

_SQL_MARK_REAPED = """
UPDATE upload_sessions
SET status = 'ABANDONED_REAPED', updated_at_utc = ?
WHERE upload_id = ? AND status = 'IN_PROGRESS'
"""


class PresignedUploadError(Exception):
    """Base error for presigned multipart upload security enforcement."""

    status_code: int = 400
    code: str = "presigned_upload_error"

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class UploadSecurityValidationError(PresignedUploadError):
    """Raised on path traversal, sizing, SigV4, checksum, or tamper violations (422)."""

    status_code: int = 422
    code: str = "upload_security_validation_error"


class UploadMimeSpoofError(UploadSecurityValidationError):
    """Raised when header bytes spoof declared media MIME type or smuggle polyglot payloads (415)."""

    status_code: int = 415
    code: str = "upload_mime_spoof_detected"

    def __init__(self, message: str, *, status_code: int = 415) -> None:
        super().__init__(message, status_code=status_code, code="upload_mime_spoof_detected")


class UploadQuotaExceededError(PresignedUploadError):
    """Raised when a tenant's concurrent active IN_PROGRESS bytes exceed budget (429)."""

    status_code: int = 429
    code: str = "upload_quota_exceeded"


class UploadSessionConflictError(PresignedUploadError):
    """Raised on non-matching idempotency replay or invalid upload state transition (409)."""

    status_code: int = 409
    code: str = "upload_session_conflict"


class UploadSessionNotFoundError(PresignedUploadError):
    """Raised when an upload session does not exist for the requesting tenant (404)."""

    status_code: int = 404
    code: str = "upload_session_not_found"


class StorageSignerConfig(BaseModel):
    """S3/R2 SigV4 endpoint and credential configuration with redacted representation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    endpoint_url: str
    bucket_name: str
    region: str = "auto"
    access_key_id: str
    signing_key_material: str
    service: str = "s3"

    @model_validator(mode="after")
    def _validate_signer(self) -> StorageSignerConfig:
        parsed = urlparse(self.endpoint_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise UploadSecurityValidationError("StorageSignerConfig endpoint_url must be a valid https:// URL.")
        if not _SAFE_ID_RE.match(self.bucket_name):
            raise UploadSecurityValidationError("Invalid bucket_name format.")
        if not self.region.strip() or not self.service.strip():
            raise UploadSecurityValidationError("region and service must be non-empty.")
        if len(self.access_key_id.strip()) < 8 or len(self.signing_key_material) < 16:
            raise UploadSecurityValidationError(
                "access_key_id (>=8 chars) and signing_key_material (>=16 chars) required."
            )
        return self

    def __repr__(self) -> str:
        return (
            f"StorageSignerConfig(endpoint_url={self.endpoint_url!r}, "
            f"bucket_name={self.bucket_name!r}, region={self.region!r}, "
            f"access_key_id={self.access_key_id!r}, signing_key_material={_REDACTED_MARKER!r}, "
            f"service={self.service!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class PartChecksumSpec(BaseModel):
    """Declared size and SHA-256 digest of a single multipart upload part."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part_number: int
    content_length: int
    sha256_base64: str

    @model_validator(mode="after")
    def _validate_part_spec(self) -> PartChecksumSpec:
        if self.part_number < 1 or self.part_number > MAX_MULTIPART_PART_COUNT:
            raise UploadSecurityValidationError("part_number must be between 1 and 1000.")
        if self.content_length <= 0 or self.content_length > MAX_MULTIPART_PART_BYTES:
            raise UploadSecurityValidationError("Part content_length must be in (0, 100 MiB].")
        try:
            decoded = base64.b64decode(self.sha256_base64, validate=True)
        except binascii.Error as exc:
            raise UploadSecurityValidationError("sha256_base64 must be valid standard Base64.") from exc
        if len(decoded) != 32:
            raise UploadSecurityValidationError("sha256_base64 must decode to an exact 32-byte SHA-256 digest.")
        return self

    @property
    def sha256_hex(self) -> str:
        return base64.b64decode(self.sha256_base64).hex()


class PresignedPartUploadUrl(BaseModel):
    """Single AWS SigV4 presigned PUT URL bound to exact Content-Length and SHA-256 headers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part_number: int
    url: str
    method: Literal["PUT"] = "PUT"
    required_headers: dict[str, str]
    content_length: int
    checksum_sha256_b64: str
    signature_hex: str
    expires_at_utc: str


class PresignedMultipartPlan(BaseModel):
    """Complete tenant-scoped multipart upload plan with signed part URLs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    upload_id: str
    s3_upload_token: str
    bucket_name: str
    object_key: str
    declared_mime_type: str
    total_size_bytes: int
    part_size_bytes: int
    part_count: int
    ttl_seconds: int
    issued_at_utc: str
    expires_at_utc: str
    credential_scope: str
    parts: tuple[PresignedPartUploadUrl, ...]


class HeaderInspectionResult(BaseModel):
    """Verified media container magic-byte inspection result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    declared_mime_type: str
    detected_mime_type: str
    container_brand: str
    inspected_byte_len: int
    safe: Literal[True] = True


class CompletedPartRecord(BaseModel):
    """Client/storage reported part entry for CompleteMultipartUpload verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part_number: int
    size_bytes: int
    etag: str
    sha256_hex: str

    @model_validator(mode="after")
    def _validate_completed_part(self) -> CompletedPartRecord:
        if self.part_number < 1 or self.part_number > MAX_MULTIPART_PART_COUNT:
            raise UploadSecurityValidationError("CompletedPartRecord part_number out of range.")
        if self.size_bytes <= 0:
            raise UploadSecurityValidationError("CompletedPartRecord size_bytes must be > 0.")
        clean_etag = self.etag.strip().strip('"').lower()
        if not _HEX32_RE.match(clean_etag):
            raise UploadSecurityValidationError("CompletedPartRecord etag must be a 32-char hex MD5 digest.")
        if not _HEX64_RE.match(self.sha256_hex.strip().lower()):
            raise UploadSecurityValidationError("CompletedPartRecord sha256_hex must be a 64-char hex SHA-256 digest.")
        return self


class VerifiedMultipartManifest(BaseModel):
    """Verified contiguous CompleteMultipartUpload manifest with composite ETag and SHA-256 root."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    upload_id: str
    part_count: int
    total_size_bytes: int
    composite_etag: str
    merkle_root_sha256: str


class OrphanReapReport(BaseModel):
    """Summary of abandoned IN_PROGRESS multipart uploads reaped past timeout."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reaped_upload_ids: tuple[str, ...]
    freed_bytes_by_tenant: dict[str, int]
    total_freed_bytes: int
    evaluated_at_utc: str


class UploadClearanceReceipt(BaseModel):
    """HMAC-SHA256 clearance receipt proving upload header, part manifest, and tenant isolation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    upload_id: str
    tenant_id: str
    bucket_name: str
    object_key: str
    declared_mime_type: str
    detected_mime_type: str
    total_size_bytes: int
    part_count: int
    composite_etag: str
    merkle_root_sha256: str
    status: Literal["COMPLETED"] = "COMPLETED"
    completed_at_utc: str
    payload_sha256: str
    hmac_sha256: str


class UploadSessionState(BaseModel):
    """Persisted upload session state hydrated from SQLite WAL storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    upload_id: str
    tenant_id: str
    idempotency_key: str
    status: Literal["IN_PROGRESS", "COMPLETED", "ABANDONED_REAPED", "ABORTED"]
    object_key: str
    declared_mime_type: str
    total_size_bytes: int
    part_count: int
    plan: PresignedMultipartPlan
    header_verified: bool
    receipt: UploadClearanceReceipt | None = None
    initiated_at_utc: str
    updated_at_utc: str


def _validate_safe_identifier(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _SAFE_ID_RE.match(cleaned):
        raise UploadSecurityValidationError(f"Invalid {field_name}: must match ^[A-Za-z0-9][A-Za-z0-9_-]{{1,63}}$.")
    return cleaned


def _build_canonical_object_key(
    *,
    tenant_id: str,
    upload_id: str,
    filename: str,
    declared_mime_type: str,
) -> str:
    safe_tenant = _validate_safe_identifier(tenant_id, "tenant_id")
    safe_upload = _validate_safe_identifier(upload_id, "upload_id")

    mime_norm = declared_mime_type.strip().lower()
    allowed_exts = ALLOWED_MIME_EXTENSIONS.get(mime_norm)
    if allowed_exts is None:
        raise UploadSecurityValidationError(f"Unsupported declared_mime_type: {declared_mime_type!r}.")

    if "\x00" in filename or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise UploadSecurityValidationError("Filename contains forbidden null or control characters.")

    if "/" in filename or "\\" in filename or ".." in filename:
        raise UploadSecurityValidationError("Filename must not contain path separators or traversal sequences.")

    stripped = filename.strip()
    if not stripped or stripped.startswith("."):
        raise UploadSecurityValidationError("Filename must be a non-hidden base filename with extension.")

    dot_parts = stripped.split(".")
    if len(dot_parts) != 2:
        raise UploadSecurityValidationError(
            "Filename must have exactly one extension (double-extension tricks are forbidden)."
        )

    raw_stem, raw_ext = dot_parts
    ext_lower = raw_ext.strip().lower()
    if ext_lower not in allowed_exts:
        raise UploadSecurityValidationError(
            f"Extension '.{ext_lower}' is not permitted for MIME type '{mime_norm}' (expected {allowed_exts})."
        )

    slug_tokens = _SLUG_TOKEN_RE.findall(raw_stem.lower())
    if not slug_tokens:
        raise UploadSecurityValidationError("Filename stem must contain at least one ASCII alphanumeric character.")
    sanitized_slug = "-".join(slug_tokens)[:80].strip("-")
    if not sanitized_slug:
        raise UploadSecurityValidationError("Sanitized filename slug is empty.")

    key = f"tenants/{safe_tenant}/uploads/{safe_upload}/{sanitized_slug}.{ext_lower}"
    expected_prefix = f"tenants/{safe_tenant}/uploads/{safe_upload}/"
    if not key.startswith(expected_prefix) or ".." in key:
        raise UploadSecurityValidationError("Canonical object key failed tenant prefix isolation check.")
    return key


def _hmac_sha256_bytes(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def derive_sigv4_signing_key(
    *,
    signing_key_material: str,
    datestamp_yyyymmdd: str,
    region: str,
    service: str = "s3",
) -> bytes:
    """Derive 32-byte AWS Signature Version 4 signing key via 4-step HMAC-SHA256 chain."""
    k_date = _hmac_sha256_bytes(("AWS4" + signing_key_material).encode("utf-8"), datestamp_yyyymmdd)
    k_region = _hmac_sha256_bytes(k_date, region)
    k_service = _hmac_sha256_bytes(k_region, service)
    return _hmac_sha256_bytes(k_service, "aws4_request")


def _compute_sigv4_part_signature(
    *,
    signer_config: StorageSignerConfig,
    canonical_uri: str,
    canonical_query_without_sig: str,
    host: str,
    content_length: int,
    checksum_sha256_b64: str,
    amz_date: str,
    datestamp_yyyymmdd: str,
) -> tuple[str, str]:
    signed_headers = "content-length;host;x-amz-checksum-sha256"
    canonical_headers = f"content-length:{content_length}\nhost:{host}\nx-amz-checksum-sha256:{checksum_sha256_b64}\n"
    canonical_request = "\n".join(
        [
            "PUT",
            canonical_uri,
            canonical_query_without_sig,
            canonical_headers,
            signed_headers,
            "UNSIGNED-PAYLOAD",
        ]
    )
    credential_scope = f"{datestamp_yyyymmdd}/{signer_config.region}/{signer_config.service}/aws4_request"
    canonical_req_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            canonical_req_hash,
        ]
    )
    signing_key = derive_sigv4_signing_key(
        signing_key_material=signer_config.signing_key_material,
        datestamp_yyyymmdd=datestamp_yyyymmdd,
        region=signer_config.region,
        service=signer_config.service,
    )
    sig_hex = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return credential_scope, sig_hex


def issue_presigned_multipart_plan(
    *,
    tenant_id: str,
    upload_id: str,
    s3_upload_token: str,
    filename: str,
    declared_mime_type: str,
    total_size_bytes: int,
    part_size_bytes: int,
    part_checksums: Sequence[PartChecksumSpec],
    tenant_max_upload_bytes: int,
    ttl_seconds: int = 900,
    signer_config: StorageSignerConfig,
    now_utc: datetime | None = None,
) -> PresignedMultipartPlan:
    """Issue a tenant-locked AWS SigV4 presigned multipart upload plan bound to part lengths and SHA-256 digests."""
    object_key = _build_canonical_object_key(
        tenant_id=tenant_id,
        upload_id=upload_id,
        filename=filename,
        declared_mime_type=declared_mime_type,
    )
    safe_s3_id = _validate_safe_identifier(s3_upload_token, "s3_upload_token")

    if ttl_seconds < 1 or ttl_seconds > MAX_PRESIGN_TTL_S:
        raise UploadSecurityValidationError(f"Presigned URL ttl_seconds must be in [1, {MAX_PRESIGN_TTL_S}].")
    if tenant_max_upload_bytes < 1:
        raise UploadSecurityValidationError("tenant_max_upload_bytes must be >= 1.")
    if total_size_bytes < 1 or total_size_bytes > tenant_max_upload_bytes:
        raise UploadSecurityValidationError(
            f"total_size_bytes ({total_size_bytes}) exceeds tenant_max_upload_bytes ({tenant_max_upload_bytes}) "
            "or is non-positive."
        )
    if part_size_bytes < MIN_MULTIPART_PART_BYTES or part_size_bytes > MAX_MULTIPART_PART_BYTES:
        raise UploadSecurityValidationError(
            f"part_size_bytes must be between 5 MiB ({MIN_MULTIPART_PART_BYTES}) "
            f"and 100 MiB ({MAX_MULTIPART_PART_BYTES})."
        )

    expected_part_count = math.ceil(total_size_bytes / part_size_bytes)
    if expected_part_count < 1 or expected_part_count > MAX_MULTIPART_PART_COUNT:
        raise UploadSecurityValidationError(
            f"Computed part_count ({expected_part_count}) exceeds maximum {MAX_MULTIPART_PART_COUNT} parts."
        )

    if len(part_checksums) != expected_part_count:
        raise UploadSecurityValidationError(
            f"part_checksums count ({len(part_checksums)}) must equal expected part_count ({expected_part_count})."
        )

    for idx, spec in enumerate(part_checksums, start=1):
        if spec.part_number != idx:
            raise UploadSecurityValidationError("part_checksums must be ordered contiguously 1..N.")
        if idx < expected_part_count and spec.content_length != part_size_bytes:
            raise UploadSecurityValidationError(
                f"Non-final part {idx} content_length ({spec.content_length}) "
                f"must equal part_size_bytes ({part_size_bytes})."
            )
        if idx == expected_part_count:
            expected_last = total_size_bytes - part_size_bytes * (expected_part_count - 1)
            if spec.content_length != expected_last:
                raise UploadSecurityValidationError(
                    f"Final part {idx} content_length ({spec.content_length}) "
                    f"must equal remaining bytes ({expected_last})."
                )

    if sum(spec.content_length for spec in part_checksums) != total_size_bytes:
        raise UploadSecurityValidationError("Sum of part content_length values must equal total_size_bytes.")

    issued_dt = (now_utc or datetime.now(UTC)).astimezone(UTC)
    expires_dt = issued_dt + timedelta(seconds=ttl_seconds)
    amz_date = issued_dt.strftime("%Y%m%dT%H%M%SZ")
    datestamp = issued_dt.strftime("%Y%m%d")

    parsed_ep = urlparse(signer_config.endpoint_url)
    host = parsed_ep.netloc.lower()
    base_path = parsed_ep.path.rstrip("/")
    encoded_key = "/".join(quote(seg, safe="") for seg in object_key.split("/"))
    canonical_uri = f"{base_path}/{quote(signer_config.bucket_name, safe='')}/{encoded_key}"
    credential_Scope = f"{datestamp}/{signer_config.region}/{signer_config.service}/aws4_request"
    credential_value = f"{signer_config.access_key_id}/{credential_Scope}"
    expires_iso = expires_dt.isoformat().replace("+00:00", "Z")

    signed_parts: list[PresignedPartUploadUrl] = []
    for spec in part_checksums:
        query_pairs = [
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"),
            ("X-Amz-Credential", credential_value),
            ("X-Amz-Date", amz_date),
            ("X-Amz-Expires", str(ttl_seconds)),
            ("X-Amz-SignedHeaders", "content-length;host;x-amz-checksum-sha256"),
            ("partNumber", str(spec.part_number)),
            ("uploadId", safe_s3_id),
        ]
        query_pairs.sort(key=lambda item: item[0])
        canonical_query = urlencode(query_pairs, quote_via=quote, safe="")

        _, sig_hex = _compute_sigv4_part_signature(
            signer_config=signer_config,
            canonical_uri=canonical_uri,
            canonical_query_without_sig=canonical_query,
            host=host,
            content_length=spec.content_length,
            checksum_sha256_b64=spec.sha256_base64,
            amz_date=amz_date,
            datestamp_yyyymmdd=datestamp,
        )
        full_url = f"https://{host}{canonical_uri}?{canonical_query}&X-Amz-Signature={sig_hex}"
        signed_parts.append(
            PresignedPartUploadUrl(
                part_number=spec.part_number,
                url=full_url,
                required_headers={
                    "Content-Length": str(spec.content_length),
                    "Host": host,
                    "x-amz-checksum-sha256": spec.sha256_base64,
                },
                content_length=spec.content_length,
                checksum_sha256_b64=spec.sha256_base64,
                signature_hex=sig_hex,
                expires_at_utc=expires_iso,
            )
        )

    return PresignedMultipartPlan(
        tenant_id=tenant_id.strip(),
        upload_id=upload_id.strip(),
        s3_upload_token=safe_s3_id,
        bucket_name=signer_config.bucket_name,
        object_key=object_key,
        declared_mime_type=declared_mime_type.strip().lower(),
        total_size_bytes=total_size_bytes,
        part_size_bytes=part_size_bytes,
        part_count=expected_part_count,
        ttl_seconds=ttl_seconds,
        issued_at_utc=issued_dt.isoformat().replace("+00:00", "Z"),
        expires_at_utc=expires_iso,
        credential_scope=credential_Scope,
        parts=tuple(signed_parts),
    )


def verify_presigned_part_url_signature(
    part_url: PresignedPartUploadUrl,
    *,
    signer_config: StorageSignerConfig,
    content_length: int,
    checksum_sha256_b64: str,
) -> bool:
    """Recompute SigV4 signature for a presigned part URL against actual request headers (422 on mismatch)."""
    parsed = urlparse(part_url.url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    provided_sigs = qs.get("X-Amz-Signature")
    amz_dates = qs.get("X-Amz-Date")
    if not provided_sigs or not amz_dates:
        raise UploadSecurityValidationError("Presigned URL missing X-Amz-Signature or X-Amz-Date.")

    amz_date = amz_dates[0]
    datestamp = amz_date[:8]
    unsigned_pairs: list[tuple[str, str]] = []
    for k, vals in qs.items():
        if k == "X-Amz-Signature":
            continue
        for v in vals:
            unsigned_pairs.append((k, v))
    unsigned_pairs.sort(key=lambda item: item[0])
    canonical_query = urlencode(unsigned_pairs, quote_via=quote, safe="")

    _, expected_sig = _compute_sigv4_part_signature(
        signer_config=signer_config,
        canonical_uri=parsed.path,
        canonical_query_without_sig=canonical_query,
        host=parsed.netloc.lower(),
        content_length=content_length,
        checksum_sha256_b64=checksum_sha256_b64,
        amz_date=amz_date,
        datestamp_yyyymmdd=datestamp,
    )
    if not hmac.compare_digest(provided_sigs[0], expected_sig):
        raise UploadSecurityValidationError("Presigned part URL SigV4 signature mismatch for supplied headers.")
    return True


def _sniff_authentic_container(window: bytes) -> tuple[str, str] | None:
    if len(window) >= 16 and window[:8] == b"\x89PNG\r\n\x1a\n" and window[12:16] == b"IHDR":
        return ("image/png", "PNG_IHDR")

    if len(window) >= 4 and window[:3] == b"\xff\xd8\xff":
        return ("image/jpeg", "JPEG_SOI")

    if len(window) >= 12 and window[:4] == b"RIFF":
        form_type = window[8:12]
        if form_type == b"WAVE":
            return ("audio/wav", "RIFF_WAVE")
        if form_type == b"WEBP":
            return ("image/webp", "RIFF_WEBP")

    if len(window) >= 12 and window[4:8] == b"ftyp":
        major_brand = window[8:12]
        if major_brand == b"qt  ":
            return ("video/quicktime", "ISO_BMFF_QT")
        if major_brand in _MP4_BRANDS:
            return ("video/mp4", f"ISO_BMFF_{major_brand.decode('latin-1').strip()}")

    if len(window) >= 8 and window[4:8] in _QUICKTIME_ATOMS:
        box_size = int.from_bytes(window[:4], "big")
        if box_size >= 8:
            return ("video/quicktime", f"QT_ATOM_{window[4:8].decode('latin-1')}")

    if len(window) >= 16 and window[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in window[:128].lower():
        return ("video/webm", "EBML_WEBM")

    if len(window) >= 10 and window[:3] == b"ID3":
        return ("audio/mpeg", "MP3_ID3V2")
    if (
        len(window) >= 4
        and window[0] == 0xFF
        and (window[1] & 0xE0) == 0xE0
        and ((window[1] >> 1) & 0x03) != 0
        and ((window[2] >> 4) & 0x0F) != 0x0F
    ):
        return ("audio/mpeg", "MP3_FRAME_SYNC")

    return None


def inspect_upload_header_bytes(
    header_bytes: bytes,
    *,
    declared_mime_type: str,
) -> HeaderInspectionResult:
    """Inspect first 4096 header bytes for authentic container magic and reject polyglot/spoof payloads."""
    mime_norm = declared_mime_type.strip().lower()
    if mime_norm not in ALLOWED_MIME_EXTENSIONS:
        raise UploadSecurityValidationError(f"Unsupported declared_mime_type: {declared_mime_type!r}.")

    window = bytes(header_bytes[:HEADER_INSPECT_WINDOW_BYTES])
    if len(window) < 12:
        raise UploadMimeSpoofError("Uploaded header is truncated (<12 bytes); cannot verify container signature.")

    if window.startswith(b"MZ"):
        raise UploadMimeSpoofError("Rejected Windows PE/DOS 'MZ' executable disguised as media.")
    if window.startswith(b"\x7fELF") or b"\x7fELF" in window:
        raise UploadMimeSpoofError("Rejected ELF binary signature disguised or smuggled inside media.")
    if window.startswith(b"#!"):
        raise UploadMimeSpoofError("Rejected script shebang '#!' disguised as media.")

    lower_window = window.lower()
    for marker in _POLYGLOT_LOWER_MARKERS:
        if marker in lower_window:
            raise UploadMimeSpoofError(
                f"Rejected polyglot HTML/SVG/script payload marker {marker.decode('ascii')} inside media header."
            )

    for zip_sig in _ZIP_SMUGGLE_MARKERS:
        if zip_sig in window:
            raise UploadMimeSpoofError("Rejected ZIP/JAR archive signature smuggled inside media header.")

    sniffed = _sniff_authentic_container(window)
    if sniffed is None:
        raise UploadMimeSpoofError(
            f"Uploaded bytes do not match any recognized media magic signature for '{mime_norm}'."
        )

    detected_mime, brand = sniffed
    if detected_mime != mime_norm:
        raise UploadMimeSpoofError(
            f"MIME spoof detected: declared '{mime_norm}' but magic bytes match '{detected_mime}' ({brand})."
        )

    return HeaderInspectionResult(
        declared_mime_type=mime_norm,
        detected_mime_type=detected_mime,
        container_brand=brand,
        inspected_byte_len=len(window),
    )


def verify_complete_multipart_manifest(
    *,
    upload_id: str,
    declared_total_bytes: int,
    completed_parts: Sequence[CompletedPartRecord],
    expected_composite_etag: str | None = None,
    expected_part_sha256_hex: Sequence[str] | None = None,
) -> VerifiedMultipartManifest:
    """Verify CompleteMultipartUpload contiguity, >=5 MiB non-final part sizes, byte sum, ETag, and SHA-256 tree."""
    safe_upload_id = _validate_safe_identifier(upload_id, "upload_id")
    if declared_total_bytes < 1:
        raise UploadSecurityValidationError("declared_total_bytes must be >= 1.")
    if not completed_parts or len(completed_parts) > MAX_MULTIPART_PART_COUNT:
        raise UploadSecurityValidationError("completed_parts must contain between 1 and 1000 parts.")

    part_count = len(completed_parts)
    md5_concat = bytearray()
    sha256_concat = bytearray()
    observed_total = 0

    for idx, part in enumerate(completed_parts, start=1):
        if part.part_number != idx:
            raise UploadSecurityValidationError(
                f"Non-contiguous or duplicate part_number at position {idx} (got {part.part_number})."
            )
        if idx < part_count and part.size_bytes < MIN_MULTIPART_PART_BYTES:
            raise UploadSecurityValidationError(
                f"Non-final part {idx} size_bytes ({part.size_bytes}) is below the 5 MiB minimum."
            )
        if part.size_bytes > MAX_MULTIPART_PART_BYTES:
            raise UploadSecurityValidationError(f"Part {idx} size_bytes ({part.size_bytes}) exceeds 100 MiB maximum.")

        observed_total += part.size_bytes
        clean_etag = part.etag.strip().strip('"').lower()
        clean_sha = part.sha256_hex.strip().lower()
        md5_concat.extend(bytes.fromhex(clean_etag))
        sha256_concat.extend(bytes.fromhex(clean_sha))

        if expected_part_sha256_hex is not None:
            if len(expected_part_sha256_hex) != part_count:
                raise UploadSecurityValidationError("expected_part_sha256_hex length mismatch.")
            if not hmac.compare_digest(clean_sha, expected_part_sha256_hex[idx - 1].strip().lower()):
                raise UploadSecurityValidationError(f"Part {idx} SHA-256 digest mismatch against signed plan.")

    if observed_total != declared_total_bytes:
        raise UploadSecurityValidationError(
            f"Multipart total size mismatch: parts sum to {observed_total} bytes, "
            f"declared {declared_total_bytes} bytes."
        )

    composite_md5_hex = hashlib.md5(bytes(md5_concat), usedforsecurity=False).hexdigest()
    composite_etag = f"{composite_md5_hex}-{part_count}"

    if expected_composite_etag is not None:
        clean_expected_etag = expected_composite_etag.strip().strip('"').lower()
        if not hmac.compare_digest(composite_etag, clean_expected_etag):
            raise UploadSecurityValidationError(
                f"Composite ETag mismatch: computed '{composite_etag}', expected '{clean_expected_etag}'."
            )

    merkle_root_sha256 = hashlib.sha256(bytes(sha256_concat)).hexdigest()

    return VerifiedMultipartManifest(
        upload_id=safe_upload_id,
        part_count=part_count,
        total_size_bytes=observed_total,
        composite_etag=composite_etag,
        merkle_root_sha256=merkle_root_sha256,
    )


def _normalize_signing_bytes(signing_key: bytes | str) -> bytes:
    raw = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(raw) < 16:
        raise UploadSecurityValidationError("Receipt HMAC signing_key must be at least 16 bytes.")
    return raw


def _canonical_clearance_payload(
    *,
    upload_id: str,
    tenant_id: str,
    bucket_name: str,
    object_key: str,
    declared_mime_type: str,
    detected_mime_type: str,
    total_size_bytes: int,
    part_count: int,
    composite_etag: str,
    merkle_root_sha256: str,
    status: str,
    completed_at_utc: str,
) -> bytes:
    body = {
        "upload_id": upload_id,
        "tenant_id": tenant_id,
        "bucket_name": bucket_name,
        "object_key": object_key,
        "declared_mime_type": declared_mime_type,
        "detected_mime_type": detected_mime_type,
        "total_size_bytes": int(total_size_bytes),
        "part_count": int(part_count),
        "composite_etag": composite_etag,
        "merkle_root_sha256": merkle_root_sha256,
        "status": status,
        "completed_at_utc": completed_at_utc,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_upload_clearance_receipt(
    receipt: UploadClearanceReceipt,
    *,
    signing_key: bytes | str,
) -> bool:
    """Verify canonical SHA-256 payload digest and HMAC-SHA256 signature on an UploadClearanceReceipt."""
    key_bytes = _normalize_signing_bytes(signing_key)
    canonical = _canonical_clearance_payload(
        upload_id=receipt.upload_id,
        tenant_id=receipt.tenant_id,
        bucket_name=receipt.bucket_name,
        object_key=receipt.object_key,
        declared_mime_type=receipt.declared_mime_type,
        detected_mime_type=receipt.detected_mime_type,
        total_size_bytes=receipt.total_size_bytes,
        part_count=receipt.part_count,
        composite_etag=receipt.composite_etag,
        merkle_root_sha256=receipt.merkle_root_sha256,
        status=receipt.status,
        completed_at_utc=receipt.completed_at_utc,
    )
    expected_sha = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(receipt.payload_sha256, expected_sha):
        raise UploadSecurityValidationError("UploadClearanceReceipt payload_sha256 mismatch (tampered payload).")

    expected_mac = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(receipt.hmac_sha256, expected_mac):
        raise UploadSecurityValidationError("UploadClearanceReceipt hmac_sha256 verification failed.")
    return True


def _assert_safe_sqlite_path(db_path: Path) -> None:
    raw_path = Path(db_path)
    if raw_path.is_symlink():
        raise UploadSecurityValidationError(f"Refusing symlinked SQLite database path: {raw_path}")

    for ancestor in (raw_path.parent, *raw_path.parent.parents):
        if ancestor.is_symlink():
            raise UploadSecurityValidationError(f"Refusing symlinked parent directory: {ancestor}")

    raw_path.parent.mkdir(parents=True, exist_ok=True)

    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{raw_path}{suffix}")
        if candidate.is_symlink():
            raise UploadSecurityValidationError(f"Refusing symlinked SQLite file/sidecar: {candidate}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(raw_path), flags, 0o600)
    except OSError as exc:
        raise UploadSecurityValidationError(f"Unsafe or inaccessible SQLite database path: {raw_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UploadSecurityValidationError(f"SQLite path must be a regular file: {raw_path}")
    finally:
        os.close(fd)


class PresignedUploadStore:
    """SQLite WAL store enforcing per-tenant active byte quotas, orphan reaping, and HMAC clearance receipts."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        receipt_signing_key: bytes | str,
        signer_config: StorageSignerConfig,
    ) -> None:
        self._db_path = Path(db_path)
        self._receipt_key_material = _normalize_signing_bytes(receipt_signing_key)
        self._signer_config = signer_config
        _assert_safe_sqlite_path(self._db_path)
        self._init_schema()

    def __repr__(self) -> str:
        return (
            f"PresignedUploadStore(db_path={str(self._db_path)!r}, "
            f"bucket_name={self._signer_config.bucket_name!r}, "
            f"receipt_signing_key={_REDACTED_MARKER!r}, "
            f"signer_key_material={_REDACTED_MARKER!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def inspect_connection_pragmas(self) -> dict[str, int | str]:
        """Return active SQLite WAL, busy_timeout, and foreign_keys pragmas on a store connection."""
        conn = self._connect()
        try:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {
                "journal_mode": journal_mode,
                "busy_timeout": busy_timeout,
                "foreign_keys": foreign_keys,
            }
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_SQL_CREATE_SESSIONS)
            conn.execute(_SQL_CREATE_SESSION_PARTS)
            conn.execute(_SQL_CREATE_TENANT_STATUS_IDX)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _compute_initiate_digest(
        *,
        upload_id: str,
        filename: str,
        declared_mime_type: str,
        total_size_bytes: int,
        part_size_bytes: int,
        part_checksums: Sequence[PartChecksumSpec],
        ttl_seconds: int,
    ) -> str:
        body = {
            "upload_id": upload_id,
            "filename": filename,
            "declared_mime_type": declared_mime_type.strip().lower(),
            "total_size_bytes": total_size_bytes,
            "part_size_bytes": part_size_bytes,
            "part_checksums": [p.model_dump(mode="json") for p in part_checksums],
            "ttl_seconds": ttl_seconds,
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def initiate_upload(
        self,
        *,
        tenant_id: str,
        upload_id: str,
        idempotency_key: str,
        filename: str,
        declared_mime_type: str,
        total_size_bytes: int,
        part_size_bytes: int,
        part_checksums: Sequence[PartChecksumSpec],
        tenant_max_upload_bytes: int,
        tenant_concurrent_quota_bytes: int,
        ttl_seconds: int = 900,
        now_utc: datetime | None = None,
    ) -> UploadSessionState:
        """Atomically enforce concurrent tenant byte quotas and persist an IN_PROGRESS multipart session."""
        safe_tenant = _validate_safe_identifier(tenant_id, "tenant_id")
        safe_upload = _validate_safe_identifier(upload_id, "upload_id")
        if not idempotency_key.strip():
            raise UploadSecurityValidationError("idempotency_key must not be empty.")
        if tenant_concurrent_quota_bytes < 1:
            raise UploadSecurityValidationError("tenant_concurrent_quota_bytes must be >= 1.")

        req_digest = self._compute_initiate_digest(
            upload_id=safe_upload,
            filename=filename,
            declared_mime_type=declared_mime_type,
            total_size_bytes=total_size_bytes,
            part_size_bytes=part_size_bytes,
            part_checksums=part_checksums,
            ttl_seconds=ttl_seconds,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            idem_row = conn.execute(_SQL_SELECT_BY_IDEM, (safe_tenant, idempotency_key)).fetchone()
            if idem_row is not None:
                if idem_row["request_sha256"] != req_digest or idem_row["upload_id"] != safe_upload:
                    conn.execute("ROLLBACK")
                    raise UploadSessionConflictError(
                        f"Idempotency key '{idempotency_key}' already bound to a different upload request."
                    )
                conn.execute("COMMIT")
                return self.get_upload_session(tenant_id=safe_tenant, upload_id=safe_upload)

            existing_row = conn.execute(_SQL_SELECT_EXISTING_ID, (safe_upload,)).fetchone()
            if existing_row is not None:
                conn.execute("ROLLBACK")
                raise UploadSessionConflictError(f"upload_id '{safe_upload}' already exists.")

            active_bytes = int(conn.execute(_SQL_SUM_ACTIVE_BYTES, (safe_tenant,)).fetchone()["active_bytes"])
            if active_bytes + total_size_bytes > tenant_concurrent_quota_bytes:
                conn.execute("ROLLBACK")
                raise UploadQuotaExceededError(
                    f"Tenant '{safe_tenant}' concurrent IN_PROGRESS bytes ({active_bytes} + {total_size_bytes}) "
                    f"exceed quota ({tenant_concurrent_quota_bytes})."
                )

            mpu_handle = f"mpu-{safe_upload}-{req_digest[:12]}"
            plan = issue_presigned_multipart_plan(
                tenant_id=safe_tenant,
                upload_id=safe_upload,
                s3_upload_token=mpu_handle,
                filename=filename,
                declared_mime_type=declared_mime_type,
                total_size_bytes=total_size_bytes,
                part_size_bytes=part_size_bytes,
                part_checksums=part_checksums,
                tenant_max_upload_bytes=tenant_max_upload_bytes,
                ttl_seconds=ttl_seconds,
                signer_config=self._signer_config,
                now_utc=now_utc,
            )

            conn.execute(
                _SQL_INSERT_SESSION,
                (
                    safe_upload,
                    safe_tenant,
                    idempotency_key,
                    req_digest,
                    "IN_PROGRESS",
                    plan.bucket_name,
                    plan.object_key,
                    plan.declared_mime_type,
                    None,
                    plan.total_size_bytes,
                    plan.part_size_bytes,
                    plan.part_count,
                    plan.model_dump_json(),
                    0,
                    None,
                    None,
                    None,
                    None,
                    None,
                    plan.issued_at_utc,
                    plan.expires_at_utc,
                    plan.issued_at_utc,
                ),
            )
            for spec in part_checksums:
                conn.execute(
                    _SQL_INSERT_PART,
                    (
                        safe_upload,
                        safe_tenant,
                        spec.part_number,
                        spec.content_length,
                        spec.sha256_base64,
                        spec.sha256_hex,
                    ),
                )
            conn.execute("COMMIT")

            return UploadSessionState(
                upload_id=safe_upload,
                tenant_id=safe_tenant,
                idempotency_key=idempotency_key,
                status="IN_PROGRESS",
                object_key=plan.object_key,
                declared_mime_type=plan.declared_mime_type,
                total_size_bytes=plan.total_size_bytes,
                part_count=plan.part_count,
                plan=plan,
                header_verified=False,
                receipt=None,
                initiated_at_utc=plan.issued_at_utc,
                updated_at_utc=plan.issued_at_utc,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def complete_upload(
        self,
        *,
        tenant_id: str,
        upload_id: str,
        header_bytes: bytes,
        completed_parts: Sequence[CompletedPartRecord],
        expected_composite_etag: str | None = None,
        now_utc: datetime | None = None,
    ) -> UploadSessionState:
        """Inspect magic header bytes, verify part manifest checksums, and issue an HMAC clearance receipt."""
        safe_tenant = _validate_safe_identifier(tenant_id, "tenant_id")
        safe_upload = _validate_safe_identifier(upload_id, "upload_id")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(_SQL_SELECT_SESSION, (safe_tenant, safe_upload)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise UploadSessionNotFoundError(
                    f"Upload session '{safe_upload}' not found for tenant '{safe_tenant}'."
                )

            cur_status = str(row["status"])
            if cur_status != "IN_PROGRESS":
                conn.execute("ROLLBACK")
                raise UploadSessionConflictError(
                    f"Cannot complete upload '{safe_upload}' in terminal status '{cur_status}'."
                )

            part_rows = conn.execute(_SQL_SELECT_PARTS, (safe_tenant, safe_upload)).fetchall()
            expected_shas = [str(r["sha256_hex"]) for r in part_rows]

            header_res = inspect_upload_header_bytes(
                header_bytes,
                declared_mime_type=str(row["declared_mime_type"]),
            )
            manifest = verify_complete_multipart_manifest(
                upload_id=safe_upload,
                declared_total_bytes=int(row["total_size_bytes"]),
                completed_parts=completed_parts,
                expected_composite_etag=expected_composite_etag,
                expected_part_sha256_hex=expected_shas,
            )

            completed_iso = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat().replace("+00:00", "Z")
            canonical = _canonical_clearance_payload(
                upload_id=safe_upload,
                tenant_id=safe_tenant,
                bucket_name=str(row["bucket_name"]),
                object_key=str(row["object_key"]),
                declared_mime_type=str(row["declared_mime_type"]),
                detected_mime_type=header_res.detected_mime_type,
                total_size_bytes=manifest.total_size_bytes,
                part_count=manifest.part_count,
                composite_etag=manifest.composite_etag,
                merkle_root_sha256=manifest.merkle_root_sha256,
                status="COMPLETED",
                completed_at_utc=completed_iso,
            )
            payload_sha256 = hashlib.sha256(canonical).hexdigest()
            mac_hex = hmac.new(self._receipt_key_material, canonical, hashlib.sha256).hexdigest()

            conn.execute(
                _SQL_MARK_COMPLETED,
                (
                    header_res.detected_mime_type,
                    manifest.composite_etag,
                    manifest.merkle_root_sha256,
                    completed_iso,
                    payload_sha256,
                    mac_hex,
                    completed_iso,
                    safe_tenant,
                    safe_upload,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return self.get_upload_session(tenant_id=safe_tenant, upload_id=safe_upload, verify_receipt=True)

    def get_upload_session(
        self,
        *,
        tenant_id: str,
        upload_id: str,
        verify_receipt: bool = True,
    ) -> UploadSessionState:
        """Load tenant-scoped UploadSessionState and verify its clearance receipt when completed."""
        safe_tenant = _validate_safe_identifier(tenant_id, "tenant_id")
        safe_upload = _validate_safe_identifier(upload_id, "upload_id")

        conn = self._connect()
        try:
            row = conn.execute(_SQL_SELECT_SESSION, (safe_tenant, safe_upload)).fetchone()
        finally:
            conn.close()

        if row is None:
            raise UploadSessionNotFoundError(f"Upload session '{safe_upload}' not found for tenant '{safe_tenant}'.")

        status_str = str(row["status"])
        if status_str not in ("IN_PROGRESS", "COMPLETED", "ABANDONED_REAPED", "ABORTED"):
            raise UploadSecurityValidationError(f"Corrupted upload status: {status_str!r}.")

        plan = PresignedMultipartPlan.model_validate_json(row["plan_json"])
        receipt: UploadClearanceReceipt | None = None
        if status_str == "COMPLETED":
            if (
                row["detected_mime_type"] is None
                or row["composite_etag"] is None
                or row["merkle_root_sha256"] is None
                or row["completed_at_utc"] is None
                or row["payload_sha256"] is None
                or row["hmac_sha256"] is None
            ):
                raise UploadSecurityValidationError("Corrupted COMPLETED upload session missing receipt columns.")

            receipt = UploadClearanceReceipt(
                upload_id=row["upload_id"],
                tenant_id=row["tenant_id"],
                bucket_name=row["bucket_name"],
                object_key=row["object_key"],
                declared_mime_type=row["declared_mime_type"],
                detected_mime_type=row["detected_mime_type"],
                total_size_bytes=int(row["total_size_bytes"]),
                part_count=int(row["part_count"]),
                composite_etag=row["composite_etag"],
                merkle_root_sha256=row["merkle_root_sha256"],
                status="COMPLETED",
                completed_at_utc=row["completed_at_utc"],
                payload_sha256=row["payload_sha256"],
                hmac_sha256=row["hmac_sha256"],
            )
            if verify_receipt:
                verify_upload_clearance_receipt(receipt, signing_key=self._receipt_key_material)

        return UploadSessionState(
            upload_id=row["upload_id"],
            tenant_id=row["tenant_id"],
            idempotency_key=row["idempotency_key"],
            status=status_str,
            object_key=row["object_key"],
            declared_mime_type=row["declared_mime_type"],
            total_size_bytes=int(row["total_size_bytes"]),
            part_count=int(row["part_count"]),
            plan=plan,
            header_verified=bool(row["header_verified"]),
            receipt=receipt,
            initiated_at_utc=row["initiated_at_utc"],
            updated_at_utc=row["updated_at_utc"],
        )

    def reap_abandoned(
        self,
        *,
        now_utc: datetime | None = None,
        abandon_timeout_s: int = 3600,
    ) -> OrphanReapReport:
        """Reap abandoned IN_PROGRESS sessions older than abandon_timeout_s and release reserved quota bytes."""
        if abandon_timeout_s < 1:
            raise UploadSecurityValidationError("abandon_timeout_s must be >= 1.")

        eval_dt = (now_utc or datetime.now(UTC)).astimezone(UTC)
        eval_iso = eval_dt.isoformat().replace("+00:00", "Z")

        reaped_ids: list[str] = []
        freed_by_tenant: dict[str, int] = {}
        total_freed = 0

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(_SQL_SELECT_IN_PROGRESS).fetchall()
            for row in rows:
                initiated_dt = datetime.fromisoformat(str(row["initiated_at_utc"]).replace("Z", "+00:00"))
                age_s = (eval_dt - initiated_dt).total_seconds()
                if age_s >= abandon_timeout_s:
                    uid = str(row["upload_id"])
                    tid = str(row["tenant_id"])
                    sz = int(row["total_size_bytes"])
                    cur = conn.execute(_SQL_MARK_REAPED, (eval_iso, uid))
                    if cur.rowcount == 1:
                        reaped_ids.append(uid)
                        freed_by_tenant[tid] = freed_by_tenant.get(tid, 0) + sz
                        total_freed += sz
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return OrphanReapReport(
            reaped_upload_ids=tuple(reaped_ids),
            freed_bytes_by_tenant=freed_by_tenant,
            total_freed_bytes=total_freed,
            evaluated_at_utc=eval_iso,
        )


def reap_abandoned_multipart_uploads(
    store: PresignedUploadStore,
    *,
    now_utc: datetime | None = None,
    abandon_timeout_s: int = 3600,
) -> OrphanReapReport:
    """Reap abandoned IN_PROGRESS multipart uploads past abandon_timeout_s to prevent orphan bucket billing."""
    return store.reap_abandoned(now_utc=now_utc, abandon_timeout_s=abandon_timeout_s)


__all__ = [
    "ALLOWED_MIME_EXTENSIONS",
    "HEADER_INSPECT_WINDOW_BYTES",
    "MAX_MULTIPART_PART_BYTES",
    "MAX_MULTIPART_PART_COUNT",
    "MAX_PRESIGN_TTL_S",
    "MIB",
    "MIN_MULTIPART_PART_BYTES",
    "CompletedPartRecord",
    "HeaderInspectionResult",
    "OrphanReapReport",
    "PartChecksumSpec",
    "PresignedMultipartPlan",
    "PresignedPartUploadUrl",
    "PresignedUploadError",
    "PresignedUploadStore",
    "StorageSignerConfig",
    "UploadClearanceReceipt",
    "UploadMimeSpoofError",
    "UploadQuotaExceededError",
    "UploadSecurityValidationError",
    "UploadSessionConflictError",
    "UploadSessionNotFoundError",
    "UploadSessionState",
    "VerifiedMultipartManifest",
    "derive_sigv4_signing_key",
    "inspect_upload_header_bytes",
    "issue_presigned_multipart_plan",
    "reap_abandoned_multipart_uploads",
    "verify_complete_multipart_manifest",
    "verify_presigned_part_url_signature",
    "verify_upload_clearance_receipt",
]
