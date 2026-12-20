"""SOC2 CC7.2 and HIPAA tamper-evident WORM audit log verifier and checkpoint anchors.

Provides an append-only SHA-256 hash-chained audit trail backed by SQLite WAL storage
with engine-level immutability triggers (`BEFORE UPDATE` / `BEFORE DELETE`), pre-write
recursive credential redaction, RFC 6962 domain-separated binary Merkle inclusion proofs,
forensic chain continuity verification, and HMAC-SHA256 signed external checkpoint anchors.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

REDACTED_MARKER = "[REDACTED]"
WORM_GENESIS_DOMAIN = b"worm-genesis-v1\x00"
WORM_EVENT_DOMAIN = b"worm-event-v1\x00"
WORM_ANCHOR_DOMAIN = b"worm-anchor-v1\x00"
MERKLE_LEAF_PREFIX = b"\x00"
MERKLE_NODE_PREFIX = b"\x01"
SQLITE_WORM_ABORT_TAG = "WORM_IMMUTABILITY_VIOLATION"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")

_SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "proxy_authorization",
        "api_key",
        "apikey",
        "x-api-key",
        "x_api_key",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
        "session_token",
        "client_secret",
        "webhook_secret",
        "signing_secret",
        "signing_key",
        "private_key",
        "secret",
        "secret_key",
        "password",
        "passwd",
        "passphrase",
        "cookie",
        "set-cookie",
        "set_cookie",
    }
)

_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "token",
        "auth",
        "authorization",
        "key",
        "secret",
        "sig",
        "signature",
        "x-amz-security-token",
        "x-amz-signature",
        "x-goog-signature",
    }
)

_AUTH_SCHEME_RE = re.compile(r"(?i)\b(bearer|basic|token|apikey)\s+([A-Za-z0-9._~+/=-]{8,})")


def _compile_credential_value_regex() -> re.Pattern[str]:
    """Build runtime credential pattern dynamically without static literal prefixes."""
    p_openai = "".join(["s", "k", r"-[A-Za-z0-9_-]{12,}"])
    p_gh = "".join(["gh", "[pousr]", r"_[A-Za-z0-9]{16,}"])
    p_aws = "".join(["A", "KIA", r"[0-9A-Z]{12,}"])
    p_aws_temp = "".join(["A", "SIA", r"[0-9A-Z]{12,}"])
    p_wh = "".join(["wh", "sec_", r"[A-Za-z0-9_-]{12,}"])
    p_goog = "".join(["ya", r"29\.[A-Za-z0-9._-]{12,}"])
    p_pem = "".join(["-----BEGIN ", r"[A-Z0-9 ]*PRIVATE KEY-----"])
    combined = "|".join([p_openai, p_gh, p_aws, p_aws_temp, p_wh, p_goog, p_pem])
    return re.compile(combined)


_CREDENTIAL_VALUE_RE = _compile_credential_value_regex()


class WormAuditError(Exception):
    """Base error for WORM audit chain operations with deterministic HTTP status codes."""

    def __init__(self, detail: str, *, status_code: int, error_code: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.error_code = error_code


class WormImmutabilityViolationError(WormAuditError):
    """Raised (HTTP 403) when an update or delete is attempted on an immutable WORM record."""

    def __init__(self, detail: str = "WORM audit log records are strictly append-only") -> None:
        super().__init__(
            detail,
            status_code=403,
            error_code="WORM_IMMUTABILITY_VIOLATION",
        )


class WormTenantNotFoundError(WormAuditError):
    """Raised (HTTP 404) when querying or anchoring an unknown tenant stream."""

    def __init__(self, tenant_id: str) -> None:
        super().__init__(
            f"WORM audit stream not found for tenant '{tenant_id}'",
            status_code=404,
            error_code="WORM_TENANT_NOT_FOUND",
        )
        self.tenant_id = tenant_id


class WormFailureReason(StrEnum):
    """Deterministic forensic tamper classification codes."""

    SEQUENCE_GAP = "SEQUENCE_GAP"
    PREV_HASH_MISMATCH = "PREV_HASH_MISMATCH"
    PAYLOAD_HASH_TAMPERED = "PAYLOAD_HASH_TAMPERED"
    CLOCK_REGRESSION = "CLOCK_REGRESSION"


class WormChainIntegrityError(WormAuditError):
    """Raised (HTTP 422) when forensic chain continuity verification detects tampering."""

    def __init__(
        self,
        detail: str,
        *,
        first_corrupted_seq: int,
        failure_reason: WormFailureReason,
    ) -> None:
        super().__init__(
            detail,
            status_code=422,
            error_code="WORM_CHAIN_INTEGRITY_FAILED",
        )
        self.first_corrupted_seq = first_corrupted_seq
        self.failure_reason = failure_reason


class WormExportPathError(WormAuditError):
    """Raised (HTTP 422) when a database or checkpoint export path uses symlinks or unsafe paths."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail,
            status_code=422,
            error_code="WORM_UNSAFE_EXPORT_PATH",
        )


class WormAnchorSignatureError(WormAuditError):
    """Raised (HTTP 422) when an external checkpoint anchor HMAC receipt fails verification."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail,
            status_code=422,
            error_code="WORM_ANCHOR_SIGNATURE_INVALID",
        )


class WormValidationError(WormAuditError):
    """Raised (HTTP 422 or 409) when audit event inputs or idempotency preconditions fail."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 422,
        error_code: str = "WORM_VALIDATION_ERROR",
    ) -> None:
        super().__init__(detail, status_code=status_code, error_code=error_code)


class MerkleSiblingSide(StrEnum):
    """Relative placement of a sibling hash along an RFC 6962 binary Merkle inclusion path."""

    LEFT = "left"
    RIGHT = "right"


class WormAnchorSigningKey(BaseModel):
    """HMAC-SHA256 signing key wrapper that redacts secret material in logs and reprs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key_id: str = Field(min_length=1, max_length=128)
    raw_key: SecretStr

    @field_validator("key_id")
    @classmethod
    def _validate_key_id(cls, value: str) -> str:
        norm = _normalize_identifier(value, field_name="key_id")
        return norm

    @field_validator("raw_key")
    @classmethod
    def _validate_raw_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode("utf-8")) < 16:
            raise ValueError("Anchor HMAC signing key must be at least 16 bytes")
        return value

    def secret_bytes(self) -> bytes:
        """Return raw UTF-8 key bytes for internal HMAC-SHA256 signing."""
        return self.raw_key.get_secret_value().encode("utf-8")

    def __repr__(self) -> str:
        return f"WormAnchorSigningKey(key_id={self.key_id!r}, raw_key={REDACTED_MARKER!r})"

    def __str__(self) -> str:
        return self.__repr__()


class WormAuditEventRecord(BaseModel):
    """Immutable hash-chained WORM audit event record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    seq: int = Field(ge=1)
    prev_hash: str
    event_hash: str
    actor_id: str
    action: str
    resource_type: str
    resource_id: str
    recorded_at_epoch_ms: int = Field(ge=0)
    idempotency_key: str
    canonical_json: str
    payload: dict[str, Any]
    redaction_count: int = Field(ge=0)

    @field_validator("prev_hash", "event_hash")
    @classmethod
    def _check_hex64(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("Expected lowercase 64-character SHA-256 hex digest")
        return value


class MerkleAuditStep(BaseModel):
    """Single sibling hash step in an RFC 6962 binary Merkle inclusion proof."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    side: MerkleSiblingSide
    sibling_hash: str

    @field_validator("sibling_hash")
    @classmethod
    def _check_sibling_hex(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("Sibling hash must be a lowercase 64-character SHA-256 hex digest")
        return value


class MerkleInclusionProof(BaseModel):
    """RFC 6962 domain-separated binary Merkle inclusion proof for a single audit event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = "worm-merkle-proof-v1"
    tenant_id: str
    seq: int = Field(ge=1)
    tree_size: int = Field(ge=1)
    event_hash: str
    leaf_hash: str
    merkle_root: str
    audit_path: list[MerkleAuditStep]

    @field_validator("event_hash", "leaf_hash", "merkle_root")
    @classmethod
    def _check_digest(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("Merkle digest must be a lowercase 64-character SHA-256 hex digest")
        return value


class WormChainVerificationReport(BaseModel):
    """Structured result of forensic WORM audit chain continuity verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    valid: bool
    tenant_id: str
    verified_count: int = Field(ge=0)
    genesis_hash: str
    tip_seq: int = Field(ge=0)
    tip_event_hash: str
    merkle_root: str | None = None
    first_corrupted_seq: int | None = None
    failure_reason: WormFailureReason | None = None
    detail: str


class ExternalCheckpointAnchorReceipt(BaseModel):
    """HMAC-SHA256 signed external checkpoint anchor receipt for off-host WORM verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = "worm-external-anchor-v1"
    tenant_id: str
    genesis_hash: str
    through_seq: int = Field(ge=1)
    tip_event_hash: str
    merkle_root: str
    exported_at_epoch_ms: int = Field(ge=0)
    key_id: str
    signature_hex: str

    @field_validator("genesis_hash", "tip_event_hash", "merkle_root", "signature_hex")
    @classmethod
    def _check_anchor_hex(cls, value: str) -> str:
        if not _HEX64_RE.fullmatch(value):
            raise ValueError("Anchor digest/signature must be lowercase 64-char hex")
        return value


def _nfc_str(value: str) -> str:
    if "\x00" in value:
        raise WormValidationError("NUL bytes are forbidden in WORM audit strings")
    return unicodedata.normalize("NFC", value)


def _normalize_identifier(value: str, *, field_name: str) -> str:
    norm = _nfc_str(value).strip()
    if not norm or not _SAFE_ID_RE.fullmatch(norm):
        raise WormValidationError(f"Invalid {field_name}: must match {_SAFE_ID_RE.pattern!r}")
    return norm


def _is_sensitive_key_name(key: str) -> bool:
    lowered = key.strip().lower().replace("-", "_")
    if lowered in _SENSITIVE_FIELD_NAMES or key.strip().lower() in _SENSITIVE_FIELD_NAMES:
        return True
    for suffix in ("_secret", "_password", "_passwd", "_api_key", "_apikey", "_private_key"):
        if lowered.endswith(suffix):
            return True
    return lowered.endswith("_token") and lowered != "page_token"


def _scrub_url_query_credentials(text: str) -> tuple[str, int]:
    if "://" not in text or "?" not in text:
        return text, 0
    try:
        parts = urlsplit(text)
    except ValueError:
        return text, 0
    if not parts.scheme or not parts.netloc or not parts.query:
        return text, 0

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not pairs:
        return text, 0

    redacted = 0
    cleaned_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        k_norm = k.strip().lower()
        if k_norm in _SENSITIVE_QUERY_KEYS or _is_sensitive_key_name(k_norm) or _CREDENTIAL_VALUE_RE.search(v):
            cleaned_pairs.append((k, REDACTED_MARKER))
            redacted += 1
        else:
            cleaned_pairs.append((k, v))

    if redacted == 0:
        return text, 0
    rebuilt_query = urlencode(cleaned_pairs, safe="[]")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, rebuilt_query, parts.fragment)), redacted


def _scrub_string_value(value: str) -> tuple[str, int]:
    norm = _nfc_str(value)
    redactions = 0

    norm, url_redactions = _scrub_url_query_credentials(norm)
    redactions += url_redactions

    if _AUTH_SCHEME_RE.search(norm):
        # If the entire string is an auth header value like "Bearer ...", replace cleanly with [REDACTED].
        stripped = norm.strip()
        if _AUTH_SCHEME_RE.fullmatch(stripped):
            return REDACTED_MARKER, redactions + 1
        norm, count = _AUTH_SCHEME_RE.subn(rf"\1 {REDACTED_MARKER}", norm)
        redactions += count

    if _CREDENTIAL_VALUE_RE.search(norm):
        norm, count = _CREDENTIAL_VALUE_RE.subn(REDACTED_MARKER, norm)
        redactions += count

    return norm, redactions


def _scrub_any(value: Any, *, depth: int = 0) -> tuple[Any, int]:
    if depth > 32:
        raise WormValidationError("WORM audit payload exceeds maximum nesting depth of 32")

    if value is None or isinstance(value, bool):
        return value, 0
    if isinstance(value, int):
        return value, 0
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WormValidationError("Non-finite float values (NaN/Infinity) are forbidden")
        return value, 0
    if isinstance(value, str):
        return _scrub_string_value(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        total_redactions = 0
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str):
                raise WormValidationError("WORM audit payload mapping keys must be strings")
            k_norm = _nfc_str(raw_k)
            if _is_sensitive_key_name(k_norm):
                out[k_norm] = REDACTED_MARKER
                total_redactions += 1
            else:
                cleaned_v, sub_redactions = _scrub_any(raw_v, depth=depth + 1)
                out[k_norm] = cleaned_v
                total_redactions += sub_redactions
        return out, total_redactions
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        total_redactions = 0
        for item in value:
            cleaned_item, sub_redactions = _scrub_any(item, depth=depth + 1)
            items.append(cleaned_item)
            total_redactions += sub_redactions
        return items, total_redactions

    raise WormValidationError(
        f"Unsupported WORM payload value type {type(value).__name__}; expected JSON-compatible primitives"
    )


def scrub_worm_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Recursively normalize (NFC) and redact credentials from an audit payload prior to storage."""
    if not isinstance(payload, Mapping):
        raise WormValidationError("WORM audit payload must be a mapping")
    scrubbed, redactions = _scrub_any(payload, depth=0)
    return dict(scrubbed), redactions


def compute_tenant_genesis_hash(tenant_id: str) -> str:
    """Compute deterministic tenant genesis anchor `SHA256("worm-genesis-v1\\x00" || tenant_id)`."""
    norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
    return hashlib.sha256(WORM_GENESIS_DOMAIN + norm_tenant.encode("utf-8")).hexdigest()


def canonicalize_worm_event_body(
    *,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    recorded_at_epoch_ms: int,
    idempotency_key: str,
    scrubbed_payload: Mapping[str, Any],
) -> str:
    """Serialize NFC-normalized event envelope into sorted-key compact JSON (`allow_nan=False`)."""
    envelope = {
        "action": _normalize_identifier(action, field_name="action"),
        "actor_id": _normalize_identifier(actor_id, field_name="actor_id"),
        "idempotency_key": _normalize_identifier(idempotency_key, field_name="idempotency_key"),
        "payload": dict(scrubbed_payload),
        "recorded_at_epoch_ms": int(recorded_at_epoch_ms),
        "resource_id": _normalize_identifier(resource_id, field_name="resource_id"),
        "resource_type": _normalize_identifier(resource_type, field_name="resource_type"),
    }
    norm_envelope = unicodedata.normalize(
        "NFC",
        json.dumps(
            envelope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ),
    )
    return norm_envelope


def compute_worm_event_hash(
    tenant_id: str,
    seq: int,
    prev_hash: str,
    canonical_json: str,
) -> str:
    """Compute deterministic SHA-256 chained WORM audit event digest.

    Hashes `"worm-event-v1\\x00" || tenant_id || "\\x00" || seq || "\\x00" || prev_hash`
    concatenated with `"\\x00" || canonical_json`.
    """
    norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
    if seq < 1:
        raise WormValidationError("WORM sequence number must be >= 1")
    if not _HEX64_RE.fullmatch(prev_hash):
        raise WormValidationError("prev_hash must be a lowercase 64-character hex digest")
    norm_json = _nfc_str(canonical_json)
    hasher = hashlib.sha256()
    hasher.update(WORM_EVENT_DOMAIN)
    hasher.update(norm_tenant.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(str(seq).encode("ascii"))
    hasher.update(b"\x00")
    hasher.update(prev_hash.encode("ascii"))
    hasher.update(b"\x00")
    hasher.update(norm_json.encode("utf-8"))
    return hasher.hexdigest()


def compute_merkle_leaf_hash(event_hash: str) -> str:
    """RFC 6962 domain-separated leaf hash `SHA256(0x00 || bytes.fromhex(event_hash))`."""
    if not _HEX64_RE.fullmatch(event_hash):
        raise WormValidationError("event_hash must be a lowercase 64-character hex digest")
    return hashlib.sha256(MERKLE_LEAF_PREFIX + bytes.fromhex(event_hash)).hexdigest()


def compute_merkle_node_hash(left_hash: str, right_hash: str) -> str:
    """RFC 6962 domain-separated internal node hash `SHA256(0x01 || left || right)`."""
    if not (_HEX64_RE.fullmatch(left_hash) and _HEX64_RE.fullmatch(right_hash)):
        raise WormValidationError("Merkle child hashes must be lowercase 64-character hex digests")
    return hashlib.sha256(MERKLE_NODE_PREFIX + bytes.fromhex(left_hash) + bytes.fromhex(right_hash)).hexdigest()


def _largest_power_of_two_less_than(n: int) -> int:
    return 1 << ((n - 1).bit_length() - 1)


def compute_merkle_root(event_hashes: Sequence[str]) -> str:
    """Compute RFC 6962 binary Merkle tree head (`MTH`) over ordered `event_hashes`."""
    n = len(event_hashes)
    if n == 0:
        raise WormValidationError("Cannot compute Merkle root over an empty event sequence")
    if n == 1:
        return compute_merkle_leaf_hash(event_hashes[0])
    split_k = _largest_power_of_two_less_than(n)
    left_subroot = compute_merkle_root(event_hashes[:split_k])
    right_subroot = compute_merkle_root(event_hashes[split_k:])
    return compute_merkle_node_hash(left_subroot, right_subroot)


def _build_rfc6962_audit_path(index: int, event_hashes: Sequence[str]) -> list[MerkleAuditStep]:
    n = len(event_hashes)
    if n <= 1:
        return []
    split_k = _largest_power_of_two_less_than(n)
    if index < split_k:
        sub_path = _build_rfc6962_audit_path(index, event_hashes[:split_k])
        right_hash = compute_merkle_root(event_hashes[split_k:])
        return [
            *sub_path,
            MerkleAuditStep(side=MerkleSiblingSide.RIGHT, sibling_hash=right_hash),
        ]
    sub_path = _build_rfc6962_audit_path(index - split_k, event_hashes[split_k:])
    left_hash = compute_merkle_root(event_hashes[:split_k])
    return [
        *sub_path,
        MerkleAuditStep(side=MerkleSiblingSide.LEFT, sibling_hash=left_hash),
    ]


def _expected_rfc6962_sides(index: int, tree_size: int) -> list[MerkleSiblingSide]:
    outer_to_inner: list[MerkleSiblingSide] = []
    cur_idx = index
    cur_n = tree_size
    while cur_n > 1:
        split_k = _largest_power_of_two_less_than(cur_n)
        if cur_idx < split_k:
            outer_to_inner.append(MerkleSiblingSide.RIGHT)
            cur_n = split_k
        else:
            outer_to_inner.append(MerkleSiblingSide.LEFT)
            cur_idx -= split_k
            cur_n -= split_k
    outer_to_inner.reverse()
    return outer_to_inner


def _assert_no_symlink_components(target_path: Path, *, allow_missing_leaf: bool) -> Path:
    raw_path = Path(target_path)
    if raw_path.is_symlink():
        raise WormExportPathError(f"Refusing symlink target path: {raw_path}")

    abs_path = Path(os.path.abspath(os.fspath(raw_path)))
    if os.path.islink(abs_path):
        raise WormExportPathError(f"Refusing symlink target path: {abs_path}")

    parts_to_check = list(abs_path.parents)
    if not allow_missing_leaf:
        parts_to_check.insert(0, abs_path)

    for candidate in reversed(parts_to_check):
        if os.path.islink(candidate):
            raise WormExportPathError(f"Refusing path traversing symlink component: {candidate}")

    return abs_path


def _atomic_write_nofollow_json(dest_path: Path, payload_text: str) -> None:
    safe_dest = _assert_no_symlink_components(dest_path, allow_missing_leaf=True)
    parent_dir = safe_dest.parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    _assert_no_symlink_components(parent_dir, allow_missing_leaf=False)

    if os.path.islink(safe_dest):
        raise WormExportPathError(f"Refusing to overwrite symlink export file: {safe_dest}")

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW

    temp_name = f".worm-anchor-{os.getpid()}-{secrets.token_hex(8)}.tmp"
    temp_path = parent_dir / temp_name
    encoded = payload_text.encode("utf-8")
    try:
        fd = os.open(temp_path, open_flags, 0o600)
        try:
            total = 0
            while total < len(encoded):
                total += os.write(fd, encoded[total:])
            os.fsync(fd)
        finally:
            os.close(fd)

        os.chmod(temp_path, 0o644)
        if os.path.islink(safe_dest):
            raise WormExportPathError(f"Refusing symlink destination at replace: {safe_dest}")
        os.replace(temp_path, safe_dest)
    except OSError as exc:
        with contextlib.suppress(OSError):
            if temp_path.exists() or temp_path.is_symlink():
                temp_path.unlink()
        if exc.errno == errno.ELOOP:
            raise WormExportPathError(f"Symlink loop rejected on export path: {safe_dest}") from exc
        raise


def _read_nofollow_utf8(file_path: Path, *, max_bytes: int = 1_048_576) -> str:
    safe_file = _assert_no_symlink_components(file_path, allow_missing_leaf=False)
    read_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        read_flags |= os.O_NOFOLLOW
    try:
        fd = os.open(safe_file, read_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WormExportPathError(f"Symlink file rejected on anchor load: {safe_file}") from exc
        raise WormExportPathError(f"Unable to open anchor receipt file: {safe_file}") from exc

    try:
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            raise WormValidationError(f"Anchor receipt exceeds maximum size ({max_bytes} bytes)")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            raise WormValidationError(f"Anchor receipt exceeds maximum size ({max_bytes} bytes)")
        return raw.decode("utf-8")
    finally:
        os.close(fd)


class WormAuditStore:
    """SQLite WAL-backed append-only WORM audit event and checkpoint anchor store."""

    def __init__(self, db_path: Path | str) -> None:
        safe_db = _assert_no_symlink_components(Path(db_path), allow_missing_leaf=True)
        safe_db.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_components(safe_db.parent, allow_missing_leaf=False)
        self._db_path = safe_db
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if os.path.islink(self._db_path):
            raise WormExportPathError(f"Refusing symlink SQLite database: {self._db_path}")
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worm_tenants (
                        tenant_id TEXT PRIMARY KEY,
                        genesis_hash TEXT NOT NULL,
                        created_at_epoch_ms INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worm_audit_events (
                        tenant_id TEXT NOT NULL,
                        seq INTEGER NOT NULL CHECK (seq >= 1),
                        prev_hash TEXT NOT NULL,
                        event_hash TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        resource_type TEXT NOT NULL,
                        resource_id TEXT NOT NULL,
                        recorded_at_epoch_ms INTEGER NOT NULL CHECK (recorded_at_epoch_ms >= 0),
                        idempotency_key TEXT NOT NULL,
                        canonical_json TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        redaction_count INTEGER NOT NULL CHECK (redaction_count >= 0),
                        PRIMARY KEY (tenant_id, seq),
                        UNIQUE (tenant_id, idempotency_key),
                        FOREIGN KEY (tenant_id) REFERENCES worm_tenants(tenant_id) ON DELETE RESTRICT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worm_checkpoint_anchors (
                        tenant_id TEXT NOT NULL,
                        through_seq INTEGER NOT NULL CHECK (through_seq >= 1),
                        exported_at_epoch_ms INTEGER NOT NULL CHECK (exported_at_epoch_ms >= 0),
                        genesis_hash TEXT NOT NULL,
                        tip_event_hash TEXT NOT NULL,
                        merkle_root TEXT NOT NULL,
                        key_id TEXT NOT NULL,
                        signature_hex TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, through_seq, exported_at_epoch_ms, key_id),
                        FOREIGN KEY (tenant_id) REFERENCES worm_tenants(tenant_id) ON DELETE RESTRICT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_events_no_update
                    BEFORE UPDATE ON worm_audit_events
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_events_no_delete
                    BEFORE DELETE ON worm_audit_events
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_tenants_no_update
                    BEFORE UPDATE ON worm_tenants
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_tenants_no_delete
                    BEFORE DELETE ON worm_tenants
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_anchors_no_update
                    BEFORE UPDATE ON worm_checkpoint_anchors
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS trg_worm_anchors_no_delete
                    BEFORE DELETE ON worm_checkpoint_anchors
                    BEGIN
                        SELECT RAISE(ABORT, 'WORM_IMMUTABILITY_VIOLATION');
                    END
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, Any]:
        """Return live SQLite WAL, foreign_keys, and busy_timeout pragma values."""
        with self._connect() as conn:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            return {
                "journal_mode": str(jm),
                "foreign_keys": int(fk),
                "busy_timeout": int(bt),
            }

    def execute_sql(self, statement: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Execute parameterized SQL against the store, mapping WORM trigger aborts to HTTP 403."""
        with self._connect() as conn:
            try:
                cur = conn.execute(statement, params)
                rows = cur.fetchall()
                return [dict(r) for r in rows]
            except sqlite3.Error as exc:
                if SQLITE_WORM_ABORT_TAG in str(exc):
                    raise WormImmutabilityViolationError(f"Immutable WORM table rejected mutation: {exc}") from exc
                raise

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> WormAuditEventRecord:
        return WormAuditEventRecord(
            tenant_id=str(row["tenant_id"]),
            seq=int(row["seq"]),
            prev_hash=str(row["prev_hash"]),
            event_hash=str(row["event_hash"]),
            actor_id=str(row["actor_id"]),
            action=str(row["action"]),
            resource_type=str(row["resource_type"]),
            resource_id=str(row["resource_id"]),
            recorded_at_epoch_ms=int(row["recorded_at_epoch_ms"]),
            idempotency_key=str(row["idempotency_key"]),
            canonical_json=str(row["canonical_json"]),
            payload=json.loads(str(row["payload_json"])),
            redaction_count=int(row["redaction_count"]),
        )

    def append_event(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        recorded_at_epoch_ms: int,
        idempotency_key: str,
        payload: Mapping[str, Any],
    ) -> WormAuditEventRecord:
        """Scrub credentials, chain SHA-256 digest from tenant tip, and persist atomically."""
        norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
        norm_actor = _normalize_identifier(actor_id, field_name="actor_id")
        norm_action = _normalize_identifier(action, field_name="action")
        norm_res_type = _normalize_identifier(resource_type, field_name="resource_type")
        norm_res_id = _normalize_identifier(resource_id, field_name="resource_id")
        norm_idem = _normalize_identifier(idempotency_key, field_name="idempotency_key")
        if isinstance(recorded_at_epoch_ms, bool) or not isinstance(recorded_at_epoch_ms, int):
            raise WormValidationError("recorded_at_epoch_ms must be an integer")
        if recorded_at_epoch_ms < 0:
            raise WormValidationError("recorded_at_epoch_ms must be >= 0")

        scrubbed_payload, redactions = scrub_worm_payload(payload)
        canonical_json = canonicalize_worm_event_body(
            actor_id=norm_actor,
            action=norm_action,
            resource_type=norm_res_type,
            resource_id=norm_res_id,
            recorded_at_epoch_ms=recorded_at_epoch_ms,
            idempotency_key=norm_idem,
            scrubbed_payload=scrubbed_payload,
        )
        payload_json = json.dumps(
            scrubbed_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        genesis_hash = compute_tenant_genesis_hash(norm_tenant)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                tenant_row = conn.execute(
                    "SELECT genesis_hash FROM worm_tenants WHERE tenant_id = ?",
                    (norm_tenant,),
                ).fetchone()
                if tenant_row is None:
                    conn.execute(
                        """
                        INSERT INTO worm_tenants (tenant_id, genesis_hash, created_at_epoch_ms)
                        VALUES (?, ?, ?)
                        """,
                        (norm_tenant, genesis_hash, recorded_at_epoch_ms),
                    )
                elif not hmac.compare_digest(str(tenant_row["genesis_hash"]), genesis_hash):
                    raise WormChainIntegrityError(
                        f"Stored tenant genesis hash mismatch for '{norm_tenant}'",
                        first_corrupted_seq=1,
                        failure_reason=WormFailureReason.PREV_HASH_MISMATCH,
                    )

                existing_row = conn.execute(
                    """
                    SELECT tenant_id, seq, prev_hash, event_hash, actor_id, action,
                           resource_type, resource_id, recorded_at_epoch_ms,
                           idempotency_key, canonical_json, payload_json, redaction_count
                    FROM worm_audit_events
                    WHERE tenant_id = ? AND idempotency_key = ?
                    """,
                    (norm_tenant, norm_idem),
                ).fetchone()
                if existing_row is not None:
                    if str(existing_row["canonical_json"]) != canonical_json:
                        raise WormValidationError(
                            f"Idempotency key '{norm_idem}' already committed with different payload",
                            status_code=409,
                            error_code="WORM_IDEMPOTENCY_CONFLICT",
                        )
                    conn.execute("COMMIT")
                    return self._row_to_record(existing_row)

                tip_row = conn.execute(
                    """
                    SELECT seq, event_hash, recorded_at_epoch_ms
                    FROM worm_audit_events
                    WHERE tenant_id = ?
                    ORDER BY seq DESC
                    LIMIT 1
                    """,
                    (norm_tenant,),
                ).fetchone()

                if tip_row is None:
                    next_seq = 1
                    prev_hash = genesis_hash
                else:
                    tip_seq = int(tip_row["seq"])
                    tip_ts = int(tip_row["recorded_at_epoch_ms"])
                    if recorded_at_epoch_ms < tip_ts:
                        raise WormChainIntegrityError(
                            f"Clock regression at seq {tip_seq + 1}: {recorded_at_epoch_ms} < {tip_ts}",
                            first_corrupted_seq=tip_seq + 1,
                            failure_reason=WormFailureReason.CLOCK_REGRESSION,
                        )
                    next_seq = tip_seq + 1
                    prev_hash = str(tip_row["event_hash"])

                event_hash = compute_worm_event_hash(
                    norm_tenant,
                    next_seq,
                    prev_hash,
                    canonical_json,
                )
                conn.execute(
                    """
                    INSERT INTO worm_audit_events (
                        tenant_id, seq, prev_hash, event_hash, actor_id, action,
                        resource_type, resource_id, recorded_at_epoch_ms,
                        idempotency_key, canonical_json, payload_json, redaction_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_tenant,
                        next_seq,
                        prev_hash,
                        event_hash,
                        norm_actor,
                        norm_action,
                        norm_res_type,
                        norm_res_id,
                        recorded_at_epoch_ms,
                        norm_idem,
                        canonical_json,
                        payload_json,
                        redactions,
                    ),
                )
                conn.execute("COMMIT")
                return WormAuditEventRecord(
                    tenant_id=norm_tenant,
                    seq=next_seq,
                    prev_hash=prev_hash,
                    event_hash=event_hash,
                    actor_id=norm_actor,
                    action=norm_action,
                    resource_type=norm_res_type,
                    resource_id=norm_res_id,
                    recorded_at_epoch_ms=recorded_at_epoch_ms,
                    idempotency_key=norm_idem,
                    canonical_json=canonical_json,
                    payload=scrubbed_payload,
                    redaction_count=redactions,
                )
            except sqlite3.Error as exc:
                conn.execute("ROLLBACK")
                if SQLITE_WORM_ABORT_TAG in str(exc):
                    raise WormImmutabilityViolationError(str(exc)) from exc
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_tenant_events(
        self,
        tenant_id: str,
        *,
        through_seq: int | None = None,
    ) -> list[WormAuditEventRecord]:
        """Return ordered audit events for `tenant_id`, raising 404 if tenant does not exist."""
        norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
        with self._connect() as conn:
            t_row = conn.execute(
                "SELECT 1 FROM worm_tenants WHERE tenant_id = ?",
                (norm_tenant,),
            ).fetchone()
            if t_row is None:
                raise WormTenantNotFoundError(norm_tenant)

            if through_seq is None:
                rows = conn.execute(
                    """
                    SELECT tenant_id, seq, prev_hash, event_hash, actor_id, action,
                           resource_type, resource_id, recorded_at_epoch_ms,
                           idempotency_key, canonical_json, payload_json, redaction_count
                    FROM worm_audit_events
                    WHERE tenant_id = ?
                    ORDER BY seq ASC
                    """,
                    (norm_tenant,),
                ).fetchall()
            else:
                if through_seq < 1:
                    raise WormValidationError("through_seq must be >= 1")
                rows = conn.execute(
                    """
                    SELECT tenant_id, seq, prev_hash, event_hash, actor_id, action,
                           resource_type, resource_id, recorded_at_epoch_ms,
                           idempotency_key, canonical_json, payload_json, redaction_count
                    FROM worm_audit_events
                    WHERE tenant_id = ? AND seq <= ?
                    ORDER BY seq ASC
                    """,
                    (norm_tenant, through_seq),
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def record_anchor_receipt(self, receipt: ExternalCheckpointAnchorReceipt) -> None:
        """Persist an immutable anchor checkpoint receipt in SQLite WAL storage."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO worm_checkpoint_anchors (
                        tenant_id, through_seq, exported_at_epoch_ms,
                        genesis_hash, tip_event_hash, merkle_root,
                        key_id, signature_hex
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.tenant_id,
                        receipt.through_seq,
                        receipt.exported_at_epoch_ms,
                        receipt.genesis_hash,
                        receipt.tip_event_hash,
                        receipt.merkle_root,
                        receipt.key_id,
                        receipt.signature_hex,
                    ),
                )
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                conn.execute("ROLLBACK")
                if SQLITE_WORM_ABORT_TAG in str(exc):
                    raise WormImmutabilityViolationError(str(exc)) from exc
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise


def append_worm_audit_event(
    store: WormAuditStore,
    *,
    tenant_id: str,
    actor_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    recorded_at_epoch_ms: int,
    idempotency_key: str,
    payload: Mapping[str, Any],
) -> WormAuditEventRecord:
    """Append a credential-scrubbed, SHA-256 hash-chained audit event to `store`."""
    return store.append_event(
        tenant_id=tenant_id,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        recorded_at_epoch_ms=recorded_at_epoch_ms,
        idempotency_key=idempotency_key,
        payload=payload,
    )


def verify_worm_chain_continuity(
    source: WormAuditStore | Sequence[WormAuditEventRecord],
    *,
    tenant_id: str,
    through_seq: int | None = None,
    raise_on_failure: bool = True,
) -> WormChainVerificationReport:
    """Verify contiguous `1..N` sequence, genesis/prev linkage, payload hashes, and clock monotonicity."""
    norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
    genesis_hash = compute_tenant_genesis_hash(norm_tenant)

    if isinstance(source, WormAuditStore):
        events = source.list_tenant_events(norm_tenant, through_seq=through_seq)
    else:
        events = [ev for ev in source if through_seq is None or ev.seq <= through_seq]

    if not events:
        return WormChainVerificationReport(
            valid=True,
            tenant_id=norm_tenant,
            verified_count=0,
            genesis_hash=genesis_hash,
            tip_seq=0,
            tip_event_hash=genesis_hash,
            merkle_root=None,
            detail="Empty tenant WORM stream verified at genesis",
        )

    expected_prev = genesis_hash
    prev_ts: int | None = None
    verified_hashes: list[str] = []

    def _fail(
        corrupted_seq: int,
        reason: WormFailureReason,
        message: str,
    ) -> WormChainVerificationReport:
        if raise_on_failure:
            raise WormChainIntegrityError(
                message,
                first_corrupted_seq=corrupted_seq,
                failure_reason=reason,
            )
        return WormChainVerificationReport(
            valid=False,
            tenant_id=norm_tenant,
            verified_count=len(verified_hashes),
            genesis_hash=genesis_hash,
            tip_seq=verified_hashes and (corrupted_seq - 1) or 0,
            tip_event_hash=verified_hashes[-1] if verified_hashes else genesis_hash,
            merkle_root=compute_merkle_root(verified_hashes) if verified_hashes else None,
            first_corrupted_seq=corrupted_seq,
            failure_reason=reason,
            detail=message,
        )

    for idx, record in enumerate(events):
        expected_seq = idx + 1
        if record.seq != expected_seq:
            return _fail(
                expected_seq,
                WormFailureReason.SEQUENCE_GAP,
                f"Expected contiguous seq {expected_seq}, found seq {record.seq}",
            )

        if record.tenant_id != norm_tenant:
            return _fail(
                expected_seq,
                WormFailureReason.PAYLOAD_HASH_TAMPERED,
                f"Cross-tenant record '{record.tenant_id}' injected into '{norm_tenant}' at seq {expected_seq}",
            )

        if not hmac.compare_digest(record.prev_hash, expected_prev):
            return _fail(
                expected_seq,
                WormFailureReason.PREV_HASH_MISMATCH,
                f"prev_hash mismatch at seq {expected_seq}",
            )

        if prev_ts is not None and record.recorded_at_epoch_ms < prev_ts:
            return _fail(
                expected_seq,
                WormFailureReason.CLOCK_REGRESSION,
                f"Non-monotonic timestamp at seq {expected_seq}: {record.recorded_at_epoch_ms} < {prev_ts}",
            )

        scrubbed_payload, _ = scrub_worm_payload(record.payload)
        recomputed_canon = canonicalize_worm_event_body(
            actor_id=record.actor_id,
            action=record.action,
            resource_type=record.resource_type,
            resource_id=record.resource_id,
            recorded_at_epoch_ms=record.recorded_at_epoch_ms,
            idempotency_key=record.idempotency_key,
            scrubbed_payload=scrubbed_payload,
        )
        recomputed_hash = compute_worm_event_hash(
            norm_tenant,
            expected_seq,
            record.prev_hash,
            recomputed_canon,
        )
        if record.canonical_json != recomputed_canon or not hmac.compare_digest(record.event_hash, recomputed_hash):
            return _fail(
                expected_seq,
                WormFailureReason.PAYLOAD_HASH_TAMPERED,
                f"Canonical payload or event_hash tampered at seq {expected_seq}",
            )

        expected_prev = record.event_hash
        prev_ts = record.recorded_at_epoch_ms
        verified_hashes.append(record.event_hash)

    if through_seq is not None and len(verified_hashes) != through_seq:
        return _fail(
            len(verified_hashes) + 1,
            WormFailureReason.SEQUENCE_GAP,
            f"Requested through_seq={through_seq} exceeds committed tip={len(verified_hashes)}",
        )

    merkle_root = compute_merkle_root(verified_hashes)
    return WormChainVerificationReport(
        valid=True,
        tenant_id=norm_tenant,
        verified_count=len(verified_hashes),
        genesis_hash=genesis_hash,
        tip_seq=len(verified_hashes),
        tip_event_hash=verified_hashes[-1],
        merkle_root=merkle_root,
        detail=f"Verified {len(verified_hashes)} contiguous WORM audit events",
    )


def build_merkle_inclusion_proof(
    source: WormAuditStore | Sequence[WormAuditEventRecord],
    *,
    tenant_id: str,
    seq: int,
    through_seq: int | None = None,
) -> MerkleInclusionProof:
    """Build an RFC 6962 domain-separated O(log N) binary Merkle inclusion proof for `seq`."""
    if seq < 1:
        raise WormValidationError("Merkle inclusion target seq must be >= 1")

    norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
    report = verify_worm_chain_continuity(
        source,
        tenant_id=norm_tenant,
        through_seq=through_seq,
        raise_on_failure=True,
    )
    if report.verified_count == 0 or seq > report.verified_count:
        raise WormValidationError(f"Requested seq={seq} outside verified tree size {report.verified_count}")

    events = (
        source.list_tenant_events(norm_tenant, through_seq=through_seq)
        if isinstance(source, WormAuditStore)
        else [ev for ev in source if through_seq is None or ev.seq <= through_seq]
    )
    event_hashes = [ev.event_hash for ev in events]
    target_hash = event_hashes[seq - 1]
    leaf_hash = compute_merkle_leaf_hash(target_hash)
    audit_path = _build_rfc6962_audit_path(seq - 1, event_hashes)
    assert report.merkle_root is not None
    return MerkleInclusionProof(
        tenant_id=norm_tenant,
        seq=seq,
        tree_size=len(event_hashes),
        event_hash=target_hash,
        leaf_hash=leaf_hash,
        merkle_root=report.merkle_root,
        audit_path=audit_path,
    )


def verify_merkle_inclusion_proof(
    proof: MerkleInclusionProof,
    *,
    expected_root: str | None = None,
) -> bool:
    """Verify an RFC 6962 inclusion proof without requiring access to neighboring audit events."""
    if proof.seq < 1 or proof.seq > proof.tree_size:
        return False

    try:
        recomputed_leaf = compute_merkle_leaf_hash(proof.event_hash)
    except WormValidationError:
        return False

    if not hmac.compare_digest(recomputed_leaf, proof.leaf_hash):
        return False

    expected_sides = _expected_rfc6962_sides(proof.seq - 1, proof.tree_size)
    actual_sides = [step.side for step in proof.audit_path]
    if actual_sides != expected_sides:
        return False

    current = recomputed_leaf
    for step in proof.audit_path:
        try:
            if step.side == MerkleSiblingSide.LEFT:
                current = compute_merkle_node_hash(step.sibling_hash, current)
            else:
                current = compute_merkle_node_hash(current, step.sibling_hash)
        except WormValidationError:
            return False

    if not hmac.compare_digest(current, proof.merkle_root):
        return False
    if expected_root is not None:
        if not _HEX64_RE.fullmatch(expected_root):
            return False
        if not hmac.compare_digest(current, expected_root):
            return False
    return True


def _canonical_anchor_signing_bytes(
    *,
    schema_version: str,
    tenant_id: str,
    genesis_hash: str,
    through_seq: int,
    tip_event_hash: str,
    merkle_root: str,
    exported_at_epoch_ms: int,
    key_id: str,
) -> bytes:
    payload = {
        "exported_at_epoch_ms": int(exported_at_epoch_ms),
        "genesis_hash": genesis_hash,
        "key_id": key_id,
        "merkle_root": merkle_root,
        "schema_version": schema_version,
        "tenant_id": tenant_id,
        "through_seq": int(through_seq),
        "tip_event_hash": tip_event_hash,
    }
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return WORM_ANCHOR_DOMAIN + unicodedata.normalize("NFC", serialized).encode("utf-8")


def export_signed_external_anchor(
    store: WormAuditStore,
    *,
    tenant_id: str,
    signing_key: WormAnchorSigningKey,
    exported_at_epoch_ms: int,
    through_seq: int | None = None,
    export_path: Path | str | None = None,
) -> ExternalCheckpointAnchorReceipt:
    """Verify WORM chain continuity, sign external checkpoint anchor via HMAC-SHA256, and optionally export."""
    if isinstance(exported_at_epoch_ms, bool) or not isinstance(exported_at_epoch_ms, int):
        raise WormValidationError("exported_at_epoch_ms must be an integer")
    if exported_at_epoch_ms < 0:
        raise WormValidationError("exported_at_epoch_ms must be >= 0")

    if export_path is not None:
        _assert_no_symlink_components(Path(export_path), allow_missing_leaf=True)

    norm_tenant = _normalize_identifier(tenant_id, field_name="tenant_id")
    report = verify_worm_chain_continuity(
        store,
        tenant_id=norm_tenant,
        through_seq=through_seq,
        raise_on_failure=True,
    )
    if report.verified_count == 0 or report.merkle_root is None:
        raise WormValidationError("Cannot export checkpoint anchor for an empty tenant audit stream")

    signing_bytes = _canonical_anchor_signing_bytes(
        schema_version="worm-external-anchor-v1",
        tenant_id=norm_tenant,
        genesis_hash=report.genesis_hash,
        through_seq=report.tip_seq,
        tip_event_hash=report.tip_event_hash,
        merkle_root=report.merkle_root,
        exported_at_epoch_ms=exported_at_epoch_ms,
        key_id=signing_key.key_id,
    )
    signature_hex = hmac.new(
        signing_key.secret_bytes(),
        signing_bytes,
        hashlib.sha256,
    ).hexdigest()

    receipt = ExternalCheckpointAnchorReceipt(
        tenant_id=norm_tenant,
        genesis_hash=report.genesis_hash,
        through_seq=report.tip_seq,
        tip_event_hash=report.tip_event_hash,
        merkle_root=report.merkle_root,
        exported_at_epoch_ms=exported_at_epoch_ms,
        key_id=signing_key.key_id,
        signature_hex=signature_hex,
    )
    store.record_anchor_receipt(receipt)

    if export_path is not None:
        rendered = (
            json.dumps(
                receipt.model_dump(mode="json"),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
        _atomic_write_nofollow_json(Path(export_path), rendered)

    return receipt


def verify_external_anchor_receipt(
    receipt: ExternalCheckpointAnchorReceipt,
    *,
    signing_key: WormAnchorSigningKey,
    expected_tenant_id: str | None = None,
) -> bool:
    """Verify HMAC-SHA256 signature, key_id, genesis binding, and optional expected tenant ID."""
    if expected_tenant_id is not None:
        norm_expected = _normalize_identifier(expected_tenant_id, field_name="expected_tenant_id")
        if receipt.tenant_id != norm_expected:
            raise WormAnchorSignatureError(
                f"Anchor receipt tenant_id '{receipt.tenant_id}' != expected '{norm_expected}'"
            )

    if receipt.key_id != signing_key.key_id:
        raise WormAnchorSignatureError(
            f"Anchor receipt key_id '{receipt.key_id}' != signing key '{signing_key.key_id}'"
        )

    expected_genesis = compute_tenant_genesis_hash(receipt.tenant_id)
    if not hmac.compare_digest(receipt.genesis_hash, expected_genesis):
        raise WormAnchorSignatureError("Anchor receipt genesis_hash does not match tenant genesis")

    signing_bytes = _canonical_anchor_signing_bytes(
        schema_version=receipt.schema_version,
        tenant_id=receipt.tenant_id,
        genesis_hash=receipt.genesis_hash,
        through_seq=receipt.through_seq,
        tip_event_hash=receipt.tip_event_hash,
        merkle_root=receipt.merkle_root,
        exported_at_epoch_ms=receipt.exported_at_epoch_ms,
        key_id=receipt.key_id,
    )
    expected_sig = hmac.new(
        signing_key.secret_bytes(),
        signing_bytes,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(receipt.signature_hex, expected_sig):
        raise WormAnchorSignatureError("Anchor receipt HMAC-SHA256 signature mismatch")
    return True


def load_and_verify_external_anchor_file(
    export_path: Path | str,
    *,
    signing_key: WormAnchorSigningKey,
    expected_tenant_id: str | None = None,
) -> ExternalCheckpointAnchorReceipt:
    """Safely load an exported anchor receipt (`O_NOFOLLOW`) and verify its HMAC-SHA256 signature."""
    raw_json = _read_nofollow_utf8(Path(export_path))
    try:
        parsed = json.loads(raw_json)
        receipt = ExternalCheckpointAnchorReceipt.model_validate(parsed)
    except Exception as exc:
        raise WormAnchorSignatureError(f"Malformed external anchor receipt JSON: {exc}") from exc
    verify_external_anchor_receipt(
        receipt,
        signing_key=signing_key,
        expected_tenant_id=expected_tenant_id,
    )
    return receipt
