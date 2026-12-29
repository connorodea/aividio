"""Content-addressed Merkle render-stage cache, singleflight coalescer, and CAS evictor.

Implements tenant-isolated render-stage deduplication using Python 3.13 stdlib + Pydantic only:
1. ``compute_stage_cache_key``: domain-separated SHA-256 Merkle cache key across
   ``(tenant_id, stage_kind, schema_version, provider_id, model_version, canonical_params,
   upstream_artifact_sha256s)`` with Unicode ``NFC`` normalization, finite 6-decimal float
   canonicalization (``-0.0 -> 0.0``, ``422`` on ``NaN``/``Inf``), recursive key sorting, and
   volatile transport-field stripping.
2. ``lookup_or_claim_inflight`` / ``complete_inflight_render`` / ``fail_inflight_render``:
   tenant-scoped stampede singleflight coalescer with fenced leases, automatic stale-lease
   takeover after ``lease_ttl_s``, ``409`` zombie-worker fencing, and ``404`` cross-tenant
   isolation.
3. Content-addressed blob storage with ``O_NOFOLLOW`` + atomic temp-file ``os.replace`` writes,
   per-tenant reference counting, and read-time SHA-256 + byte-size verification that quarantines
   corrupted files as ``corrupted_invalidated`` and returns a clean ``cache_miss``.
4. ``evict_to_byte_budget`` & ``CacheSavingsReport``: pinned-safe TTL-first then weighted
   ``(last_accessed_ts ASC, recompute_cost_microdollars ASC)`` byte-budget eviction plus
   HMAC-SHA256 tamper-evident cost/compute savings reporting on SQLite WAL (`BEGIN IMMEDIATE`).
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
import sqlite3
import sys
import unicodedata
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DOMAIN_PREFIX = b"filmfusion.render_stage_cache.v1\x00"
_REDACTED_REPR = "<redacted>"

_VOLATILE_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "request_id",
        "trace_id",
        "submitted_at",
        "correlation_id",
        "client_timestamp",
    }
)

SingleflightDecision = Literal["cache_hit", "claim_compute", "await_inflight"]
CacheEntryStatus = Literal[
    "inflight",
    "ready",
    "failed",
    "corrupted_invalidated",
    "evicted",
]


class RenderCacheError(Exception):
    """Base error for render-stage cache validation, conflict, and tenant isolation."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class RenderCacheNotFoundError(RenderCacheError):
    """Raised with HTTP 404 semantics when a cache entry is missing or belongs to another tenant."""

    status_code: int = 404

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=404)


class RenderCacheConflictError(RenderCacheError):
    """Raised with HTTP 409 semantics when a superseded or invalid lease attempts to commit."""

    status_code: int = 409

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=409)


class RenderCacheValidationError(RenderCacheError):
    """Raised with HTTP 422 semantics on NaN/Inf, malformed hashes, symlink paths, or tamper."""

    status_code: int = 422

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=422)


def _nfc_clean_identifier(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise RenderCacheValidationError(f"{field_name} must be a string")
    normed = unicodedata.normalize("NFC", value.strip())
    if not _SAFE_IDENT_RE.fullmatch(normed):
        raise RenderCacheValidationError(f"Invalid {field_name}: must match ^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,127}}$")
    return normed


def _nfc_nonempty_str(value: str, *, field_name: str, max_len: int = 256) -> str:
    if not isinstance(value, str):
        raise RenderCacheValidationError(f"{field_name} must be a string")
    normed = unicodedata.normalize("NFC", value.strip())
    if not normed or len(normed) > max_len:
        raise RenderCacheValidationError(f"{field_name} must be 1..{max_len} characters")
    if any(ord(ch) < 32 for ch in normed):
        raise RenderCacheValidationError(f"{field_name} must not contain control characters")
    return normed


def _require_nonneg_int(value: object, *, field_name: str, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RenderCacheValidationError(f"{field_name} must be an exact integer")
    if value < min_value:
        raise RenderCacheValidationError(f"{field_name} must be >= {min_value}")
    return value


def _validate_sha256_hex(digest: str, *, field_name: str = "sha256") -> str:
    if not isinstance(digest, str):
        raise RenderCacheValidationError(f"{field_name} must be a 64-char hex string")
    low = digest.strip().lower()
    if not _HEX64_RE.fullmatch(low):
        raise RenderCacheValidationError(f"Invalid {field_name}: expected 64 lowercase hex chars")
    return low


def _canonicalize_value(value: Any) -> Any:
    """Recursively normalize stage parameters (NFC strings, 6-dp finite floats, sorted keys)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return {"__t": "i", "v": value}
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RenderCacheValidationError("Stage cache parameters cannot contain NaN or Inf")
        rounded = round(value, 6)
        if rounded == 0.0:
            rounded = 0.0
        return {"__t": "f", "v": f"{rounded:.6f}"}
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, (list, tuple)):
        return [_canonicalize_value(item) for item in value]
    if isinstance(value, Mapping):
        normalized_items: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str):
                raise RenderCacheValidationError("Stage parameter mapping keys must be strings")
            norm_k = unicodedata.normalize("NFC", raw_k)
            if norm_k in _VOLATILE_PARAM_KEYS:
                continue
            canon_v = _canonicalize_value(raw_v)
            if norm_k in normalized_items and normalized_items[norm_k] != canon_v:
                raise RenderCacheValidationError(f"Conflicting duplicate NFC-normalized parameter key '{norm_k}'")
            normalized_items[norm_k] = canon_v
        return {k: normalized_items[k] for k in sorted(normalized_items)}
    raise RenderCacheValidationError(
        f"Unsupported parameter type for deterministic stage caching: {type(value).__name__}"
    )


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


class StageCacheKey(str):
    """64-char lowercase SHA-256 stage cache key carrying canonical Merkle metadata."""

    cache_key_sha256: str
    upstream_merkle_root: str
    canonical_envelope_json: str

    def __new__(
        cls,
        digest_hex: str,
        *,
        upstream_merkle_root: str = "",
        canonical_envelope_json: str = "",
    ) -> StageCacheKey:
        obj = super().__new__(cls, digest_hex)
        obj.cache_key_sha256 = digest_hex
        obj.upstream_merkle_root = upstream_merkle_root
        obj.canonical_envelope_json = canonical_envelope_json
        return obj


def compute_stage_cache_key(
    *,
    tenant_id: str,
    stage_kind: str,
    schema_version: int | str,
    provider_id: str,
    model_version: str,
    params: Mapping[str, Any],
    upstream_artifact_sha256s: Sequence[str] = (),
) -> StageCacheKey:
    """Compute a domain-separated Merkle SHA-256 stage cache key."""
    clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
    clean_stage = _nfc_clean_identifier(stage_kind, field_name="stage_kind")
    clean_provider = _nfc_clean_identifier(provider_id, field_name="provider_id")
    clean_model = _nfc_nonempty_str(model_version, field_name="model_version", max_len=128)

    if isinstance(schema_version, bool):
        raise RenderCacheValidationError("schema_version cannot be a boolean")
    if isinstance(schema_version, int):
        if schema_version < 1:
            raise RenderCacheValidationError("integer schema_version must be >= 1")
        norm_schema = str(schema_version)
    elif isinstance(schema_version, str):
        norm_schema = _nfc_nonempty_str(schema_version, field_name="schema_version", max_len=64)
    else:
        raise RenderCacheValidationError("schema_version must be an int or non-empty str")

    if not isinstance(params, Mapping):
        raise RenderCacheValidationError("params must be a mapping")
    canonical_params = _canonicalize_value(params)

    normalized_upstreams = [
        _validate_sha256_hex(item, field_name=f"upstream_artifact_sha256s[{idx}]")
        for idx, item in enumerate(upstream_artifact_sha256s)
    ]
    upstream_root = hashlib.sha256("|".join(normalized_upstreams).encode("ascii")).hexdigest()

    envelope = {
        "canonical_params": canonical_params,
        "model_version": clean_model,
        "provider_id": clean_provider,
        "schema_version": norm_schema,
        "stage_kind": clean_stage,
        "tenant_id": clean_tenant,
        "upstream_artifact_sha256s": normalized_upstreams,
        "upstream_merkle_root": upstream_root,
    }
    envelope_bytes = _canonical_json_bytes(envelope)
    digest = hashlib.sha256(_DOMAIN_PREFIX + envelope_bytes).hexdigest()
    return StageCacheKey(
        digest,
        upstream_merkle_root=upstream_root,
        canonical_envelope_json=envelope_bytes.decode("utf-8"),
    )


class SingleflightLookupResult(BaseModel):
    """Result of ``lookup_or_claim_inflight``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: SingleflightDecision
    entry_id: str
    cache_key: str
    lease_token: str | None = None
    lease_expires_at_ts: int | None = None
    artifact_sha256: str | None = None
    byte_size: int | None = None
    media_type: str | None = None
    saved_cost_microdollars: int = 0
    saved_compute_ms: int = 0


class CacheEntryRecord(BaseModel):
    """Metadata record for a tenant-scoped render-stage cache entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entry_id: str
    tenant_id: str
    cache_key: str
    stage_kind: str
    status: CacheEntryStatus
    artifact_sha256: str | None = None
    byte_size: int = 0
    media_type: str | None = None
    recompute_cost_microdollars: int = 0
    compute_duration_ms: int = 0
    created_ts: int
    last_accessed_ts: int
    expires_at_ts: int | None = None
    hit_count: int = 0
    lease_epoch: int = 0


class ArtifactReadResult(BaseModel):
    """Outcome of ``read_cached_artifact`` with read-time SHA-256 verification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["cache_hit", "cache_miss"]
    entry_id: str
    reason: str | None = None
    data: bytes | None = None
    artifact_sha256: str | None = None
    byte_size: int | None = None
    media_type: str | None = None


class EvictionSummary(BaseModel):
    """Summary of ``evict_to_byte_budget`` across TTL and weighted-LRU phases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    bytes_before: int
    bytes_after: int
    expired_evicted_count: int
    lru_evicted_count: int
    evicted_entry_ids: tuple[str, ...]
    unlinked_blob_count: int
    pinned_preserved_count: int


class CacheSavingsReport(BaseModel):
    """HMAC-SHA256 tamper-evident telemetry & savings report for a tenant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    report_id: str
    tenant_id: str
    generated_at_utc: str
    hit_count: int
    miss_claim_count: int
    coalesced_inflight_count: int
    stale_lease_takeover_count: int
    corrupted_invalidated_count: int
    evicted_count: int
    saved_cost_microdollars: int
    saved_compute_ms: int
    active_ready_entries: int
    physical_cas_bytes: int
    algorithm: Literal["hmac-sha256"] = "hmac-sha256"
    signature_hex: str

    def canonical_signing_bytes(self) -> bytes:
        payload = {
            "active_ready_entries": self.active_ready_entries,
            "algorithm": self.algorithm,
            "coalesced_inflight_count": self.coalesced_inflight_count,
            "corrupted_invalidated_count": self.corrupted_invalidated_count,
            "evicted_count": self.evicted_count,
            "generated_at_utc": self.generated_at_utc,
            "hit_count": self.hit_count,
            "miss_claim_count": self.miss_claim_count,
            "physical_cas_bytes": self.physical_cas_bytes,
            "report_id": self.report_id,
            "saved_compute_ms": self.saved_compute_ms,
            "saved_cost_microdollars": self.saved_cost_microdollars,
            "stale_lease_takeover_count": self.stale_lease_takeover_count,
            "tenant_id": self.tenant_id,
        }
        return _canonical_json_bytes(payload)


def _normalize_signing_bytes(
    signing_material: bytes | str | None,
    signing_secret: bytes | str | None,
) -> bytes:
    chosen = signing_material if signing_material is not None else signing_secret
    if chosen is None:
        raise RenderCacheValidationError("HMAC signing material is required")
    raw = chosen.encode("utf-8") if isinstance(chosen, str) else bytes(chosen)
    if len(raw) < 16:
        raise RenderCacheValidationError("HMAC signing material must be at least 16 bytes")
    return raw


def verify_cache_savings_report(
    report: CacheSavingsReport,
    signing_material: bytes | str | None = None,
    *,
    signing_secret: bytes | str | None = None,
) -> bool:
    """Verify ``CacheSavingsReport`` HMAC-SHA256 signature (`422` on tamper)."""
    key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
    expected = hmac.new(key_bytes, report.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, report.signature_hex):
        raise RenderCacheValidationError("CacheSavingsReport HMAC signature verification failed")
    return True


def _is_allowed_platform_root_symlink(candidate: Path) -> bool:
    if sys.platform != "darwin":
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _assert_no_symlink_components(target_path: Path) -> Path:
    expanded = target_path.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    current = Path(expanded.anchor)
    for part in expanded.parts[1:]:
        current = current / part
        if current.is_symlink() and not _is_allowed_platform_root_symlink(current):
            raise RenderCacheValidationError(f"Symlink path component prohibited: {current}")
    return expanded


def _validate_safe_sqlite_path(db_path: Path | str) -> Path:
    expanded = _assert_no_symlink_components(Path(db_path))
    parent = expanded.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() and not _is_allowed_platform_root_symlink(parent):
        raise RenderCacheValidationError(f"Symlink parent directory prohibited: {parent}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(expanded), flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EPERM, errno.EACCES}:
            raise RenderCacheValidationError(f"Refusing unsafe or symlinked SQLite file path: {expanded}") from exc
        raise
    else:
        os.close(fd)
    return expanded


def _validate_safe_cas_root(cas_root: Path | str) -> Path:
    expanded = _assert_no_symlink_components(Path(cas_root))
    expanded.mkdir(parents=True, exist_ok=True, mode=0o700)
    if expanded.is_symlink() and not _is_allowed_platform_root_symlink(expanded):
        raise RenderCacheValidationError(f"Symlink CAS root prohibited: {expanded}")
    return expanded


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS render_cache_entries (
    entry_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    stage_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    lease_token TEXT,
    lease_expires_at_ts INTEGER,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    artifact_sha256 TEXT,
    byte_size INTEGER NOT NULL DEFAULT 0 CHECK (byte_size >= 0),
    media_type TEXT,
    recompute_cost_microdollars INTEGER NOT NULL DEFAULT 0 CHECK (recompute_cost_microdollars >= 0),
    compute_duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (compute_duration_ms >= 0),
    created_ts INTEGER NOT NULL,
    last_accessed_ts INTEGER NOT NULL,
    expires_at_ts INTEGER,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    failure_reason TEXT,
    UNIQUE (tenant_id, cache_key)
);

CREATE INDEX IF NOT EXISTS idx_render_cache_evict
    ON render_cache_entries (tenant_id, status, last_accessed_ts ASC, recompute_cost_microdollars ASC);

CREATE TABLE IF NOT EXISTS render_cas_blobs (
    tenant_id TEXT NOT NULL,
    blob_sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
    ref_count INTEGER NOT NULL CHECK (ref_count >= 0),
    rel_path TEXT NOT NULL,
    PRIMARY KEY (tenant_id, blob_sha256)
);

CREATE TABLE IF NOT EXISTS render_cache_pins (
    tenant_id TEXT NOT NULL,
    entry_id TEXT NOT NULL
        REFERENCES render_cache_entries(entry_id) ON DELETE CASCADE,
    job_id TEXT NOT NULL,
    PRIMARY KEY (tenant_id, entry_id, job_id)
);

CREATE TABLE IF NOT EXISTS render_cache_tenant_stats (
    tenant_id TEXT PRIMARY KEY,
    hit_count INTEGER NOT NULL DEFAULT 0,
    miss_claim_count INTEGER NOT NULL DEFAULT 0,
    coalesced_inflight_count INTEGER NOT NULL DEFAULT 0,
    stale_lease_takeover_count INTEGER NOT NULL DEFAULT 0,
    corrupted_invalidated_count INTEGER NOT NULL DEFAULT 0,
    evicted_count INTEGER NOT NULL DEFAULT 0,
    saved_cost_microdollars INTEGER NOT NULL DEFAULT 0,
    saved_compute_ms INTEGER NOT NULL DEFAULT 0
);
"""


class RenderStageCacheStore:
    """Tenant-isolated SQLite WAL + CAS render-stage deduplicator and stampede coalescer."""

    def __init__(
        self,
        db_path: Path | str,
        cas_root: Path | str,
        signing_material: bytes | str | None = None,
        *,
        signing_secret: bytes | str | None = None,
    ) -> None:
        self._db_path = _validate_safe_sqlite_path(db_path)
        self._cas_root = _validate_safe_cas_root(cas_root)
        self._key_bytes = _normalize_signing_bytes(signing_material, signing_secret)
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def __repr__(self) -> str:
        return (
            f"RenderStageCacheStore(db_path={str(self._db_path)!r}, "
            f"cas_root={str(self._cas_root)!r}, signing_key={_REDACTED_REPR})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink():
            raise RenderCacheValidationError(f"Refusing symlinked SQLite path: {self._db_path}")
        if self._cas_root.is_symlink():
            raise RenderCacheValidationError(f"Refusing symlinked CAS root: {self._cas_root}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @contextlib.contextmanager
    def _immediate_tx(self, conn: sqlite3.Connection) -> Iterator[None]:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def inspect_pragmas(self) -> dict[str, int | str]:
        """Inspect live per-connection SQLite WAL, busy_timeout, and foreign_keys pragmas."""
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        finally:
            conn.close()
        return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}

    def _ensure_stats_row(self, conn: sqlite3.Connection, tenant_id: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO render_cache_tenant_stats (tenant_id) VALUES (?)",
            (tenant_id,),
        )

    def _tenant_blob_path(self, tenant_id: str, blob_sha256: str) -> tuple[Path, str]:
        tenant_ns = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:16]
        shard = blob_sha256[:2]
        rel = f"{tenant_ns}/{shard}/{blob_sha256}.blob"
        full = self._cas_root / tenant_ns / shard / f"{blob_sha256}.blob"
        return full, rel

    def _read_and_verify_blob(
        self,
        *,
        tenant_id: str,
        blob_sha256: str,
        expected_size: int,
        verify_hash: bool = True,
    ) -> bytes | None:
        blob_path, _ = self._tenant_blob_path(tenant_id, blob_sha256)
        try:
            _assert_no_symlink_components(blob_path)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(blob_path), flags)
        except (OSError, RenderCacheValidationError):
            return None

        try:
            st = os.fstat(fd)
            if st.st_size != expected_size:
                return None
            chunks: list[bytes] = []
            remaining = expected_size
            while remaining > 0:
                piece = os.read(fd, min(65536, remaining))
                if not piece:
                    return None
                chunks.append(piece)
                remaining -= len(piece)
            extra = os.read(fd, 1)
            if extra:
                return None
            raw = b"".join(chunks)
        finally:
            os.close(fd)

        if verify_hash and hashlib.sha256(raw).hexdigest() != blob_sha256:
            return None
        return raw

    def _write_blob_atomic(self, *, tenant_id: str, blob_sha256: str, data: bytes) -> str:
        blob_path, rel_path = self._tenant_blob_path(tenant_id, blob_sha256)
        parent = blob_path.parent
        _assert_no_symlink_components(parent)
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _assert_no_symlink_components(blob_path)

        tmp_name = f".tmp_{blob_sha256}_{uuid.uuid4().hex}"
        tmp_path = parent / tmp_name
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_path), open_flags, 0o600)
        try:
            view = memoryview(data)
            written = 0
            while written < len(data):
                written += os.write(fd, view[written:])
            os.fsync(fd)
            os.fchmod(fd, 0o644)
        except Exception:
            os.close(fd)
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        else:
            os.close(fd)

        os.replace(str(tmp_path), str(blob_path))
        return rel_path

    def _decrement_cas_ref(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        blob_sha256: str | None,
    ) -> bool:
        """Decrement CAS blob refcount and unlink physical file only when refcount reaches 0."""
        if blob_sha256 is None:
            return False
        row = conn.execute(
            """
            SELECT ref_count FROM render_cas_blobs
            WHERE tenant_id = ? AND blob_sha256 = ?
            """,
            (tenant_id, blob_sha256),
        ).fetchone()
        if row is None:
            return False
        cur_refs = int(row["ref_count"])
        if cur_refs > 1:
            conn.execute(
                """
                UPDATE render_cas_blobs
                SET ref_count = ref_count - 1
                WHERE tenant_id = ? AND blob_sha256 = ?
                """,
                (tenant_id, blob_sha256),
            )
            return False

        conn.execute(
            "DELETE FROM render_cas_blobs WHERE tenant_id = ? AND blob_sha256 = ?",
            (tenant_id, blob_sha256),
        )
        blob_path, _ = self._tenant_blob_path(tenant_id, blob_sha256)
        if not blob_path.is_symlink():
            with contextlib.suppress(OSError):
                blob_path.unlink()
        return True

    def _quarantine_corrupted_blob(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        blob_sha256: str,
    ) -> None:
        conn.execute(
            """
            UPDATE render_cache_entries
            SET status = 'corrupted_invalidated',
                artifact_sha256 = NULL,
                byte_size = 0
            WHERE tenant_id = ? AND artifact_sha256 = ?
            """,
            (tenant_id, blob_sha256),
        )
        conn.execute(
            "DELETE FROM render_cas_blobs WHERE tenant_id = ? AND blob_sha256 = ?",
            (tenant_id, blob_sha256),
        )
        blob_path, _ = self._tenant_blob_path(tenant_id, blob_sha256)
        if not blob_path.is_symlink():
            with contextlib.suppress(OSError):
                blob_path.unlink()
        self._ensure_stats_row(conn, tenant_id)
        conn.execute(
            """
            UPDATE render_cache_tenant_stats
            SET corrupted_invalidated_count = corrupted_invalidated_count + 1
            WHERE tenant_id = ?
            """,
            (tenant_id,),
        )

    def lookup_or_claim_inflight(
        self,
        *,
        tenant_id: str,
        cache_key: str,
        stage_kind: str,
        now_ts: int,
        lease_ttl_s: int = 120,
        pin_job_id: str | None = None,
    ) -> SingleflightLookupResult:
        """Singleflight lookup: return ``cache_hit``, ``await_inflight``, or fenced ``claim_compute``."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_key = _validate_sha256_hex(str(cache_key), field_name="cache_key")
        clean_stage = _nfc_clean_identifier(stage_kind, field_name="stage_kind")
        strict_now = _require_nonneg_int(now_ts, field_name="now_ts", min_value=0)
        strict_lease = _require_nonneg_int(lease_ttl_s, field_name="lease_ttl_s", min_value=1)
        clean_pin = _nfc_clean_identifier(pin_job_id, field_name="pin_job_id") if pin_job_id is not None else None

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                self._ensure_stats_row(conn, clean_tenant)
                row = conn.execute(
                    """
                    SELECT * FROM render_cache_entries
                    WHERE tenant_id = ? AND cache_key = ?
                    """,
                    (clean_tenant, clean_key),
                ).fetchone()

                if row is not None and str(row["status"]) == "ready":
                    exp_ts = row["expires_at_ts"]
                    blob_hash = str(row["artifact_sha256"]) if row["artifact_sha256"] else None
                    b_size = int(row["byte_size"])

                    if exp_ts is not None and strict_now >= int(exp_ts):
                        self._decrement_cas_ref(conn, tenant_id=clean_tenant, blob_sha256=blob_hash)
                    elif blob_hash is not None:
                        verified_bytes = self._read_and_verify_blob(
                            tenant_id=clean_tenant,
                            blob_sha256=blob_hash,
                            expected_size=b_size,
                            verify_hash=True,
                        )
                        if verified_bytes is None:
                            self._quarantine_corrupted_blob(
                                conn,
                                tenant_id=clean_tenant,
                                blob_sha256=blob_hash,
                            )
                        else:
                            entry_id = str(row["entry_id"])
                            saved_cost = int(row["recompute_cost_microdollars"])
                            saved_ms = int(row["compute_duration_ms"])
                            conn.execute(
                                """
                                UPDATE render_cache_entries
                                SET hit_count = hit_count + 1,
                                    last_accessed_ts = ?
                                WHERE entry_id = ? AND tenant_id = ?
                                """,
                                (strict_now, entry_id, clean_tenant),
                            )
                            conn.execute(
                                """
                                UPDATE render_cache_tenant_stats
                                SET hit_count = hit_count + 1,
                                    saved_cost_microdollars = saved_cost_microdollars + ?,
                                    saved_compute_ms = saved_compute_ms + ?
                                WHERE tenant_id = ?
                                """,
                                (saved_cost, saved_ms, clean_tenant),
                            )
                            if clean_pin is not None:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                                    VALUES (?, ?, ?)
                                    """,
                                    (clean_tenant, entry_id, clean_pin),
                                )
                            return SingleflightLookupResult(
                                decision="cache_hit",
                                entry_id=entry_id,
                                cache_key=clean_key,
                                artifact_sha256=blob_hash,
                                byte_size=b_size,
                                media_type=(str(row["media_type"]) if row["media_type"] is not None else None),
                                saved_cost_microdollars=saved_cost,
                                saved_compute_ms=saved_ms,
                            )

                if row is not None and str(row["status"]) == "inflight":
                    lease_exp = int(row["lease_expires_at_ts"]) if row["lease_expires_at_ts"] is not None else 0
                    entry_id = str(row["entry_id"])
                    if strict_now < lease_exp:
                        conn.execute(
                            """
                            UPDATE render_cache_tenant_stats
                            SET coalesced_inflight_count = coalesced_inflight_count + 1
                            WHERE tenant_id = ?
                            """,
                            (clean_tenant,),
                        )
                        if clean_pin is not None:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                                VALUES (?, ?, ?)
                                """,
                                (clean_tenant, entry_id, clean_pin),
                            )
                        return SingleflightLookupResult(
                            decision="await_inflight",
                            entry_id=entry_id,
                            cache_key=clean_key,
                            lease_expires_at_ts=lease_exp,
                        )

                    # Stale lease takeover for crashed worker
                    issued_lease = f"lease_{uuid.uuid4().hex}"
                    new_exp = strict_now + strict_lease
                    conn.execute(
                        """
                        UPDATE render_cache_entries
                        SET lease_token = ?,
                            lease_expires_at_ts = ?,
                            lease_epoch = lease_epoch + 1,
                            last_accessed_ts = ?
                        WHERE entry_id = ? AND tenant_id = ?
                        """,
                        (issued_lease, new_exp, strict_now, entry_id, clean_tenant),
                    )
                    conn.execute(
                        """
                        UPDATE render_cache_tenant_stats
                        SET stale_lease_takeover_count = stale_lease_takeover_count + 1,
                            miss_claim_count = miss_claim_count + 1
                        WHERE tenant_id = ?
                        """,
                        (clean_tenant,),
                    )
                    if clean_pin is not None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                            VALUES (?, ?, ?)
                            """,
                            (clean_tenant, entry_id, clean_pin),
                        )
                    return SingleflightLookupResult(
                        decision="claim_compute",
                        entry_id=entry_id,
                        cache_key=clean_key,
                        lease_token=issued_lease,
                        lease_expires_at_ts=new_exp,
                    )

                issued_lease = f"lease_{uuid.uuid4().hex}"
                new_exp = strict_now + strict_lease
                if row is None:
                    entry_id = f"rcent_{uuid.uuid4().hex}"
                    conn.execute(
                        """
                        INSERT INTO render_cache_entries (
                            entry_id, tenant_id, cache_key, stage_kind, status,
                            lease_token, lease_expires_at_ts, lease_epoch,
                            created_ts, last_accessed_ts
                        ) VALUES (?, ?, ?, ?, 'inflight', ?, ?, 1, ?, ?)
                        """,
                        (
                            entry_id,
                            clean_tenant,
                            clean_key,
                            clean_stage,
                            issued_lease,
                            new_exp,
                            strict_now,
                            strict_now,
                        ),
                    )
                else:
                    entry_id = str(row["entry_id"])
                    conn.execute(
                        """
                        UPDATE render_cache_entries
                        SET status = 'inflight',
                            lease_token = ?,
                            lease_expires_at_ts = ?,
                            lease_epoch = lease_epoch + 1,
                            artifact_sha256 = NULL,
                            byte_size = 0,
                            expires_at_ts = NULL,
                            failure_reason = NULL,
                            last_accessed_ts = ?
                        WHERE entry_id = ? AND tenant_id = ?
                        """,
                        (issued_lease, new_exp, strict_now, entry_id, clean_tenant),
                    )

                conn.execute(
                    """
                    UPDATE render_cache_tenant_stats
                    SET miss_claim_count = miss_claim_count + 1
                    WHERE tenant_id = ?
                    """,
                    (clean_tenant,),
                )
                if clean_pin is not None:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                        VALUES (?, ?, ?)
                        """,
                        (clean_tenant, entry_id, clean_pin),
                    )
                return SingleflightLookupResult(
                    decision="claim_compute",
                    entry_id=entry_id,
                    cache_key=clean_key,
                    lease_token=issued_lease,
                    lease_expires_at_ts=new_exp,
                )
        finally:
            conn.close()

    def complete_inflight_render(
        self,
        *,
        tenant_id: str,
        entry_id: str,
        lease_token: str,
        artifact_bytes: bytes,
        media_type: str,
        recompute_cost_microdollars: int,
        compute_duration_ms: int,
        ttl_s: int,
        now_ts: int,
        pin_job_id: str | None = None,
    ) -> CacheEntryRecord:
        """Commit rendered artifact bytes into tenant CAS using fenced ``lease_token``."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")
        clean_lease = _nfc_nonempty_str(lease_token, field_name="lease_token", max_len=128)
        clean_media = _nfc_nonempty_str(media_type, field_name="media_type", max_len=128)
        strict_cost = _require_nonneg_int(
            recompute_cost_microdollars,
            field_name="recompute_cost_microdollars",
        )
        strict_ms = _require_nonneg_int(compute_duration_ms, field_name="compute_duration_ms")
        strict_ttl = _require_nonneg_int(ttl_s, field_name="ttl_s", min_value=1)
        strict_now = _require_nonneg_int(now_ts, field_name="now_ts")
        clean_pin = _nfc_clean_identifier(pin_job_id, field_name="pin_job_id") if pin_job_id is not None else None

        if isinstance(artifact_bytes, str) or not isinstance(artifact_bytes, (bytes, bytearray, memoryview)):
            raise RenderCacheValidationError("artifact_bytes must be raw bytes")
        raw_data = bytes(artifact_bytes)
        blob_sha256 = hashlib.sha256(raw_data).hexdigest()
        byte_size = len(raw_data)

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                row = conn.execute(
                    """
                    SELECT * FROM render_cache_entries
                    WHERE entry_id = ? AND tenant_id = ?
                    """,
                    (clean_entry, clean_tenant),
                ).fetchone()
                if row is None:
                    raise RenderCacheNotFoundError(f"Cache entry '{clean_entry}' not found")

                active_lease = str(row["lease_token"]) if row["lease_token"] is not None else ""
                if str(row["status"]) != "inflight" or not hmac.compare_digest(active_lease, clean_lease):
                    raise RenderCacheConflictError(f"Superseded or invalid lease_token for entry '{clean_entry}'")

                existing_blob = conn.execute(
                    """
                    SELECT ref_count, byte_size FROM render_cas_blobs
                    WHERE tenant_id = ? AND blob_sha256 = ?
                    """,
                    (clean_tenant, blob_sha256),
                ).fetchone()

                blob_intact = (
                    existing_blob is not None
                    and self._read_and_verify_blob(
                        tenant_id=clean_tenant,
                        blob_sha256=blob_sha256,
                        expected_size=byte_size,
                        verify_hash=True,
                    )
                    is not None
                )
                if blob_intact:
                    conn.execute(
                        """
                        UPDATE render_cas_blobs
                        SET ref_count = ref_count + 1
                        WHERE tenant_id = ? AND blob_sha256 = ?
                        """,
                        (clean_tenant, blob_sha256),
                    )
                else:
                    rel_path = self._write_blob_atomic(
                        tenant_id=clean_tenant,
                        blob_sha256=blob_sha256,
                        data=raw_data,
                    )
                    if existing_blob is None:
                        conn.execute(
                            """
                            INSERT INTO render_cas_blobs (
                                tenant_id, blob_sha256, byte_size, ref_count, rel_path
                            ) VALUES (?, ?, ?, 1, ?)
                            """,
                            (clean_tenant, blob_sha256, byte_size, rel_path),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE render_cas_blobs
                            SET byte_size = ?, ref_count = ref_count + 1, rel_path = ?
                            WHERE tenant_id = ? AND blob_sha256 = ?
                            """,
                            (byte_size, rel_path, clean_tenant, blob_sha256),
                        )

                expires_at = strict_now + strict_ttl
                conn.execute(
                    """
                    UPDATE render_cache_entries
                    SET status = 'ready',
                        lease_token = NULL,
                        lease_expires_at_ts = NULL,
                        artifact_sha256 = ?,
                        byte_size = ?,
                        media_type = ?,
                        recompute_cost_microdollars = ?,
                        compute_duration_ms = ?,
                        last_accessed_ts = ?,
                        expires_at_ts = ?,
                        failure_reason = NULL
                    WHERE entry_id = ? AND tenant_id = ?
                    """,
                    (
                        blob_sha256,
                        byte_size,
                        clean_media,
                        strict_cost,
                        strict_ms,
                        strict_now,
                        expires_at,
                        clean_entry,
                        clean_tenant,
                    ),
                )
                if clean_pin is not None:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                        VALUES (?, ?, ?)
                        """,
                        (clean_tenant, clean_entry, clean_pin),
                    )
                updated = conn.execute(
                    "SELECT * FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                    (clean_entry, clean_tenant),
                ).fetchone()
                assert updated is not None
                return self._row_to_entry(updated)
        finally:
            conn.close()

    def fail_inflight_render(
        self,
        *,
        tenant_id: str,
        entry_id: str,
        lease_token: str,
        reason: str,
        now_ts: int,
    ) -> CacheEntryRecord:
        """Release an in-flight singleflight slot on render error so callers can retry."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")
        clean_lease = _nfc_nonempty_str(lease_token, field_name="lease_token", max_len=128)
        clean_reason = _nfc_nonempty_str(reason, field_name="reason", max_len=300)
        strict_now = _require_nonneg_int(now_ts, field_name="now_ts")

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                row = conn.execute(
                    "SELECT * FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                    (clean_entry, clean_tenant),
                ).fetchone()
                if row is None:
                    raise RenderCacheNotFoundError(f"Cache entry '{clean_entry}' not found")
                active_lease = str(row["lease_token"]) if row["lease_token"] is not None else ""
                if str(row["status"]) != "inflight" or not hmac.compare_digest(active_lease, clean_lease):
                    raise RenderCacheConflictError(f"Superseded or invalid lease_token for entry '{clean_entry}'")
                conn.execute(
                    """
                    UPDATE render_cache_entries
                    SET status = 'failed',
                        lease_token = NULL,
                        lease_expires_at_ts = NULL,
                        failure_reason = ?,
                        last_accessed_ts = ?
                    WHERE entry_id = ? AND tenant_id = ?
                    """,
                    (clean_reason, strict_now, clean_entry, clean_tenant),
                )
                updated = conn.execute(
                    "SELECT * FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                    (clean_entry, clean_tenant),
                ).fetchone()
                assert updated is not None
                return self._row_to_entry(updated)
        finally:
            conn.close()

    def get_entry(self, *, tenant_id: str, entry_id: str) -> CacheEntryRecord:
        """Fetch tenant-scoped cache entry metadata (`404` on missing or cross-tenant)."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                (clean_entry, clean_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise RenderCacheNotFoundError(f"Cache entry '{clean_entry}' not found")
        return self._row_to_entry(row)

    def read_cached_artifact(
        self,
        *,
        tenant_id: str,
        entry_id: str,
        verify_on_read: bool = True,
        now_ts: int | None = None,
    ) -> ArtifactReadResult:
        """Read cached artifact (`404` cross-tenant; quarantines corrupted blobs as `cache_miss`)."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                row = conn.execute(
                    "SELECT * FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                    (clean_entry, clean_tenant),
                ).fetchone()
                if row is None:
                    raise RenderCacheNotFoundError(f"Cache entry '{clean_entry}' not found")

                status = str(row["status"])
                if status != "ready" or row["artifact_sha256"] is None:
                    return ArtifactReadResult(
                        status="cache_miss",
                        entry_id=clean_entry,
                        reason=status,
                    )

                exp_ts = row["expires_at_ts"]
                if now_ts is not None and exp_ts is not None and now_ts >= int(exp_ts):
                    return ArtifactReadResult(
                        status="cache_miss",
                        entry_id=clean_entry,
                        reason="expired",
                    )

                blob_hash = str(row["artifact_sha256"])
                expected_size = int(row["byte_size"])
                raw = self._read_and_verify_blob(
                    tenant_id=clean_tenant,
                    blob_sha256=blob_hash,
                    expected_size=expected_size,
                    verify_hash=verify_on_read,
                )
                if raw is None:
                    self._quarantine_corrupted_blob(
                        conn,
                        tenant_id=clean_tenant,
                        blob_sha256=blob_hash,
                    )
                    return ArtifactReadResult(
                        status="cache_miss",
                        entry_id=clean_entry,
                        reason="corrupted_invalidated",
                    )

                if now_ts is not None:
                    conn.execute(
                        """
                        UPDATE render_cache_entries
                        SET last_accessed_ts = ?
                        WHERE entry_id = ? AND tenant_id = ?
                        """,
                        (now_ts, clean_entry, clean_tenant),
                    )
                return ArtifactReadResult(
                    status="cache_hit",
                    entry_id=clean_entry,
                    data=raw,
                    artifact_sha256=blob_hash,
                    byte_size=expected_size,
                    media_type=str(row["media_type"]) if row["media_type"] is not None else None,
                )
        finally:
            conn.close()

    def pin_entry_for_job(self, *, tenant_id: str, entry_id: str, job_id: str) -> None:
        """Pin ``entry_id`` so byte-budget eviction preserves active pipeline dependencies."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")
        clean_job = _nfc_clean_identifier(job_id, field_name="job_id")
        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                exists = conn.execute(
                    "SELECT 1 FROM render_cache_entries WHERE entry_id = ? AND tenant_id = ?",
                    (clean_entry, clean_tenant),
                ).fetchone()
                if exists is None:
                    raise RenderCacheNotFoundError(f"Cache entry '{clean_entry}' not found")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO render_cache_pins (tenant_id, entry_id, job_id)
                    VALUES (?, ?, ?)
                    """,
                    (clean_tenant, clean_entry, clean_job),
                )
        finally:
            conn.close()

    def unpin_entry_for_job(self, *, tenant_id: str, entry_id: str, job_id: str) -> None:
        """Release a job pin on ``entry_id``."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        clean_entry = _nfc_clean_identifier(entry_id, field_name="entry_id")
        clean_job = _nfc_clean_identifier(job_id, field_name="job_id")
        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                conn.execute(
                    """
                    DELETE FROM render_cache_pins
                    WHERE tenant_id = ? AND entry_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_entry, clean_job),
                )
        finally:
            conn.close()

    def _current_tenant_cas_bytes(self, conn: sqlite3.Connection, tenant_id: str) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(byte_size), 0) AS total_bytes
            FROM render_cas_blobs
            WHERE tenant_id = ? AND ref_count > 0
            """,
            (tenant_id,),
        ).fetchone()
        return int(row["total_bytes"]) if row is not None else 0

    def evict_to_byte_budget(
        self,
        *,
        tenant_id: str,
        max_bytes: int,
        now_ts: int,
        pinned_job_ids: Sequence[str] = (),
    ) -> EvictionSummary:
        """Evict expired TTL entries first, then unpinned weighted LRU entries to ``max_bytes``."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        strict_budget = _require_nonneg_int(max_bytes, field_name="max_bytes", min_value=0)
        strict_now = _require_nonneg_int(now_ts, field_name="now_ts", min_value=0)
        extra_jobs = {_nfc_clean_identifier(jid, field_name="pinned_job_ids") for jid in pinned_job_ids}

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                self._ensure_stats_row(conn, clean_tenant)
                bytes_before = self._current_tenant_cas_bytes(conn, clean_tenant)

                pin_rows = conn.execute(
                    "SELECT entry_id, job_id FROM render_cache_pins WHERE tenant_id = ?",
                    (clean_tenant,),
                ).fetchall()
                pinned_entries: set[str] = set()
                for pr in pin_rows:
                    pinned_entries.add(str(pr["entry_id"]))
                for jid in extra_jobs:
                    pinned_entries.add(jid)

                ready_rows = conn.execute(
                    """
                    SELECT entry_id, artifact_sha256, expires_at_ts, last_accessed_ts,
                           recompute_cost_microdollars
                    FROM render_cache_entries
                    WHERE tenant_id = ? AND status = 'ready'
                    ORDER BY last_accessed_ts ASC, recompute_cost_microdollars ASC, entry_id ASC
                    """,
                    (clean_tenant,),
                ).fetchall()

                evicted_ids: list[str] = []
                expired_count = 0
                lru_count = 0
                unlinked_blobs = 0
                pinned_preserved = 0

                # Phase 1: Evict all unpinned expired TTL entries
                remaining_candidates: list[sqlite3.Row] = []
                for r in ready_rows:
                    eid = str(r["entry_id"])
                    if eid in pinned_entries:
                        pinned_preserved += 1
                        continue
                    exp_ts = r["expires_at_ts"]
                    if exp_ts is not None and int(exp_ts) <= strict_now:
                        blob_h = str(r["artifact_sha256"]) if r["artifact_sha256"] else None
                        if self._decrement_cas_ref(conn, tenant_id=clean_tenant, blob_sha256=blob_h):
                            unlinked_blobs += 1
                        conn.execute(
                            """
                            UPDATE render_cache_entries
                            SET status = 'evicted', artifact_sha256 = NULL, byte_size = 0
                            WHERE entry_id = ? AND tenant_id = ?
                            """,
                            (eid, clean_tenant),
                        )
                        evicted_ids.append(eid)
                        expired_count += 1
                    else:
                        remaining_candidates.append(r)

                # Phase 2: Evict unpinned entries by (last_accessed_ts ASC, recompute_cost_microdollars ASC)
                cur_bytes = self._current_tenant_cas_bytes(conn, clean_tenant)
                for r in remaining_candidates:
                    if cur_bytes <= strict_budget:
                        break
                    eid = str(r["entry_id"])
                    blob_h = str(r["artifact_sha256"]) if r["artifact_sha256"] else None
                    if self._decrement_cas_ref(conn, tenant_id=clean_tenant, blob_sha256=blob_h):
                        unlinked_blobs += 1
                    conn.execute(
                        """
                        UPDATE render_cache_entries
                        SET status = 'evicted', artifact_sha256 = NULL, byte_size = 0
                        WHERE entry_id = ? AND tenant_id = ?
                        """,
                        (eid, clean_tenant),
                    )
                    evicted_ids.append(eid)
                    lru_count += 1
                    cur_bytes = self._current_tenant_cas_bytes(conn, clean_tenant)

                if evicted_ids:
                    conn.execute(
                        """
                        UPDATE render_cache_tenant_stats
                        SET evicted_count = evicted_count + ?
                        WHERE tenant_id = ?
                        """,
                        (len(evicted_ids), clean_tenant),
                    )

                bytes_after = self._current_tenant_cas_bytes(conn, clean_tenant)
                return EvictionSummary(
                    tenant_id=clean_tenant,
                    bytes_before=bytes_before,
                    bytes_after=bytes_after,
                    expired_evicted_count=expired_count,
                    lru_evicted_count=lru_count,
                    evicted_entry_ids=tuple(evicted_ids),
                    unlinked_blob_count=unlinked_blobs,
                    pinned_preserved_count=pinned_preserved,
                )
        finally:
            conn.close()

    def generate_savings_report(
        self,
        *,
        tenant_id: str,
        generated_at_utc: str | None = None,
    ) -> CacheSavingsReport:
        """Build an HMAC-SHA256 signed ``CacheSavingsReport`` for ``tenant_id``."""
        clean_tenant = _nfc_clean_identifier(tenant_id, field_name="tenant_id")
        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                self._ensure_stats_row(conn, clean_tenant)
                stats = conn.execute(
                    "SELECT * FROM render_cache_tenant_stats WHERE tenant_id = ?",
                    (clean_tenant,),
                ).fetchone()
                assert stats is not None
                ready_cnt_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM render_cache_entries
                    WHERE tenant_id = ? AND status = 'ready'
                    """,
                    (clean_tenant,),
                ).fetchone()
                ready_cnt = int(ready_cnt_row["cnt"]) if ready_cnt_row is not None else 0
                cas_bytes = self._current_tenant_cas_bytes(conn, clean_tenant)
        finally:
            conn.close()

        ts_utc = generated_at_utc or datetime.now(UTC).isoformat()
        unsigned = CacheSavingsReport(
            report_id=f"csrpt_{uuid.uuid4().hex}",
            tenant_id=clean_tenant,
            generated_at_utc=ts_utc,
            hit_count=int(stats["hit_count"]),
            miss_claim_count=int(stats["miss_claim_count"]),
            coalesced_inflight_count=int(stats["coalesced_inflight_count"]),
            stale_lease_takeover_count=int(stats["stale_lease_takeover_count"]),
            corrupted_invalidated_count=int(stats["corrupted_invalidated_count"]),
            evicted_count=int(stats["evicted_count"]),
            saved_cost_microdollars=int(stats["saved_cost_microdollars"]),
            saved_compute_ms=int(stats["saved_compute_ms"]),
            active_ready_entries=ready_cnt,
            physical_cas_bytes=cas_bytes,
            signature_hex="0" * 64,
        )
        sig = hmac.new(
            self._key_bytes,
            unsigned.canonical_signing_bytes(),
            hashlib.sha256,
        ).hexdigest()
        return unsigned.model_copy(update={"signature_hex": sig})

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> CacheEntryRecord:
        return CacheEntryRecord(
            entry_id=str(row["entry_id"]),
            tenant_id=str(row["tenant_id"]),
            cache_key=str(row["cache_key"]),
            stage_kind=str(row["stage_kind"]),
            status=row["status"],
            artifact_sha256=(str(row["artifact_sha256"]) if row["artifact_sha256"] is not None else None),
            byte_size=int(row["byte_size"]),
            media_type=str(row["media_type"]) if row["media_type"] is not None else None,
            recompute_cost_microdollars=int(row["recompute_cost_microdollars"]),
            compute_duration_ms=int(row["compute_duration_ms"]),
            created_ts=int(row["created_ts"]),
            last_accessed_ts=int(row["last_accessed_ts"]),
            expires_at_ts=(int(row["expires_at_ts"]) if row["expires_at_ts"] is not None else None),
            hit_count=int(row["hit_count"]),
            lease_epoch=int(row["lease_epoch"]),
        )


def lookup_or_claim_inflight(
    store: RenderStageCacheStore,
    *,
    tenant_id: str,
    cache_key: str,
    stage_kind: str,
    now_ts: int,
    lease_ttl_s: int = 120,
    pin_job_id: str | None = None,
) -> SingleflightLookupResult:
    """Module-level entrypoint for ``RenderStageCacheStore.lookup_or_claim_inflight``."""
    return store.lookup_or_claim_inflight(
        tenant_id=tenant_id,
        cache_key=cache_key,
        stage_kind=stage_kind,
        now_ts=now_ts,
        lease_ttl_s=lease_ttl_s,
        pin_job_id=pin_job_id,
    )


def complete_inflight_render(
    store: RenderStageCacheStore,
    *,
    tenant_id: str,
    entry_id: str,
    lease_token: str,
    artifact_bytes: bytes,
    media_type: str,
    recompute_cost_microdollars: int,
    compute_duration_ms: int,
    ttl_s: int,
    now_ts: int,
    pin_job_id: str | None = None,
) -> CacheEntryRecord:
    """Module-level entrypoint for ``RenderStageCacheStore.complete_inflight_render``."""
    return store.complete_inflight_render(
        tenant_id=tenant_id,
        entry_id=entry_id,
        lease_token=lease_token,
        artifact_bytes=artifact_bytes,
        media_type=media_type,
        recompute_cost_microdollars=recompute_cost_microdollars,
        compute_duration_ms=compute_duration_ms,
        ttl_s=ttl_s,
        now_ts=now_ts,
        pin_job_id=pin_job_id,
    )


def fail_inflight_render(
    store: RenderStageCacheStore,
    *,
    tenant_id: str,
    entry_id: str,
    lease_token: str,
    reason: str,
    now_ts: int,
) -> CacheEntryRecord:
    """Module-level entrypoint for ``RenderStageCacheStore.fail_inflight_render``."""
    return store.fail_inflight_render(
        tenant_id=tenant_id,
        entry_id=entry_id,
        lease_token=lease_token,
        reason=reason,
        now_ts=now_ts,
    )


def read_cached_artifact(
    store: RenderStageCacheStore,
    *,
    tenant_id: str,
    entry_id: str,
    verify_on_read: bool = True,
    now_ts: int | None = None,
) -> ArtifactReadResult:
    """Module-level entrypoint for ``RenderStageCacheStore.read_cached_artifact``."""
    return store.read_cached_artifact(
        tenant_id=tenant_id,
        entry_id=entry_id,
        verify_on_read=verify_on_read,
        now_ts=now_ts,
    )


def evict_to_byte_budget(
    store: RenderStageCacheStore,
    *,
    tenant_id: str,
    max_bytes: int,
    now_ts: int,
    pinned_job_ids: Sequence[str] = (),
) -> EvictionSummary:
    """Module-level entrypoint for ``RenderStageCacheStore.evict_to_byte_budget``."""
    return store.evict_to_byte_budget(
        tenant_id=tenant_id,
        max_bytes=max_bytes,
        now_ts=now_ts,
        pinned_job_ids=pinned_job_ids,
    )


__all__ = [
    "ArtifactReadResult",
    "CacheEntryRecord",
    "CacheEntryStatus",
    "CacheSavingsReport",
    "EvictionSummary",
    "RenderCacheConflictError",
    "RenderCacheError",
    "RenderCacheNotFoundError",
    "RenderCacheValidationError",
    "RenderStageCacheStore",
    "SingleflightDecision",
    "SingleflightLookupResult",
    "StageCacheKey",
    "complete_inflight_render",
    "compute_stage_cache_key",
    "evict_to_byte_budget",
    "fail_inflight_render",
    "lookup_or_claim_inflight",
    "read_cached_artifact",
    "verify_cache_savings_report",
]
