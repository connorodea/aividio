"""Pre-exec worker SIGKILL/OOM crash-loop detector, poison-pill quarantine, and fenced DLQ replay.

Protects Celery/Modal acks_late media workers from infinite death spirals caused by malformed
containers, decompression bombs, or OOM SIGKILL (-9/137) and SIGSEGV (-11/139) crashes before
Python exception handlers can run, while distinguishing fleet-wide transient brownouts from
isolated deterministic poison payloads and scrubbing all credentials from DLQ snapshots.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
import urllib.parse
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

JobQuarantineStatus = Literal[
    "IN_FLIGHT",
    "COMPLETED",
    "CRASH_RETRYABLE",
    "QUARANTINED_CRASH_LOOP",
    "QUARANTINED_POISON",
    "REPLAY_IN_PROGRESS",
    "THROTTLED_QUOTA_EXCEEDED",
]
DispositionKind = Literal["RETRY_WITH_BACKOFF", "QUARANTINE_IMMEDIATELY"]
AuditEventKind = Literal[
    "QUARANTINED_CRASH_LOOP",
    "QUARANTINED_POISON",
    "OPERATOR_REPLAY_GRANTED",
]

FATAL_SIGNAL_EXIT_CODES: frozenset[int] = frozenset({-9, 137, -11, 139, -6, 134})
TRANSIENT_INFRA_CODES: frozenset[str] = frozenset({"redis_timeout", "upstream_503", "db_conn_reset", "spot_preemption"})
IMMEDIATE_POISON_CODES: frozenset[str] = frozenset({"invalid_media_container", "decompression_bomb"})
CRASH_POISON_CODES: frozenset[str] = frozenset(
    {"repeated_oom_sigkill", "sigkill_oom", "sigsegv_crash", "vanished_heartbeat"}
)

DEFAULT_MAX_HARD_CRASHES: int = 2
DEFAULT_HEARTBEAT_TIMEOUT_S: float = 45.0
DEFAULT_BROWNOUT_WINDOW_S: float = 60.0
BROWNOUT_CORRELATION_MIN_DISTINCT: int = 3
MIN_SIGNING_KEY_BYTES: int = 16
REDACTION_MARKER: str = "[REDACTED]"
URL_PARAM_REDACTED: str = "REDACTED"

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic|Token|Digest)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "api_key",
        "apikey",
        "x_api_key",
        "access_token",
        "refresh_token",
        "bearer_token",
        "client_secret",
        "password",
        "secret",
        "private_key",
        "webhook_secret",
        "sig",
        "signature",
        "token",
        "key",
        "x_amz_signature",
        "x_amz_security_token",
        "x_amz_credential",
    }
)
_SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
        "x-goog-credential",
        "sig",
        "signature",
        "token",
        "access_token",
        "key",
        "api_key",
        "apikey",
    }
)


class PoisonQuarantineError(Exception):
    """Base error for poison-pill quarantine and dead-letter replay."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class QuarantineValidationError(PoisonQuarantineError):
    """Raised when parameters, path safety, or HMAC audit receipts fail validation (422)."""

    status_code: int = 422


class QuarantineNotFoundError(PoisonQuarantineError):
    """Raised when a tenant-scoped quarantined job does not exist (404)."""

    status_code: int = 404


class QuarantineReplayConflictError(PoisonQuarantineError):
    """Raised on concurrent duplicate replays or stale replay_generation claims (409)."""

    status_code: int = 409


def _validate_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.match(value):
        raise QuarantineValidationError(f"Invalid {field_name}: must match safe identifier syntax")
    return value


def _require_strict_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QuarantineValidationError(f"{field_name} must be an integer")
    return value


def _require_finite_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuarantineValidationError(f"{field_name} must be numeric")
    as_float = float(value)
    if not math.isfinite(as_float):
        raise QuarantineValidationError(f"{field_name} must be finite")
    return as_float


def _normalize_signing_key(signing_key: bytes | str) -> bytes:
    if isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
    elif isinstance(signing_key, (bytes, bytearray, memoryview)):
        raw = bytes(signing_key)
    else:
        raise QuarantineValidationError("signing_key must be bytes or str")
    if len(raw) < MIN_SIGNING_KEY_BYTES:
        raise QuarantineValidationError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")
    return raw


def _assert_no_symlink_chain(path: Path, *, check_sqlite_sidecars: bool = False) -> Path:
    expanded = Path(os.path.abspath(os.fspath(path)))
    cursor = expanded
    visited: list[Path] = []
    while True:
        visited.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    for candidate in reversed(visited):
        if candidate.is_symlink():
            raise QuarantineValidationError(f"Symlink component rejected in path: {candidate}")

    if expanded.exists():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(os.fspath(expanded), flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EPERM, errno.EACCES):
                raise QuarantineValidationError(f"Refusing unsafe or symlink target: {expanded}") from exc
            raise QuarantineValidationError(f"Unable to open path safely: {expanded}") from exc
        else:
            os.close(fd)

    if check_sqlite_sidecars:
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{expanded}{suffix}")
            if sidecar.is_symlink():
                raise QuarantineValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")

    return expanded


def _scrub_string_value(text: str) -> str:
    scrubbed = _AUTH_SCHEME_RE.sub(rf"\1 {REDACTION_MARKER}", text)
    if scrubbed.startswith(("http://", "https://")):
        try:
            parts = urllib.parse.urlsplit(scrubbed)
        except ValueError:
            return scrubbed
        if parts.query:
            pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            sanitized_pairs = [
                (k, URL_PARAM_REDACTED if k.lower() in _SENSITIVE_QUERY_PARAMS else _scrub_string_value(v))
                for k, v in pairs
            ]
            new_query = urllib.parse.urlencode(sanitized_pairs)
            scrubbed = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    return scrubbed


def scrub_dlq_payload(value: object, *, _depth: int = 0) -> object:
    """Recursively scrub bearer headers, API keys, and presigned URL query signatures."""
    if _depth > 32:
        raise QuarantineValidationError("DLQ payload nesting exceeds max depth 32")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_string_value(value)
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for raw_k, raw_v in value.items():
            key_str = str(raw_k)
            norm_k = key_str.strip().lower().replace("-", "_")
            if norm_k in _SENSITIVE_FIELD_NAMES:
                out[key_str] = REDACTION_MARKER
            else:
                out[key_str] = scrub_dlq_payload(raw_v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub_dlq_payload(item, _depth=_depth + 1) for item in value]
    return _scrub_string_value(str(value))


def compute_payload_fingerprint(payload: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 fingerprint over credential-scrubbed structural payload."""
    if not isinstance(payload, Mapping):
        raise QuarantineValidationError("payload must be a mapping")
    sanitized = scrub_dlq_payload(payload)
    canonical = json.dumps(sanitized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class PatchedSafeLimits(BaseModel):
    """Operator-supplied resource guardrails attached to a fenced DLQ replay."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_memory_mb: int | None = Field(default=None, ge=128, le=65_536)
    downscale_max_px: int | None = Field(default=None, ge=128, le=7_680)


class FailureSignal(BaseModel):
    """Recent worker failure observation used to detect correlated fleet brownouts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    job_id: str
    payload_fingerprint_sha256: str
    failure_code: str
    occurred_ts: float

    @field_validator("tenant_id", "job_id")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        return _validate_identifier(value, "identifier")


class FailureDispositionResult(BaseModel):
    """Classification distinguishing transient fleet brownouts from deterministic poison inputs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    disposition: DispositionKind
    is_fleet_brownout: bool
    increment_hard_crash: bool
    recommended_backoff_s: float
    correlated_tenants_in_window: int
    reason: str


class QuarantineAuditReceipt(BaseModel):
    """HMAC-SHA256 tamper-evident receipt over quarantine and operator replay transitions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    event_kind: AuditEventKind
    tenant_id: str
    job_id: str
    payload_fingerprint_sha256: str
    status: JobQuarantineStatus
    hard_crash_count: int
    replay_generation: int
    operator_id: str | None = None
    key_id: str
    created_at_unix: int
    signature_hex: str


class PreExecClaimResult(BaseModel):
    """Result of synchronous BEGIN IMMEDIATE pre-exec WAL breadcrumb registration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed: bool
    tenant_id: str
    job_id: str
    payload_fingerprint_sha256: str
    worker_id: str
    lease_token: str
    status: JobQuarantineStatus
    hard_crash_count: int
    replay_generation: int
    started_ts: float
    heartbeat_ts: float


class CrashTransitionResult(BaseModel):
    """Outcome of recording a fatal worker exit or reaping a vanished worker lease."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    job_id: str
    payload_fingerprint_sha256: str
    worker_id: str
    status: JobQuarantineStatus
    hard_crash_count: int
    fingerprint_hard_crash_count: int
    receipt: QuarantineAuditReceipt | None = None


class QuarantinedJobInspection(BaseModel):
    """Secret-scrubbed dead-letter inspection record verified against its HMAC receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    job_id: str
    payload_fingerprint_sha256: str
    status: JobQuarantineStatus
    hard_crash_count: int
    last_exit_code: int | None
    replay_generation: int
    sanitized_payload: dict[str, object]
    patched_safe_limits: PatchedSafeLimits | None = None
    receipt: QuarantineAuditReceipt | None = None


class ReplayGrant(BaseModel):
    """Fenced operator authorization to replay a quarantined job with optional safe limits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    job_id: str
    operator_id: str
    reason: str
    replay_generation: int
    replay_fence_id: str
    patched_safe_limits: PatchedSafeLimits | None = None
    receipt: QuarantineAuditReceipt


class TenantQuarantineMetrics(BaseModel):
    """Per-tenant quarantine counters and noisy-neighbor quota state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    quarantined_jobs_count: int
    active_replays_count: int
    total_hard_crashes: int
    max_quarantined_jobs_quota: int
    noisy_tenant_throttled: bool


def classify_failure_disposition(
    *,
    failure_code: str,
    tenant_id: str,
    job_id: str,
    payload_fingerprint_sha256: str,
    hard_crash_count: int = 0,
    recent_failures: Sequence[FailureSignal] = (),
    now_ts: float | None = None,
    window_s: float = DEFAULT_BROWNOUT_WINDOW_S,
    max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
) -> FailureDispositionResult:
    """Distinguish correlated fleet infra brownouts from deterministic single-input poison."""
    _validate_identifier(tenant_id, "tenant_id")
    _validate_identifier(job_id, "job_id")
    code = failure_code.strip().lower() if isinstance(failure_code, str) else ""
    if not code:
        raise QuarantineValidationError("failure_code must be non-empty")

    win = _require_finite_float(window_s, "window_s")
    if win <= 0.0:
        raise QuarantineValidationError("window_s must be positive")
    curr_ts = time.time() if now_ts is None else _require_finite_float(now_ts, "now_ts")
    crash_cap = _require_strict_int(max_hard_crashes, "max_hard_crashes")
    crashes = _require_strict_int(hard_crash_count, "hard_crash_count")
    if crash_cap < 1 or crashes < 0:
        raise QuarantineValidationError("Invalid crash counter parameters")

    # 1. Deterministic input poison always quarantines immediately without wasting worker retries
    if code in IMMEDIATE_POISON_CODES:
        return FailureDispositionResult(
            disposition="QUARANTINE_IMMEDIATELY",
            is_fleet_brownout=False,
            increment_hard_crash=True,
            recommended_backoff_s=0.0,
            correlated_tenants_in_window=1,
            reason=f"Deterministic malformed input defect ({code})",
        )

    # 2. Fleet-correlated transient infrastructure failures -> RETRY_WITH_BACKOFF (never poison-quarantine)
    cutoff = curr_ts - win
    infra_tenants: set[str] = set()
    infra_fingerprints: set[str] = set()
    if code in TRANSIENT_INFRA_CODES:
        infra_tenants.add(tenant_id)
        infra_fingerprints.add(payload_fingerprint_sha256)

    for sig in recent_failures:
        if cutoff <= sig.occurred_ts <= curr_ts + 1.0 and sig.failure_code.strip().lower() in TRANSIENT_INFRA_CODES:
            infra_tenants.add(sig.tenant_id)
            infra_fingerprints.add(sig.payload_fingerprint_sha256)

    is_brownout = (
        len(infra_tenants) >= BROWNOUT_CORRELATION_MIN_DISTINCT
        and len(infra_fingerprints) >= BROWNOUT_CORRELATION_MIN_DISTINCT
    )
    if code in TRANSIENT_INFRA_CODES:
        backoff = min(120.0, 5.0 * (2.0 ** min(crashes, 4)))
        return FailureDispositionResult(
            disposition="RETRY_WITH_BACKOFF",
            is_fleet_brownout=is_brownout,
            increment_hard_crash=False,
            recommended_backoff_s=backoff,
            correlated_tenants_in_window=len(infra_tenants),
            reason=(
                f"Correlated fleet brownout across {len(infra_tenants)} tenants ({code})"
                if is_brownout
                else f"Transient infrastructure error ({code})"
            ),
        )

    # 3. Hard worker crashes (OOM SIGKILL / SIGSEGV / vanished heartbeat)
    if code in CRASH_POISON_CODES and crashes >= crash_cap:
        return FailureDispositionResult(
            disposition="QUARANTINE_IMMEDIATELY",
            is_fleet_brownout=False,
            increment_hard_crash=True,
            recommended_backoff_s=0.0,
            correlated_tenants_in_window=1,
            reason=f"Isolated hard crash threshold reached ({crashes}/{crash_cap}) for {code}",
        )

    return FailureDispositionResult(
        disposition="RETRY_WITH_BACKOFF",
        is_fleet_brownout=False,
        increment_hard_crash=code in CRASH_POISON_CODES,
        recommended_backoff_s=min(60.0, 4.0 * float(crashes + 1)),
        correlated_tenants_in_window=1,
        reason=f"Below quarantine threshold ({crashes}/{crash_cap}) for {code}",
    )


def _receipt_canonical_bytes(
    *,
    receipt_id: str,
    event_kind: AuditEventKind,
    tenant_id: str,
    job_id: str,
    payload_fingerprint_sha256: str,
    status: JobQuarantineStatus,
    hard_crash_count: int,
    replay_generation: int,
    operator_id: str | None,
    key_id: str,
    created_at_unix: int,
) -> bytes:
    payload = {
        "created_at_unix": created_at_unix,
        "event_kind": event_kind,
        "hard_crash_count": hard_crash_count,
        "job_id": job_id,
        "key_id": key_id,
        "operator_id": operator_id,
        "payload_fingerprint_sha256": payload_fingerprint_sha256,
        "receipt_id": receipt_id,
        "replay_generation": replay_generation,
        "status": status,
        "tenant_id": tenant_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_quarantine_receipt(
    *,
    receipt_id: str,
    event_kind: AuditEventKind,
    tenant_id: str,
    job_id: str,
    payload_fingerprint_sha256: str,
    status: JobQuarantineStatus,
    hard_crash_count: int,
    replay_generation: int,
    operator_id: str | None = None,
    signing_key: bytes | str,
    key_id: str = "dlq-key-v1",
    created_at_unix: int | None = None,
) -> QuarantineAuditReceipt:
    """Create an HMAC-SHA256 audit receipt over a quarantine or operator replay state transition."""
    key_bytes = _normalize_signing_key(signing_key)
    clean_receipt = _validate_identifier(receipt_id, "receipt_id")
    clean_tenant = _validate_identifier(tenant_id, "tenant_id")
    clean_job = _validate_identifier(job_id, "job_id")
    clean_key_id = _validate_identifier(key_id, "key_id")
    clean_op = None if operator_id is None else _validate_identifier(operator_id, "operator_id")
    ts = int(time.time()) if created_at_unix is None else _require_strict_int(created_at_unix, "created_at_unix")

    msg = _receipt_canonical_bytes(
        receipt_id=clean_receipt,
        event_kind=event_kind,
        tenant_id=clean_tenant,
        job_id=clean_job,
        payload_fingerprint_sha256=payload_fingerprint_sha256,
        status=status,
        hard_crash_count=hard_crash_count,
        replay_generation=replay_generation,
        operator_id=clean_op,
        key_id=clean_key_id,
        created_at_unix=ts,
    )
    sig = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return QuarantineAuditReceipt(
        receipt_id=clean_receipt,
        event_kind=event_kind,
        tenant_id=clean_tenant,
        job_id=clean_job,
        payload_fingerprint_sha256=payload_fingerprint_sha256,
        status=status,
        hard_crash_count=hard_crash_count,
        replay_generation=replay_generation,
        operator_id=clean_op,
        key_id=clean_key_id,
        created_at_unix=ts,
        signature_hex=sig,
    )


def verify_quarantine_receipt(receipt: QuarantineAuditReceipt, *, signing_key: bytes | str) -> bool:
    """Verify a QuarantineAuditReceipt HMAC-SHA256 signature in constant time; raise 422 on tamper."""
    key_bytes = _normalize_signing_key(signing_key)
    msg = _receipt_canonical_bytes(
        receipt_id=receipt.receipt_id,
        event_kind=receipt.event_kind,
        tenant_id=receipt.tenant_id,
        job_id=receipt.job_id,
        payload_fingerprint_sha256=receipt.payload_fingerprint_sha256,
        status=receipt.status,
        hard_crash_count=receipt.hard_crash_count,
        replay_generation=receipt.replay_generation,
        operator_id=receipt.operator_id,
        key_id=receipt.key_id,
        created_at_unix=receipt.created_at_unix,
    )
    expected = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise QuarantineValidationError("QuarantineAuditReceipt HMAC signature verification failed")
    return True


def _mint_lease_id() -> str:
    return f"lease_{uuid.uuid4().hex[:24]}"


def _empty_lease_id() -> str:
    return ""


class PoisonQuarantineStore:
    """SQLite WAL store for pre-exec crash breadcrumbs, DLQ snapshots, and fenced operator replays."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        signing_key: bytes | str,
        key_id: str = "dlq-key-v1",
        max_tenant_quarantined_jobs: int = 50,
    ) -> None:
        self._db_path = _assert_no_symlink_chain(Path(db_path), check_sqlite_sidecars=True)
        self._signing_key = _normalize_signing_key(signing_key)
        self._key_id = _validate_identifier(key_id, "key_id")
        quota = _require_strict_int(max_tenant_quarantined_jobs, "max_tenant_quarantined_jobs")
        if quota < 1 or quota > 100_000:
            raise QuarantineValidationError("max_tenant_quarantined_jobs must be 1..100000")
        self._max_tenant_quarantined_jobs = quota
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def __repr__(self) -> str:
        return (
            f"PoisonQuarantineStore(db_path={str(self._db_path)!r}, key_id={self._key_id!r}, signing_key='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_no_symlink_chain(self._db_path, check_sqlite_sidecars=True)
        conn = sqlite3.connect(os.fspath(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS poison_jobs (
                    tenant_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    payload_fingerprint_sha256 TEXT NOT NULL,
                    sanitized_payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    started_ts REAL NOT NULL,
                    heartbeat_ts REAL NOT NULL,
                    hard_crash_count INTEGER NOT NULL DEFAULT 0,
                    last_exit_code INTEGER,
                    replay_generation INTEGER NOT NULL DEFAULT 0,
                    patched_limits_json TEXT,
                    latest_receipt_json TEXT,
                    PRIMARY KEY (tenant_id, job_id)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS payload_fingerprint_crashes (
                    tenant_id TEXT NOT NULL,
                    payload_fingerprint_sha256 TEXT NOT NULL,
                    hard_crash_count INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY (tenant_id, payload_fingerprint_sha256)
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def pragmas_snapshot(self) -> dict[str, int | str]:
        conn = self._connect()
        try:
            journal = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            busy = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            return {"journal_mode": journal, "busy_timeout": busy, "foreign_keys": fk}
        finally:
            conn.close()

    def record_pre_exec_attempt(
        self,
        *,
        tenant_id: str,
        job_id: str,
        payload: Mapping[str, object],
        worker_id: str,
        now_ts: float | None = None,
        max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
        replay_generation: int | None = None,
    ) -> PreExecClaimResult:
        """Synchronously commit pre-exec WAL breadcrumb before running heavy stage work."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_job = _validate_identifier(job_id, "job_id")
        clean_worker = _validate_identifier(worker_id, "worker_id")
        crash_cap = _require_strict_int(max_hard_crashes, "max_hard_crashes")
        if crash_cap < 1:
            raise QuarantineValidationError("max_hard_crashes must be >= 1")
        curr_ts = time.time() if now_ts is None else _require_finite_float(now_ts, "now_ts")

        sanitized_obj = scrub_dlq_payload(payload)
        assert isinstance(sanitized_obj, dict)
        sanitized_json = json.dumps(sanitized_obj, sort_keys=True, separators=(",", ":"))
        fp_sha = compute_payload_fingerprint(payload)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM poison_jobs WHERE tenant_id = ? AND job_id = ?;",
                (clean_tenant, clean_job),
            ).fetchone()
            fp_row = conn.execute(
                "SELECT hard_crash_count FROM payload_fingerprint_crashes "
                "WHERE tenant_id = ? AND payload_fingerprint_sha256 = ?;",
                (clean_tenant, fp_sha),
            ).fetchone()
            fp_crashes = 0 if fp_row is None else int(fp_row["hard_crash_count"])

            if existing is not None:
                row_status: JobQuarantineStatus = existing["status"]
                row_crashes = int(existing["hard_crash_count"])
                row_gen = int(existing["replay_generation"])

                if row_status == "REPLAY_IN_PROGRESS":
                    if replay_generation is None or replay_generation != row_gen:
                        conn.execute("ROLLBACK;")
                        raise QuarantineReplayConflictError(
                            f"Job {clean_job} requires matching fenced replay_generation={row_gen}"
                        )
                    minted = _mint_lease_id()
                    conn.execute(
                        """
                        UPDATE poison_jobs
                        SET status = 'IN_FLIGHT', worker_id = ?, lease_id = ?,
                            started_ts = ?, heartbeat_ts = ?
                        WHERE tenant_id = ? AND job_id = ?;
                        """,
                        (clean_worker, minted, curr_ts, curr_ts, clean_tenant, clean_job),
                    )
                    conn.execute("COMMIT;")
                    return PreExecClaimResult(
                        allowed=True,
                        tenant_id=clean_tenant,
                        job_id=clean_job,
                        payload_fingerprint_sha256=fp_sha,
                        worker_id=clean_worker,
                        lease_token=minted,
                        status="IN_FLIGHT",
                        hard_crash_count=row_crashes,
                        replay_generation=row_gen,
                        started_ts=curr_ts,
                        heartbeat_ts=curr_ts,
                    )

                if row_status in ("QUARANTINED_CRASH_LOOP", "QUARANTINED_POISON"):
                    if replay_generation is not None:
                        conn.execute("ROLLBACK;")
                        raise QuarantineReplayConflictError(
                            f"Job {clean_job} is quarantined and has no active operator replay grant"
                        )
                    conn.execute("COMMIT;")
                    return PreExecClaimResult(
                        allowed=False,
                        tenant_id=clean_tenant,
                        job_id=clean_job,
                        payload_fingerprint_sha256=fp_sha,
                        worker_id=clean_worker,
                        lease_token=_empty_lease_id(),
                        status=row_status,
                        hard_crash_count=row_crashes,
                        replay_generation=row_gen,
                        started_ts=curr_ts,
                        heartbeat_ts=curr_ts,
                    )

                minted = _mint_lease_id()
                conn.execute(
                    """
                    UPDATE poison_jobs
                    SET status = 'IN_FLIGHT', worker_id = ?, lease_id = ?,
                        started_ts = ?, heartbeat_ts = ?, sanitized_payload_json = ?
                    WHERE tenant_id = ? AND job_id = ?;
                    """,
                    (clean_worker, minted, curr_ts, curr_ts, sanitized_json, clean_tenant, clean_job),
                )
                conn.execute("COMMIT;")
                return PreExecClaimResult(
                    allowed=True,
                    tenant_id=clean_tenant,
                    job_id=clean_job,
                    payload_fingerprint_sha256=fp_sha,
                    worker_id=clean_worker,
                    lease_token=minted,
                    status="IN_FLIGHT",
                    hard_crash_count=row_crashes,
                    replay_generation=row_gen,
                    started_ts=curr_ts,
                    heartbeat_ts=curr_ts,
                )

            # Brand-new job_id: check payload_fingerprint_sha256 crash-loop history first!
            if fp_crashes >= crash_cap:
                rcpt = sign_quarantine_receipt(
                    receipt_id=f"dlqrcpt_{uuid.uuid4().hex[:20]}",
                    event_kind="QUARANTINED_CRASH_LOOP",
                    tenant_id=clean_tenant,
                    job_id=clean_job,
                    payload_fingerprint_sha256=fp_sha,
                    status="QUARANTINED_CRASH_LOOP",
                    hard_crash_count=fp_crashes,
                    replay_generation=0,
                    signing_key=self._signing_key,
                    key_id=self._key_id,
                    created_at_unix=int(curr_ts),
                )
                conn.execute(
                    """
                    INSERT INTO poison_jobs (
                        tenant_id, job_id, payload_fingerprint_sha256, sanitized_payload_json,
                        status, worker_id, lease_id, started_ts, heartbeat_ts,
                        hard_crash_count, replay_generation, latest_receipt_json
                    ) VALUES (?, ?, ?, ?, 'QUARANTINED_CRASH_LOOP', ?, ?, ?, ?, ?, 0, ?);
                    """,
                    (
                        clean_tenant,
                        clean_job,
                        fp_sha,
                        sanitized_json,
                        clean_worker,
                        _empty_lease_id(),
                        curr_ts,
                        curr_ts,
                        fp_crashes,
                        rcpt.model_dump_json(),
                    ),
                )
                conn.execute("COMMIT;")
                return PreExecClaimResult(
                    allowed=False,
                    tenant_id=clean_tenant,
                    job_id=clean_job,
                    payload_fingerprint_sha256=fp_sha,
                    worker_id=clean_worker,
                    lease_token=_empty_lease_id(),
                    status="QUARANTINED_CRASH_LOOP",
                    hard_crash_count=fp_crashes,
                    replay_generation=0,
                    started_ts=curr_ts,
                    heartbeat_ts=curr_ts,
                )

            # Check per-tenant noisy-neighbor quarantine quota before admitting new work
            q_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM poison_jobs
                    WHERE tenant_id = ? AND status IN ('QUARANTINED_CRASH_LOOP', 'QUARANTINED_POISON');
                    """,
                    (clean_tenant,),
                ).fetchone()[0]
            )
            if q_count >= self._max_tenant_quarantined_jobs:
                conn.execute("COMMIT;")
                return PreExecClaimResult(
                    allowed=False,
                    tenant_id=clean_tenant,
                    job_id=clean_job,
                    payload_fingerprint_sha256=fp_sha,
                    worker_id=clean_worker,
                    lease_token=_empty_lease_id(),
                    status="THROTTLED_QUOTA_EXCEEDED",
                    hard_crash_count=0,
                    replay_generation=0,
                    started_ts=curr_ts,
                    heartbeat_ts=curr_ts,
                )

            minted = _mint_lease_id()
            conn.execute(
                """
                INSERT INTO poison_jobs (
                    tenant_id, job_id, payload_fingerprint_sha256, sanitized_payload_json,
                    status, worker_id, lease_id, started_ts, heartbeat_ts,
                    hard_crash_count, replay_generation
                ) VALUES (?, ?, ?, ?, 'IN_FLIGHT', ?, ?, ?, ?, 0, 0);
                """,
                (
                    clean_tenant,
                    clean_job,
                    fp_sha,
                    sanitized_json,
                    clean_worker,
                    minted,
                    curr_ts,
                    curr_ts,
                ),
            )
            conn.execute("COMMIT;")
            return PreExecClaimResult(
                allowed=True,
                tenant_id=clean_tenant,
                job_id=clean_job,
                payload_fingerprint_sha256=fp_sha,
                worker_id=clean_worker,
                lease_token=minted,
                status="IN_FLIGHT",
                hard_crash_count=0,
                replay_generation=0,
                started_ts=curr_ts,
                heartbeat_ts=curr_ts,
            )
        except PoisonQuarantineError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise PoisonQuarantineError(f"Database failure recording pre-exec claim: {exc}") from exc
        finally:
            conn.close()

    def _apply_hard_crash_locked(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        exit_code: int | None,
        now_ts: float,
        max_hard_crashes: int,
    ) -> CrashTransitionResult:
        tenant_id = str(row["tenant_id"])
        job_id = str(row["job_id"])
        fp_sha = str(row["payload_fingerprint_sha256"])
        worker_id = str(row["worker_id"])
        replay_gen = int(row["replay_generation"])
        new_job_crashes = int(row["hard_crash_count"]) + 1

        fp_row = conn.execute(
            "SELECT hard_crash_count FROM payload_fingerprint_crashes "
            "WHERE tenant_id = ? AND payload_fingerprint_sha256 = ?;",
            (tenant_id, fp_sha),
        ).fetchone()
        new_fp_crashes = 1 if fp_row is None else int(fp_row["hard_crash_count"]) + 1
        conn.execute(
            """
            INSERT INTO payload_fingerprint_crashes (
                tenant_id, payload_fingerprint_sha256, hard_crash_count, updated_ts
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(tenant_id, payload_fingerprint_sha256)
            DO UPDATE SET hard_crash_count = excluded.hard_crash_count, updated_ts = excluded.updated_ts;
            """,
            (tenant_id, fp_sha, new_fp_crashes, now_ts),
        )

        effective = max(new_job_crashes, new_fp_crashes)
        new_status: JobQuarantineStatus = (
            "QUARANTINED_CRASH_LOOP" if effective >= max_hard_crashes else "CRASH_RETRYABLE"
        )
        rcpt: QuarantineAuditReceipt | None = None
        rcpt_json: str | None = row["latest_receipt_json"]
        if new_status == "QUARANTINED_CRASH_LOOP":
            rcpt = sign_quarantine_receipt(
                receipt_id=f"dlqrcpt_{uuid.uuid4().hex[:20]}",
                event_kind="QUARANTINED_CRASH_LOOP",
                tenant_id=tenant_id,
                job_id=job_id,
                payload_fingerprint_sha256=fp_sha,
                status=new_status,
                hard_crash_count=new_job_crashes,
                replay_generation=replay_gen,
                signing_key=self._signing_key,
                key_id=self._key_id,
                created_at_unix=int(now_ts),
            )
            rcpt_json = rcpt.model_dump_json()

        conn.execute(
            """
            UPDATE poison_jobs
            SET status = ?, hard_crash_count = ?, last_exit_code = ?,
                lease_id = ?, heartbeat_ts = ?, latest_receipt_json = ?
            WHERE tenant_id = ? AND job_id = ?;
            """,
            (
                new_status,
                new_job_crashes,
                exit_code,
                _empty_lease_id(),
                now_ts,
                rcpt_json,
                tenant_id,
                job_id,
            ),
        )
        return CrashTransitionResult(
            tenant_id=tenant_id,
            job_id=job_id,
            payload_fingerprint_sha256=fp_sha,
            worker_id=worker_id,
            status=new_status,
            hard_crash_count=new_job_crashes,
            fingerprint_hard_crash_count=new_fp_crashes,
            receipt=rcpt,
        )

    def record_worker_exit(
        self,
        *,
        tenant_id: str,
        job_id: str,
        lease_token: str,
        exit_code: int,
        now_ts: float | None = None,
        max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
    ) -> CrashTransitionResult:
        """Record subprocess exit code; increment crash counters on SIGKILL/SIGSEGV/SIGABRT."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_job = _validate_identifier(job_id, "job_id")
        clean_lease = _validate_identifier(lease_token, "lease_token")
        code = _require_strict_int(exit_code, "exit_code")
        crash_cap = _require_strict_int(max_hard_crashes, "max_hard_crashes")
        curr_ts = time.time() if now_ts is None else _require_finite_float(now_ts, "now_ts")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM poison_jobs WHERE tenant_id = ? AND job_id = ?;",
                (clean_tenant, clean_job),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise QuarantineNotFoundError(f"Unknown job {clean_job}")
            if str(row["lease_id"]) != clean_lease or str(row["status"]) != "IN_FLIGHT":
                conn.execute("ROLLBACK;")
                raise QuarantineReplayConflictError(f"Stale or inactive lease for job {clean_job}")

            if code == 0:
                conn.execute(
                    """
                    UPDATE poison_jobs
                    SET status = 'COMPLETED', last_exit_code = 0, lease_id = ?, heartbeat_ts = ?
                    WHERE tenant_id = ? AND job_id = ?;
                    """,
                    (_empty_lease_id(), curr_ts, clean_tenant, clean_job),
                )
                conn.execute("COMMIT;")
                return CrashTransitionResult(
                    tenant_id=clean_tenant,
                    job_id=clean_job,
                    payload_fingerprint_sha256=str(row["payload_fingerprint_sha256"]),
                    worker_id=str(row["worker_id"]),
                    status="COMPLETED",
                    hard_crash_count=int(row["hard_crash_count"]),
                    fingerprint_hard_crash_count=0,
                    receipt=None,
                )

            if code in FATAL_SIGNAL_EXIT_CODES:
                result = self._apply_hard_crash_locked(
                    conn,
                    row,
                    exit_code=code,
                    now_ts=curr_ts,
                    max_hard_crashes=crash_cap,
                )
                conn.execute("COMMIT;")
                return result

            conn.execute(
                """
                UPDATE poison_jobs
                SET status = 'CRASH_RETRYABLE', last_exit_code = ?, lease_id = ?, heartbeat_ts = ?
                WHERE tenant_id = ? AND job_id = ?;
                """,
                (code, _empty_lease_id(), curr_ts, clean_tenant, clean_job),
            )
            conn.execute("COMMIT;")
            return CrashTransitionResult(
                tenant_id=clean_tenant,
                job_id=clean_job,
                payload_fingerprint_sha256=str(row["payload_fingerprint_sha256"]),
                worker_id=str(row["worker_id"]),
                status="CRASH_RETRYABLE",
                hard_crash_count=int(row["hard_crash_count"]),
                fingerprint_hard_crash_count=0,
                receipt=None,
            )
        except PoisonQuarantineError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def reap_vanished_worker_attempts(
        self,
        *,
        now_ts: float | None = None,
        heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
        max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
    ) -> tuple[CrashTransitionResult, ...]:
        """Reap IN_FLIGHT worker claims whose heartbeat expired (silent OOM/node kill)."""
        timeout_val = _require_finite_float(heartbeat_timeout_s, "heartbeat_timeout_s")
        if timeout_val <= 0.0:
            raise QuarantineValidationError("heartbeat_timeout_s must be positive")
        crash_cap = _require_strict_int(max_hard_crashes, "max_hard_crashes")
        curr_ts = time.time() if now_ts is None else _require_finite_float(now_ts, "now_ts")
        stale_cutoff = curr_ts - timeout_val

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            stale_rows = conn.execute(
                """
                SELECT * FROM poison_jobs
                WHERE status = 'IN_FLIGHT' AND heartbeat_ts <= ?
                ORDER BY heartbeat_ts ASC, tenant_id ASC, job_id ASC;
                """,
                (stale_cutoff,),
            ).fetchall()
            outcomes: list[CrashTransitionResult] = []
            for row in stale_rows:
                outcomes.append(
                    self._apply_hard_crash_locked(
                        conn,
                        row,
                        exit_code=None,
                        now_ts=curr_ts,
                        max_hard_crashes=crash_cap,
                    )
                )
            conn.execute("COMMIT;")
            return tuple(outcomes)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def inspect_quarantined_job(self, *, tenant_id: str, job_id: str) -> QuarantinedJobInspection:
        """Return secret-scrubbed DLQ snapshot for a tenant job after verifying its HMAC receipt."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_job = _validate_identifier(job_id, "job_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM poison_jobs WHERE tenant_id = ? AND job_id = ?;",
                (clean_tenant, clean_job),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise QuarantineNotFoundError(f"Job {clean_job} not found for tenant {clean_tenant}")

        rcpt: QuarantineAuditReceipt | None = None
        if row["latest_receipt_json"] is not None:
            rcpt = QuarantineAuditReceipt.model_validate_json(str(row["latest_receipt_json"]))
            verify_quarantine_receipt(rcpt, signing_key=self._signing_key)
            if (
                rcpt.hard_crash_count != int(row["hard_crash_count"])
                or rcpt.replay_generation != int(row["replay_generation"])
                or rcpt.status != str(row["status"])
            ):
                raise QuarantineValidationError("SQLite row state diverges from signed QuarantineAuditReceipt")

        limits: PatchedSafeLimits | None = None
        if row["patched_limits_json"] is not None:
            limits = PatchedSafeLimits.model_validate_json(str(row["patched_limits_json"]))

        raw_payload = json.loads(str(row["sanitized_payload_json"]))
        rescrubbed = scrub_dlq_payload(raw_payload)
        assert isinstance(rescrubbed, dict)

        return QuarantinedJobInspection(
            tenant_id=clean_tenant,
            job_id=clean_job,
            payload_fingerprint_sha256=str(row["payload_fingerprint_sha256"]),
            status=row["status"],
            hard_crash_count=int(row["hard_crash_count"]),
            last_exit_code=None if row["last_exit_code"] is None else int(row["last_exit_code"]),
            replay_generation=int(row["replay_generation"]),
            sanitized_payload=rescrubbed,
            patched_safe_limits=limits,
            receipt=rcpt,
        )

    def replay_quarantined_job(
        self,
        *,
        tenant_id: str,
        job_id: str,
        operator_id: str,
        reason: str,
        patched_safe_limits: PatchedSafeLimits | None = None,
        now_ts: float | None = None,
    ) -> ReplayGrant:
        """Issue a fenced replay_generation token for a quarantined job while blocking duplicates."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        clean_job = _validate_identifier(job_id, "job_id")
        clean_op = _validate_identifier(operator_id, "operator_id")
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if len(clean_reason) < 5 or len(clean_reason) > 500:
            raise QuarantineValidationError("Replay reason must be 5..500 non-whitespace characters")
        curr_ts = time.time() if now_ts is None else _require_finite_float(now_ts, "now_ts")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM poison_jobs WHERE tenant_id = ? AND job_id = ?;",
                (clean_tenant, clean_job),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise QuarantineNotFoundError(f"Job {clean_job} not found for tenant {clean_tenant}")

            curr_status = str(row["status"])
            if curr_status == "REPLAY_IN_PROGRESS":
                conn.execute("ROLLBACK;")
                raise QuarantineReplayConflictError(f"Concurrent replay already in progress for job {clean_job}")
            if curr_status not in ("QUARANTINED_CRASH_LOOP", "QUARANTINED_POISON"):
                conn.execute("ROLLBACK;")
                raise QuarantineReplayConflictError(
                    f"Job {clean_job} in status {curr_status} is not eligible for quarantine replay"
                )

            if row["latest_receipt_json"] is not None:
                prior_rcpt = QuarantineAuditReceipt.model_validate_json(str(row["latest_receipt_json"]))
                verify_quarantine_receipt(prior_rcpt, signing_key=self._signing_key)

            next_gen = int(row["replay_generation"]) + 1
            fence_id = f"rpl_{next_gen}_{uuid.uuid4().hex[:16]}"
            crashes = int(row["hard_crash_count"])
            fp_sha = str(row["payload_fingerprint_sha256"])
            rcpt = sign_quarantine_receipt(
                receipt_id=f"dlqrcpt_{uuid.uuid4().hex[:20]}",
                event_kind="OPERATOR_REPLAY_GRANTED",
                tenant_id=clean_tenant,
                job_id=clean_job,
                payload_fingerprint_sha256=fp_sha,
                status="REPLAY_IN_PROGRESS",
                hard_crash_count=crashes,
                replay_generation=next_gen,
                operator_id=clean_op,
                signing_key=self._signing_key,
                key_id=self._key_id,
                created_at_unix=int(curr_ts),
            )
            limits_json = None if patched_safe_limits is None else patched_safe_limits.model_dump_json()

            conn.execute(
                """
                UPDATE poison_jobs
                SET status = 'REPLAY_IN_PROGRESS', replay_generation = ?,
                    patched_limits_json = ?, latest_receipt_json = ?, heartbeat_ts = ?
                WHERE tenant_id = ? AND job_id = ?;
                """,
                (next_gen, limits_json, rcpt.model_dump_json(), curr_ts, clean_tenant, clean_job),
            )
            conn.execute("COMMIT;")
            return ReplayGrant(
                tenant_id=clean_tenant,
                job_id=clean_job,
                operator_id=clean_op,
                reason=clean_reason,
                replay_generation=next_gen,
                replay_fence_id=fence_id,
                patched_safe_limits=patched_safe_limits,
                receipt=rcpt,
            )
        except PoisonQuarantineError:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_tenant_metrics(self, *, tenant_id: str) -> TenantQuarantineMetrics:
        """Compute tenant-scoped quarantine counts and noisy-neighbor throttle status."""
        clean_tenant = _validate_identifier(tenant_id, "tenant_id")
        conn = self._connect()
        try:
            q_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM poison_jobs
                    WHERE tenant_id = ? AND status IN ('QUARANTINED_CRASH_LOOP', 'QUARANTINED_POISON');
                    """,
                    (clean_tenant,),
                ).fetchone()[0]
            )
            r_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM poison_jobs WHERE tenant_id = ? AND status = 'REPLAY_IN_PROGRESS';",
                    (clean_tenant,),
                ).fetchone()[0]
            )
            total_crashes_raw = conn.execute(
                "SELECT COALESCE(SUM(hard_crash_count), 0) FROM poison_jobs WHERE tenant_id = ?;",
                (clean_tenant,),
            ).fetchone()[0]
            total_crashes = int(total_crashes_raw)
        finally:
            conn.close()

        return TenantQuarantineMetrics(
            tenant_id=clean_tenant,
            quarantined_jobs_count=q_count,
            active_replays_count=r_count,
            total_hard_crashes=total_crashes,
            max_quarantined_jobs_quota=self._max_tenant_quarantined_jobs,
            noisy_tenant_throttled=q_count >= self._max_tenant_quarantined_jobs,
        )


def record_pre_exec_attempt(
    store: PoisonQuarantineStore,
    *,
    tenant_id: str,
    job_id: str,
    payload: Mapping[str, object],
    worker_id: str,
    now_ts: float | None = None,
    max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
    replay_generation: int | None = None,
) -> PreExecClaimResult:
    """Top-level helper committing a synchronous pre-exec WAL breadcrumb before heavy stage work."""
    return store.record_pre_exec_attempt(
        tenant_id=tenant_id,
        job_id=job_id,
        payload=payload,
        worker_id=worker_id,
        now_ts=now_ts,
        max_hard_crashes=max_hard_crashes,
        replay_generation=replay_generation,
    )


def reap_vanished_worker_attempts(
    store: PoisonQuarantineStore,
    *,
    now_ts: float | None = None,
    heartbeat_timeout_s: float = DEFAULT_HEARTBEAT_TIMEOUT_S,
    max_hard_crashes: int = DEFAULT_MAX_HARD_CRASHES,
) -> tuple[CrashTransitionResult, ...]:
    """Top-level helper reaping vanished IN_FLIGHT worker claims past heartbeat_timeout_s."""
    return store.reap_vanished_worker_attempts(
        now_ts=now_ts,
        heartbeat_timeout_s=heartbeat_timeout_s,
        max_hard_crashes=max_hard_crashes,
    )


def inspect_quarantined_job(
    store: PoisonQuarantineStore,
    *,
    tenant_id: str,
    job_id: str,
) -> QuarantinedJobInspection:
    """Top-level helper returning secret-scrubbed DLQ snapshot with cross-tenant 404 isolation."""
    return store.inspect_quarantined_job(tenant_id=tenant_id, job_id=job_id)


def replay_quarantined_job(
    store: PoisonQuarantineStore,
    *,
    tenant_id: str,
    job_id: str,
    operator_id: str,
    reason: str,
    patched_safe_limits: PatchedSafeLimits | None = None,
    now_ts: float | None = None,
) -> ReplayGrant:
    """Top-level helper issuing a fenced replay_generation token for an operator-approved DLQ job."""
    return store.replay_quarantined_job(
        tenant_id=tenant_id,
        job_id=job_id,
        operator_id=operator_id,
        reason=reason,
        patched_safe_limits=patched_safe_limits,
        now_ts=now_ts,
    )
