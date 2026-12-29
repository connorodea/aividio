"""Provider circuit breakers, multi-provider failover chains, and microdollar spend guards.

Reliability and cost-resilience primitives for external LLM (`ScriptProvider`), TTS
(`TTSProvider`), and stock/generative media (`MediaProvider`) calls:

1. Failure classification (`classify_provider_failure`) separating rate limits (`429` with
   numeric or RFC 7231 `Retry-After`), transient `5xx`/network timeouts, instant-failover
   auth/quota failures (`401`/`402`/`403`), and non-poisoning client validation errors
   (`400`/`422` and `ProviderError(retryable=False)`).
2. Thread-safe sliding-window `ProviderCircuitBreaker` (`closed -> open -> half_open -> closed`).
3. Integer-microdollar `TenantSpendGuard` (`1 USD = 1_000_000` microdollars) with zero
   floating-point drift and optional seamless degradation to `0`-cost procedural fallbacks.
4. Protocol-faithful `FailoverScriptProvider`, `FailoverTTSProvider`, and `FailoverMediaProvider`
   with partial-artifact cleanup between retries and provider failovers.
5. SQLite WAL `ProviderHealthStore` with strict `404` `ProviderHealthNotFoundError` scope isolation.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from video_studio.providers.base import (
    MediaProvider,
    MediaResult,
    ProviderError,
    Script,
    ScriptProvider,
    TTSProvider,
)

CircuitState = Literal["closed", "open", "half_open"]
SpendWindow = Literal["1h", "24h"]
ProviderCapability = Literal["script", "tts", "media"]
FailureCategory = Literal[
    "rate_limit",
    "upstream_5xx",
    "transient_4xx",
    "timeout",
    "network_error",
    "auth_invalid",
    "quota_exhausted",
    "validation_error",
    "provider_transient",
    "provider_non_retryable",
    "circuit_open",
    "spend_cap",
    "failover_config_error",
    "unexpected_provider_error",
]
AttemptOutcome = Literal[
    "succeeded",
    "retried",
    "failed",
    "skipped_circuit_open",
    "skipped_spend_cap",
]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS provider_circuits (
    scope_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    state TEXT NOT NULL,
    opened_at REAL,
    half_open_successes INTEGER NOT NULL DEFAULT 0,
    total_trips INTEGER NOT NULL DEFAULT 0,
    samples_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope_id, provider_name)
);

CREATE TABLE IF NOT EXISTS tenant_spend_ledger (
    entry_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    capability TEXT NOT NULL,
    cost_micros INTEGER NOT NULL,
    created_epoch REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spend_scope_tenant_epoch
    ON tenant_spend_ledger (scope_id, tenant_id, created_epoch);

CREATE TABLE IF NOT EXISTS provider_call_receipts (
    call_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    selected_provider TEXT NOT NULL,
    degraded_to_fallback INTEGER NOT NULL,
    charged_cost_micros INTEGER NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipts_scope_created
    ON provider_call_receipts (scope_id, created_at);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_identifier(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or len(cleaned) > 128 or "\x00" in cleaned:
        raise ProviderFailoverError(f"Invalid {field_name}: must be 1..128 printable chars", status_code=422)
    return cleaned


def _validate_micros(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProviderFailoverError(
            f"{field_name} must be a non-negative integer microdollar amount",
            status_code=422,
        )
    return value


class ProviderFailoverError(RuntimeError):
    """Base error for provider failover configuration or validation failures."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProviderHealthNotFoundError(ProviderFailoverError):
    """Raised when a circuit snapshot or call receipt does not exist in the caller's scope (`404`)."""

    def __init__(self, resource: str, identifier: str) -> None:
        super().__init__(f"{resource} '{identifier}' not found", status_code=404)
        self.resource = resource
        self.identifier = identifier


class ProviderCircuitOpenError(ProviderFailoverError):
    """Raised immediately (`O(1)`) when a provider's circuit breaker is open (`503`)."""

    def __init__(
        self,
        provider_name: str,
        *,
        retry_after_seconds: float,
        message: str | None = None,
    ) -> None:
        detail = message or (
            f"Circuit breaker open for provider '{provider_name}'; retry after {retry_after_seconds:.2f}s"
        )
        super().__init__(detail, status_code=503)
        self.provider_name = provider_name
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))


class TenantSpendCapExceededError(ProviderFailoverError):
    """Raised when a paid provider call would breach a tenant's rolling microdollar cap (`429`)."""

    def __init__(
        self,
        *,
        tenant_id: str,
        window: SpendWindow,
        current_spend_micros: int,
        estimated_cost_micros: int,
        limit_micros: int,
    ) -> None:
        projected = current_spend_micros + estimated_cost_micros
        super().__init__(
            f"Tenant '{tenant_id}' {window} spend cap exceeded: projected {projected} > {limit_micros} microdollars",
            status_code=429,
        )
        self.tenant_id = tenant_id
        self.window = window
        self.current_spend_micros = current_spend_micros
        self.estimated_cost_micros = estimated_cost_micros
        self.limit_micros = limit_micros


class FailureClassification(BaseModel):
    """Normalized resilience classification for a provider exception."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    retryable: bool
    trips_circuit: bool
    failover_eligible: bool
    category: FailureCategory
    status_code: int
    retry_after_seconds: float | None = None
    reason: str


def _parse_retry_after(
    raw_value: str | None,
    *,
    now_epoch: float,
    max_backoff_seconds: float,
) -> float | None:
    if raw_value is None:
        return None
    stripped = raw_value.strip()
    if not stripped:
        return None
    upper = max(0.0, float(max_backoff_seconds))
    try:
        numeric = float(stripped)
        if math.isfinite(numeric):
            return min(upper, max(0.0, numeric))
    except ValueError:
        pass

    try:
        parsed_dt = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed_dt is None:
        return None
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    delta = parsed_dt.timestamp() - now_epoch
    if not math.isfinite(delta):
        return None
    return min(upper, max(0.0, delta))


def classify_provider_failure(
    exc: BaseException,
    *,
    now_epoch: float | None = None,
    max_backoff_seconds: float = 30.0,
) -> FailureClassification:
    """Classify an external provider failure into retry, circuit-trip, and failover actions."""
    effective_now = time.time() if now_epoch is None else float(now_epoch)
    reason = f"{type(exc).__name__}: {exc}"

    if isinstance(exc, ProviderCircuitOpenError):
        return FailureClassification(
            retryable=False,
            trips_circuit=False,
            failover_eligible=True,
            category="circuit_open",
            status_code=503,
            retry_after_seconds=min(max(0.0, max_backoff_seconds), exc.retry_after_seconds),
            reason=reason,
        )

    if isinstance(exc, TenantSpendCapExceededError):
        return FailureClassification(
            retryable=False,
            trips_circuit=False,
            failover_eligible=False,
            category="spend_cap",
            status_code=429,
            retry_after_seconds=None,
            reason=reason,
        )

    if isinstance(exc, ProviderFailoverError):
        return FailureClassification(
            retryable=False,
            trips_circuit=False,
            failover_eligible=False,
            category="failover_config_error",
            status_code=exc.status_code,
            retry_after_seconds=None,
            reason=reason,
        )

    if isinstance(exc, httpx.HTTPStatusError):
        code = int(exc.response.status_code)
        retry_after = _parse_retry_after(
            exc.response.headers.get("Retry-After"),
            now_epoch=effective_now,
            max_backoff_seconds=max_backoff_seconds,
        )
        if code == 429:
            return FailureClassification(
                retryable=True,
                trips_circuit=True,
                failover_eligible=True,
                category="rate_limit",
                status_code=429,
                retry_after_seconds=retry_after,
                reason=reason,
            )
        if code in {500, 502, 503, 504} or 500 <= code <= 599:
            return FailureClassification(
                retryable=True,
                trips_circuit=True,
                failover_eligible=True,
                category="upstream_5xx",
                status_code=code,
                retry_after_seconds=retry_after,
                reason=reason,
            )
        if code in {401, 403}:
            return FailureClassification(
                retryable=False,
                trips_circuit=True,
                failover_eligible=True,
                category="auth_invalid",
                status_code=code,
                retry_after_seconds=None,
                reason=reason,
            )
        if code == 402:
            return FailureClassification(
                retryable=False,
                trips_circuit=True,
                failover_eligible=True,
                category="quota_exhausted",
                status_code=402,
                retry_after_seconds=None,
                reason=reason,
            )
        if code in {408, 409, 425}:
            return FailureClassification(
                retryable=True,
                trips_circuit=True,
                failover_eligible=True,
                category="transient_4xx",
                status_code=code,
                retry_after_seconds=retry_after,
                reason=reason,
            )
        return FailureClassification(
            retryable=False,
            trips_circuit=False,
            failover_eligible=False,
            category="validation_error",
            status_code=code,
            retry_after_seconds=None,
            reason=reason,
        )

    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return FailureClassification(
            retryable=True,
            trips_circuit=True,
            failover_eligible=True,
            category="timeout",
            status_code=504,
            retry_after_seconds=None,
            reason=reason,
        )

    if isinstance(exc, (httpx.NetworkError, httpx.TransportError)):
        return FailureClassification(
            retryable=True,
            trips_circuit=True,
            failover_eligible=True,
            category="network_error",
            status_code=502,
            retry_after_seconds=None,
            reason=reason,
        )

    if isinstance(exc, ProviderError):
        if exc.retryable:
            return FailureClassification(
                retryable=True,
                trips_circuit=True,
                failover_eligible=True,
                category="provider_transient",
                status_code=503,
                retry_after_seconds=None,
                reason=reason,
            )
        return FailureClassification(
            retryable=False,
            trips_circuit=False,
            failover_eligible=False,
            category="provider_non_retryable",
            status_code=400,
            retry_after_seconds=None,
            reason=reason,
        )

    return FailureClassification(
        retryable=False,
        trips_circuit=True,
        failover_eligible=True,
        category="unexpected_provider_error",
        status_code=502,
        retry_after_seconds=None,
        reason=reason,
    )


class CircuitBreakerPolicy(BaseModel):
    """Thresholds and timing parameters for `ProviderCircuitBreaker`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    window_seconds: float = Field(default=60.0, gt=0.0)
    failure_threshold: int = Field(default=5, ge=1)
    min_samples: int = Field(default=10, ge=1)
    failure_rate_threshold: float = Field(default=0.5, gt=0.0, le=1.0)
    recovery_timeout_seconds: float = Field(default=30.0, gt=0.0)
    half_open_max_calls: int = Field(default=1, ge=1)
    half_open_success_threshold: int = Field(default=2, ge=1)


class CircuitSnapshot(BaseModel):
    """Serializable point-in-time state of a provider circuit breaker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_id: str
    provider_name: str
    state: CircuitState
    opened_at: float | None = None
    half_open_successes: int = 0
    total_trips: int = 0
    sample_count: int = 0
    failure_count: int = 0
    samples: list[tuple[float, bool]] = Field(default_factory=list)
    updated_at: str = Field(default_factory=_utc_now_iso)


class SpendGuardPolicy(BaseModel):
    """Rolling integer-microdollar spend limits per tenant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    hourly_limit_micros: int = Field(default=5_000_000, ge=0)
    daily_limit_micros: int = Field(default=25_000_000, ge=0)
    allow_free_fallback_on_cap: bool = True


class SpendLedgerEntry(BaseModel):
    """Immutable integer-microdollar ledger entry for a completed paid provider call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: str
    scope_id: str
    tenant_id: str
    provider_name: str
    capability: str
    cost_micros: int = Field(ge=0)
    created_epoch: float
    created_at: str = Field(default_factory=_utc_now_iso)


class AttemptRecord(BaseModel):
    """Audit trace for a single provider attempt or skip decision within a failover chain."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_name: str
    attempt_number: int = Field(ge=0)
    outcome: AttemptOutcome
    category: FailureCategory | None = None
    status_code: int | None = None
    backoff_seconds: float = Field(default=0.0, ge=0.0)
    detail: str = ""


class FailoverCallReceipt(BaseModel):
    """Receipt emitted after a failover provider call completes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str
    scope_id: str
    tenant_id: str
    capability: ProviderCapability
    selected_provider: str
    attempts: list[AttemptRecord]
    degraded_to_fallback: bool
    charged_cost_micros: int = Field(ge=0)
    circuit_states: dict[str, CircuitState]
    created_at: str = Field(default_factory=_utc_now_iso)


class ProviderHealthStore:
    """SQLite WAL persistence store for circuit snapshots, spend ledgers, and call receipts."""

    def __init__(self, db_path: Path | str) -> None:
        resolved = Path(db_path)
        if resolved.is_symlink() or resolved.parent.is_symlink():
            raise ProviderFailoverError("Refusing symlinked ProviderHealthStore database path")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def save_circuit(self, snapshot: CircuitSnapshot) -> None:
        scope = _validate_identifier(snapshot.scope_id, "scope_id")
        provider = _validate_identifier(snapshot.provider_name, "provider_name")
        samples_payload = json.dumps([[float(ts), bool(ok)] for ts, ok in snapshot.samples])
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO provider_circuits (
                    scope_id, provider_name, state, opened_at,
                    half_open_successes, total_trips, samples_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_id, provider_name) DO UPDATE SET
                    state = excluded.state,
                    opened_at = excluded.opened_at,
                    half_open_successes = excluded.half_open_successes,
                    total_trips = excluded.total_trips,
                    samples_json = excluded.samples_json,
                    updated_at = excluded.updated_at
                """,
                (
                    scope,
                    provider,
                    snapshot.state,
                    snapshot.opened_at,
                    snapshot.half_open_successes,
                    snapshot.total_trips,
                    samples_payload,
                    snapshot.updated_at,
                ),
            )

    def load_circuit(self, provider_name: str, *, scope_id: str = "default") -> CircuitSnapshot | None:
        scope = _validate_identifier(scope_id, "scope_id")
        provider = _validate_identifier(provider_name, "provider_name")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT scope_id, provider_name, state, opened_at,
                       half_open_successes, total_trips, samples_json, updated_at
                FROM provider_circuits
                WHERE scope_id = ? AND provider_name = ?
                """,
                (scope, provider),
            ).fetchone()
        if row is None:
            return None
        raw_samples = json.loads(str(row["samples_json"]))
        samples: list[tuple[float, bool]] = [(float(item[0]), bool(item[1])) for item in raw_samples]
        failures = sum(1 for _, ok in samples if not ok)
        return CircuitSnapshot(
            scope_id=str(row["scope_id"]),
            provider_name=str(row["provider_name"]),
            state=row["state"],
            opened_at=float(row["opened_at"]) if row["opened_at"] is not None else None,
            half_open_successes=int(row["half_open_successes"]),
            total_trips=int(row["total_trips"]),
            sample_count=len(samples),
            failure_count=failures,
            samples=samples,
            updated_at=str(row["updated_at"]),
        )

    def get_circuit(self, provider_name: str, *, scope_id: str = "default") -> CircuitSnapshot:
        loaded = self.load_circuit(provider_name, scope_id=scope_id)
        if loaded is None:
            raise ProviderHealthNotFoundError("circuit", provider_name)
        return loaded

    def reset_circuit(self, provider_name: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        provider = _validate_identifier(provider_name, "provider_name")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM provider_circuits WHERE scope_id = ? AND provider_name = ?",
                (scope, provider),
            )
            if cur.rowcount == 0:
                raise ProviderHealthNotFoundError("circuit", provider)

    def append_spend(self, entry: SpendLedgerEntry, *, scope_id: str | None = None) -> None:
        scope = _validate_identifier(scope_id or entry.scope_id, "scope_id")
        tenant = _validate_identifier(entry.tenant_id, "tenant_id")
        cost = _validate_micros(entry.cost_micros, "cost_micros")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tenant_spend_ledger (
                    entry_id, scope_id, tenant_id, provider_name,
                    capability, cost_micros, created_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.entry_id,
                    scope,
                    tenant,
                    entry.provider_name,
                    entry.capability,
                    cost,
                    float(entry.created_epoch),
                    entry.created_at,
                ),
            )

    def list_spend_entries(
        self,
        *,
        scope_id: str = "default",
        tenant_id: str | None = None,
        since_epoch: float | None = None,
    ) -> list[SpendLedgerEntry]:
        scope = _validate_identifier(scope_id, "scope_id")
        min_epoch = float("-inf") if since_epoch is None else float(since_epoch)
        with self._lock, self._connect() as conn:
            if tenant_id is not None:
                tenant = _validate_identifier(tenant_id, "tenant_id")
                rows = conn.execute(
                    """
                    SELECT entry_id, scope_id, tenant_id, provider_name,
                           capability, cost_micros, created_epoch, created_at
                    FROM tenant_spend_ledger
                    WHERE scope_id = ? AND tenant_id = ? AND created_epoch >= ?
                    ORDER BY created_epoch ASC
                    """,
                    (scope, tenant, min_epoch),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT entry_id, scope_id, tenant_id, provider_name,
                           capability, cost_micros, created_epoch, created_at
                    FROM tenant_spend_ledger
                    WHERE scope_id = ? AND created_epoch >= ?
                    ORDER BY created_epoch ASC
                    """,
                    (scope, min_epoch),
                ).fetchall()
        return [
            SpendLedgerEntry(
                entry_id=str(r["entry_id"]),
                scope_id=str(r["scope_id"]),
                tenant_id=str(r["tenant_id"]),
                provider_name=str(r["provider_name"]),
                capability=str(r["capability"]),
                cost_micros=int(r["cost_micros"]),
                created_epoch=float(r["created_epoch"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def save_call_receipt(self, receipt: FailoverCallReceipt, *, scope_id: str | None = None) -> None:
        scope = _validate_identifier(scope_id or receipt.scope_id, "scope_id")
        payload = receipt.model_copy(update={"scope_id": scope}).model_dump_json()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO provider_call_receipts (
                    call_id, scope_id, tenant_id, capability, selected_provider,
                    degraded_to_fallback, charged_cost_micros, receipt_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(call_id) DO UPDATE SET
                    receipt_json = excluded.receipt_json
                """,
                (
                    receipt.call_id,
                    scope,
                    receipt.tenant_id,
                    receipt.capability,
                    receipt.selected_provider,
                    1 if receipt.degraded_to_fallback else 0,
                    int(receipt.charged_cost_micros),
                    payload,
                    receipt.created_at,
                ),
            )

    def get_call_receipt(self, call_id: str, *, scope_id: str = "default") -> FailoverCallReceipt:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(call_id, "call_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT receipt_json
                FROM provider_call_receipts
                WHERE call_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise ProviderHealthNotFoundError("call_receipt", ident)
        return FailoverCallReceipt.model_validate_json(str(row["receipt_json"]))

    def delete_call_receipt(self, call_id: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(call_id, "call_id")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM provider_call_receipts WHERE call_id = ? AND scope_id = ?",
                (ident, scope),
            )
            if cur.rowcount == 0:
                raise ProviderHealthNotFoundError("call_receipt", ident)


class ProviderCircuitBreaker:
    """Thread-safe deterministic sliding-window circuit breaker."""

    def __init__(
        self,
        provider_name: str,
        *,
        policy: CircuitBreakerPolicy | None = None,
        clock_fn: Callable[[], float] | None = None,
        store: ProviderHealthStore | None = None,
        scope_id: str = "default",
    ) -> None:
        self.provider_name = _validate_identifier(provider_name, "provider_name")
        self._scope_id = _validate_identifier(scope_id, "scope_id")
        self._policy = policy or CircuitBreakerPolicy()
        self._store = store
        self._clock_fn: Callable[[], float] = (
            clock_fn if clock_fn is not None else (time.time if store is not None else time.monotonic)
        )
        self._lock = threading.Lock()
        self._state: CircuitState = "closed"
        self._opened_at: float | None = None
        self._half_open_in_flight: int = 0
        self._half_open_successes: int = 0
        self._total_trips: int = 0
        self._samples: list[tuple[float, bool]] = []

        if self._store is not None:
            restored = self._store.load_circuit(self.provider_name, scope_id=self._scope_id)
            if restored is not None:
                self._state = restored.state
                self._opened_at = restored.opened_at
                self._half_open_successes = restored.half_open_successes
                self._total_trips = restored.total_trips
                self._samples = list(restored.samples)

    @property
    def policy(self) -> CircuitBreakerPolicy:
        return self._policy

    @property
    def state(self) -> CircuitState:
        with self._lock:
            changed = self._refresh_locked(self._clock_fn())
            snap = self._build_snapshot_locked() if changed and self._store is not None else None
        if snap is not None and self._store is not None:
            self._store.save_circuit(snap)
        return self._state

    def _prune_samples_locked(self, now: float) -> None:
        cutoff = now - self._policy.window_seconds
        if self._samples and self._samples[0][0] < cutoff:
            self._samples = [(ts, ok) for ts, ok in self._samples if ts >= cutoff]

    def _refresh_locked(self, now: float) -> bool:
        self._prune_samples_locked(now)
        if self._state == "open" and self._opened_at is not None:
            if now - self._opened_at >= self._policy.recovery_timeout_seconds:
                self._state = "half_open"
                self._half_open_in_flight = 0
                self._half_open_successes = 0
                return True
        return False

    def _build_snapshot_locked(self) -> CircuitSnapshot:
        failures = sum(1 for _, ok in self._samples if not ok)
        return CircuitSnapshot(
            scope_id=self._scope_id,
            provider_name=self.provider_name,
            state=self._state,
            opened_at=self._opened_at,
            half_open_successes=self._half_open_successes,
            total_trips=self._total_trips,
            sample_count=len(self._samples),
            failure_count=failures,
            samples=list(self._samples),
        )

    def snapshot(self) -> CircuitSnapshot:
        with self._lock:
            self._refresh_locked(self._clock_fn())
            return self._build_snapshot_locked()

    def before_call(self) -> None:
        snap_to_persist: CircuitSnapshot | None = None
        with self._lock:
            now = self._clock_fn()
            changed = self._refresh_locked(now)
            if self._state == "open":
                elapsed = max(0.0, now - (self._opened_at if self._opened_at is not None else now))
                retry_after = max(0.0, self._policy.recovery_timeout_seconds - elapsed)
                raise ProviderCircuitOpenError(self.provider_name, retry_after_seconds=retry_after)
            if self._state == "half_open":
                if self._half_open_in_flight >= self._policy.half_open_max_calls:
                    raise ProviderCircuitOpenError(
                        self.provider_name,
                        retry_after_seconds=1.0,
                        message=f"Half-open probe limit reached for '{self.provider_name}'",
                    )
                self._half_open_in_flight += 1
            if changed and self._store is not None:
                snap_to_persist = self._build_snapshot_locked()
        if snap_to_persist is not None and self._store is not None:
            self._store.save_circuit(snap_to_persist)

    def record_success(self) -> None:
        with self._lock:
            now = self._clock_fn()
            self._refresh_locked(now)
            if self._state == "half_open":
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._half_open_successes += 1
                if self._half_open_successes >= self._policy.half_open_success_threshold:
                    self._state = "closed"
                    self._opened_at = None
                    self._half_open_in_flight = 0
                    self._half_open_successes = 0
                    self._samples.clear()
            else:
                self._samples.append((now, True))
                self._prune_samples_locked(now)
            snap = self._build_snapshot_locked() if self._store is not None else None
        if snap is not None and self._store is not None:
            self._store.save_circuit(snap)

    def record_failure(self, *, trips_circuit: bool = True) -> None:
        with self._lock:
            now = self._clock_fn()
            self._refresh_locked(now)
            if not trips_circuit:
                if self._state == "half_open":
                    self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                return

            if self._state == "half_open":
                self._state = "open"
                self._opened_at = now
                self._half_open_in_flight = 0
                self._half_open_successes = 0
                self._total_trips += 1
            else:
                self._samples.append((now, False))
                self._prune_samples_locked(now)
                sample_count = len(self._samples)
                failure_count = sum(1 for _, ok in self._samples if not ok)
                failure_rate = (failure_count / sample_count) if sample_count > 0 else 0.0
                if failure_count >= self._policy.failure_threshold or (
                    sample_count >= self._policy.min_samples and failure_rate >= self._policy.failure_rate_threshold
                ):
                    self._state = "open"
                    self._opened_at = now
                    self._half_open_in_flight = 0
                    self._half_open_successes = 0
                    self._total_trips += 1
            snap = self._build_snapshot_locked() if self._store is not None else None
        if snap is not None and self._store is not None:
            self._store.save_circuit(snap)


class TenantSpendGuard:
    """Rolling `1h` and `24h` integer-microdollar spend tracker and anomaly cap guard."""

    def __init__(
        self,
        *,
        policy: SpendGuardPolicy | None = None,
        clock_fn: Callable[[], float] = time.time,
        store: ProviderHealthStore | None = None,
        scope_id: str = "default",
    ) -> None:
        self._policy = policy or SpendGuardPolicy()
        self._clock_fn = clock_fn
        self._store = store
        self._scope_id = _validate_identifier(scope_id, "scope_id")
        self._lock = threading.Lock()
        self._entries: list[SpendLedgerEntry] = []
        if self._store is not None:
            cutoff = self._clock_fn() - 86_400.0
            self._entries = self._store.list_spend_entries(
                scope_id=self._scope_id,
                since_epoch=cutoff,
            )

    @property
    def policy(self) -> SpendGuardPolicy:
        return self._policy

    def _prune_locked(self, now: float) -> None:
        cutoff = now - 86_400.0
        if self._entries and self._entries[0].created_epoch < cutoff:
            self._entries = [e for e in self._entries if e.created_epoch >= cutoff]

    def _sum_locked(self, tenant_id: str, now: float, window_seconds: float) -> int:
        cutoff = now - window_seconds
        return sum(e.cost_micros for e in self._entries if e.tenant_id == tenant_id and e.created_epoch >= cutoff)

    def rolling_spend_micros(self, tenant_id: str, *, window: SpendWindow = "1h") -> int:
        tenant = _validate_identifier(tenant_id, "tenant_id")
        if window == "1h":
            seconds = 3_600.0
        elif window == "24h":
            seconds = 86_400.0
        else:
            raise ProviderFailoverError(f"Unsupported spend window: {window}", status_code=422)
        with self._lock:
            now = self._clock_fn()
            self._prune_locked(now)
            return self._sum_locked(tenant, now, seconds)

    def check_can_spend(self, tenant_id: str, estimated_cost_micros: int) -> None:
        tenant = _validate_identifier(tenant_id, "tenant_id")
        cost = _validate_micros(estimated_cost_micros, "estimated_cost_micros")
        if cost == 0:
            return
        with self._lock:
            now = self._clock_fn()
            self._prune_locked(now)
            spent_1h = self._sum_locked(tenant, now, 3_600.0)
            if spent_1h + cost > self._policy.hourly_limit_micros:
                raise TenantSpendCapExceededError(
                    tenant_id=tenant,
                    window="1h",
                    current_spend_micros=spent_1h,
                    estimated_cost_micros=cost,
                    limit_micros=self._policy.hourly_limit_micros,
                )
            spent_24h = self._sum_locked(tenant, now, 86_400.0)
            if spent_24h + cost > self._policy.daily_limit_micros:
                raise TenantSpendCapExceededError(
                    tenant_id=tenant,
                    window="24h",
                    current_spend_micros=spent_24h,
                    estimated_cost_micros=cost,
                    limit_micros=self._policy.daily_limit_micros,
                )

    def record_spend(
        self,
        tenant_id: str,
        cost_micros: int,
        *,
        provider_name: str,
        capability: str,
    ) -> SpendLedgerEntry:
        tenant = _validate_identifier(tenant_id, "tenant_id")
        provider = _validate_identifier(provider_name, "provider_name")
        cap = _validate_identifier(capability, "capability")
        cost = _validate_micros(cost_micros, "cost_micros")
        with self._lock:
            now = self._clock_fn()
            self._prune_locked(now)
            entry = SpendLedgerEntry(
                entry_id=f"sp_{uuid.uuid4().hex}",
                scope_id=self._scope_id,
                tenant_id=tenant,
                provider_name=provider,
                capability=cap,
                cost_micros=cost,
                created_epoch=now,
            )
            self._entries.append(entry)
        if self._store is not None:
            self._store.append_spend(entry, scope_id=self._scope_id)
        return entry


class ProviderCandidate[P]:
    """Configured provider entry inside a prioritized failover chain."""

    def __init__(
        self,
        provider: P,
        *,
        estimated_cost_micros: int = 0,
        max_retries: int = 2,
        base_backoff_seconds: float = 0.25,
        max_backoff_seconds: float = 10.0,
        circuit_breaker: ProviderCircuitBreaker | None = None,
    ) -> None:
        raw_name = getattr(provider, "name", "")
        provider_name = _validate_identifier(str(raw_name), "provider.name")
        cost = _validate_micros(estimated_cost_micros, "estimated_cost_micros")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ProviderFailoverError("max_retries must be an integer >= 0")
        if base_backoff_seconds < 0.0 or max_backoff_seconds < 0.0:
            raise ProviderFailoverError("backoff seconds must be >= 0")

        self.provider: P = provider
        self.provider_name: str = provider_name
        self.estimated_cost_micros: int = cost
        self.max_retries: int = max_retries
        self.base_backoff_seconds: float = float(base_backoff_seconds)
        self.max_backoff_seconds: float = float(max_backoff_seconds)
        self.circuit_breaker: ProviderCircuitBreaker = circuit_breaker or ProviderCircuitBreaker(provider_name)


def _compute_jittered_backoff(
    provider_name: str,
    attempt_index: int,
    base_backoff_seconds: float,
    max_backoff_seconds: float,
) -> float:
    if base_backoff_seconds <= 0.0 or max_backoff_seconds <= 0.0:
        return 0.0
    exp_delay = min(max_backoff_seconds, base_backoff_seconds * (2**attempt_index))
    digest = hashlib.blake2b(f"{provider_name}:{attempt_index}".encode(), digest_size=4).digest()
    fraction = int.from_bytes(digest, "big") / 0xFFFFFFFF
    # Deterministic [0.75, 1.0] multiplier avoids thundering herds and satisfies S311.
    jitter_multiplier = 0.75 + (0.25 * fraction)
    return min(max_backoff_seconds, exp_delay * jitter_multiplier)


class _BaseFailoverChain[P]:
    """Shared execution engine for `ScriptProvider`, `TTSProvider`, and `MediaProvider` chains."""

    _capability: ProviderCapability

    def __init__(
        self,
        candidates: Sequence[ProviderCandidate[P]],
        *,
        name: str | None = None,
        spend_guard: TenantSpendGuard | None = None,
        store: ProviderHealthStore | None = None,
        scope_id: str = "default",
        tenant_id: str = "default",
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        if not candidates:
            raise ProviderFailoverError("Failover chain requires at least one ProviderCandidate")
        self._candidates: tuple[ProviderCandidate[P], ...] = tuple(candidates)
        default_name = f"failover-{self._capability}({'->'.join(c.provider_name for c in self._candidates)})"
        self.name: str = name or default_name
        self._spend_guard = spend_guard
        self._store = store
        self._scope_id = _validate_identifier(scope_id, "scope_id")
        self._tenant_id = _validate_identifier(tenant_id, "tenant_id")
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self._receipt_lock = threading.Lock()
        self._last_receipt: FailoverCallReceipt | None = None

    @property
    def last_receipt(self) -> FailoverCallReceipt | None:
        with self._receipt_lock:
            return self._last_receipt

    def _has_free_candidate_from(self, start_index: int) -> bool:
        return any(c.estimated_cost_micros == 0 for c in self._candidates[start_index:])

    def _execute_chain[R](
        self,
        invoke_fn: Callable[[P], R],
        *,
        before_attempt_fn: Callable[[], object] | None = None,
        cleanup_failed_attempt_fn: Callable[[object], None] | None = None,
        validate_result_fn: Callable[[R], None] | None = None,
    ) -> R:
        attempts: list[AttemptRecord] = []
        last_exc: BaseException | None = None

        for idx, candidate in enumerate(self._candidates):
            if self._spend_guard is not None and candidate.estimated_cost_micros > 0:
                try:
                    self._spend_guard.check_can_spend(self._tenant_id, candidate.estimated_cost_micros)
                except TenantSpendCapExceededError as cap_err:
                    attempts.append(
                        AttemptRecord(
                            provider_name=candidate.provider_name,
                            attempt_number=0,
                            outcome="skipped_spend_cap",
                            category="spend_cap",
                            status_code=429,
                            backoff_seconds=0.0,
                            detail=str(cap_err),
                        )
                    )
                    if self._spend_guard.policy.allow_free_fallback_on_cap and self._has_free_candidate_from(idx + 1):
                        last_exc = cap_err
                        continue
                    raise

            for attempt_idx in range(candidate.max_retries + 1):
                try:
                    candidate.circuit_breaker.before_call()
                except ProviderCircuitOpenError as open_err:
                    attempts.append(
                        AttemptRecord(
                            provider_name=candidate.provider_name,
                            attempt_number=attempt_idx + 1,
                            outcome="skipped_circuit_open",
                            category="circuit_open",
                            status_code=503,
                            backoff_seconds=0.0,
                            detail=str(open_err),
                        )
                    )
                    last_exc = open_err
                    break

                token = before_attempt_fn() if before_attempt_fn is not None else None
                try:
                    result = invoke_fn(candidate.provider)
                    if validate_result_fn is not None:
                        validate_result_fn(result)
                except Exception as exc:
                    if cleanup_failed_attempt_fn is not None:
                        cleanup_failed_attempt_fn(token)
                    cls = classify_provider_failure(
                        exc,
                        now_epoch=self._clock_fn(),
                        max_backoff_seconds=candidate.max_backoff_seconds,
                    )
                    candidate.circuit_breaker.record_failure(trips_circuit=cls.trips_circuit)

                    can_retry = (
                        cls.retryable
                        and attempt_idx < candidate.max_retries
                        and candidate.circuit_breaker.state != "open"
                    )
                    if can_retry:
                        delay = (
                            cls.retry_after_seconds
                            if cls.retry_after_seconds is not None
                            else _compute_jittered_backoff(
                                candidate.provider_name,
                                attempt_idx,
                                candidate.base_backoff_seconds,
                                candidate.max_backoff_seconds,
                            )
                        )
                        attempts.append(
                            AttemptRecord(
                                provider_name=candidate.provider_name,
                                attempt_number=attempt_idx + 1,
                                outcome="retried",
                                category=cls.category,
                                status_code=cls.status_code,
                                backoff_seconds=delay,
                                detail=cls.reason,
                            )
                        )
                        if delay > 0.0:
                            self._sleep_fn(delay)
                        continue

                    attempts.append(
                        AttemptRecord(
                            provider_name=candidate.provider_name,
                            attempt_number=attempt_idx + 1,
                            outcome="failed",
                            category=cls.category,
                            status_code=cls.status_code,
                            backoff_seconds=0.0,
                            detail=cls.reason,
                        )
                    )
                    last_exc = exc
                    if not cls.failover_eligible:
                        raise
                    break

                candidate.circuit_breaker.record_success()
                attempts.append(
                    AttemptRecord(
                        provider_name=candidate.provider_name,
                        attempt_number=attempt_idx + 1,
                        outcome="succeeded",
                        category=None,
                        status_code=200,
                        backoff_seconds=0.0,
                        detail="ok",
                    )
                )
                charged = candidate.estimated_cost_micros
                if self._spend_guard is not None and charged > 0:
                    self._spend_guard.record_spend(
                        self._tenant_id,
                        charged,
                        provider_name=candidate.provider_name,
                        capability=self._capability,
                    )
                receipt = FailoverCallReceipt(
                    call_id=f"fc_{uuid.uuid4().hex}",
                    scope_id=self._scope_id,
                    tenant_id=self._tenant_id,
                    capability=self._capability,
                    selected_provider=candidate.provider_name,
                    attempts=attempts,
                    degraded_to_fallback=idx > 0,
                    charged_cost_micros=charged,
                    circuit_states={c.provider_name: c.circuit_breaker.state for c in self._candidates},
                )
                with self._receipt_lock:
                    self._last_receipt = receipt
                if self._store is not None:
                    self._store.save_call_receipt(receipt, scope_id=self._scope_id)
                return result

        if last_exc is not None:
            raise last_exc
        raise ProviderFailoverError("All provider candidates exhausted")


class FailoverScriptProvider(_BaseFailoverChain[ScriptProvider]):
    """`ScriptProvider`-compatible wrapper executing a prioritized LLM failover chain."""

    _capability: ProviderCapability = "script"

    def generate(self, topic: str, style: str | None = None) -> Script:
        def _validate_script(script: Script) -> None:
            if not script.sentences:
                raise ProviderError("Script provider returned empty sentences", retryable=True)

        return self._execute_chain(
            lambda provider: provider.generate(topic, style=style),
            validate_result_fn=_validate_script,
        )


class FailoverTTSProvider(_BaseFailoverChain[TTSProvider]):
    """`TTSProvider`-compatible wrapper with partial audio cleanup across retries/failovers."""

    _capability: ProviderCapability = "tts"

    def synthesize(self, text: str, out_path: Path) -> Path:
        target = Path(out_path)
        if target.is_symlink() or target.parent.is_symlink():
            raise ProviderFailoverError("Refusing symlinked TTS output path")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_sibling = target.with_suffix(target.suffix + ".tmp")

        def _before_attempt() -> set[Path]:
            return set(target.parent.iterdir()) if target.parent.exists() else set()

        def _cleanup_failed(snapshot_obj: object) -> None:
            pre_existing = snapshot_obj if isinstance(snapshot_obj, set) else set()
            if target.exists() and not target.is_symlink():
                target.unlink(missing_ok=True)
            if tmp_sibling.exists() and not tmp_sibling.is_symlink():
                tmp_sibling.unlink(missing_ok=True)
            if target.parent.exists() and not target.parent.is_symlink():
                for entry in target.parent.iterdir():
                    if entry not in pre_existing and not entry.is_symlink() and entry.is_file():
                        entry.unlink(missing_ok=True)

        def _validate_audio(returned_path: Path) -> None:
            resolved = Path(returned_path)
            if resolved.is_symlink() or not resolved.is_file() or resolved.stat().st_size <= 0:
                raise ProviderError("TTS provider produced missing or empty output file", retryable=True)

        return self._execute_chain(
            lambda provider: provider.synthesize(text, target),
            before_attempt_fn=_before_attempt,
            cleanup_failed_attempt_fn=_cleanup_failed,
            validate_result_fn=_validate_audio,
        )


class FailoverMediaProvider(_BaseFailoverChain[MediaProvider]):
    """`MediaProvider`-compatible wrapper preserving sibling scene files on partial failure."""

    _capability: ProviderCapability = "media"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        directory = Path(out_dir)
        if directory.is_symlink():
            raise ProviderFailoverError("Refusing symlinked media output directory")
        directory.mkdir(parents=True, exist_ok=True)

        def _before_attempt() -> set[Path]:
            return set(directory.iterdir())

        def _cleanup_failed(snapshot_obj: object) -> None:
            pre_existing = snapshot_obj if isinstance(snapshot_obj, set) else set()
            if directory.exists() and not directory.is_symlink():
                for entry in directory.iterdir():
                    if entry not in pre_existing and not entry.is_symlink() and entry.is_file():
                        entry.unlink(missing_ok=True)

        def _validate_media(media_res: MediaResult) -> None:
            asset = Path(media_res.path)
            if asset.is_symlink() or not asset.is_file() or asset.stat().st_size <= 0:
                raise ProviderError("Media provider produced missing or empty asset", retryable=True)

        return self._execute_chain(
            lambda provider: provider.fetch(query, index, directory, width, height),
            before_attempt_fn=_before_attempt,
            cleanup_failed_attempt_fn=_cleanup_failed,
            validate_result_fn=_validate_media,
        )


__all__ = [
    "AttemptOutcome",
    "AttemptRecord",
    "CircuitBreakerPolicy",
    "CircuitSnapshot",
    "CircuitState",
    "FailoverCallReceipt",
    "FailoverMediaProvider",
    "FailoverScriptProvider",
    "FailoverTTSProvider",
    "FailureCategory",
    "FailureClassification",
    "ProviderCandidate",
    "ProviderCapability",
    "ProviderCircuitBreaker",
    "ProviderCircuitOpenError",
    "ProviderFailoverError",
    "ProviderHealthNotFoundError",
    "ProviderHealthStore",
    "SpendGuardPolicy",
    "SpendLedgerEntry",
    "SpendWindow",
    "TenantSpendCapExceededError",
    "TenantSpendGuard",
    "classify_provider_failure",
]
