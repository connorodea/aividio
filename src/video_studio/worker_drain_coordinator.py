"""Graceful `SIGTERM` worker drain state machine and epoch-fenced lease handoff coordinator.

Coordinates zero-dropped-render rolling deploys and spot-instance evictions by:
1. Enforcing fleet minimum capacity quorums before cordoning workers (`409` on breach)
   and rejecting new job admissions on non-`ACTIVE` nodes (`503`, `retry_on_healthy_worker=True`).
2. Planning `FINISH_BEFORE_DEADLINE` vs `CHECKPOINT_AND_HANDOFF` actions under a
   `TerminationGracePeriod` minus a mandatory `>= 10s` flush safety margin.
3. Atomically fencing `lease_epoch -> lease_epoch + 1` inside SQLite WAL `BEGIN IMMEDIATE`
   so late writes from draining workers fail with `409 StaleWorkerLeaseError` and
   replacement workers resume without burning user retry budgets.
4. Issuing HMAC-SHA256 `DrainClearanceReceipt` proofs once `active_inflight_leases == 0`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

WorkerLifecycleState = Literal[
    "ACTIVE",
    "CORDONED_DRAINING",
    "HANDOFF_FLUSHING",
    "DRAINED_SAFE_TO_STOP",
    "FORCED_DEADLINE_EXPIRED",
]

LeaseDrainActionKind = Literal[
    "FINISH_BEFORE_DEADLINE",
    "CHECKPOINT_AND_HANDOFF",
]

LeaseRowStatus = Literal[
    "RUNNING",
    "QUEUED_FOR_HANDOFF",
    "COMPLETED",
]

MIN_FLUSH_SAFETY_MARGIN_S: float = 10.0
MAX_FLEET_DRAINING_RATIO_CAP: float = 0.34
DEFAULT_NEAR_DONE_STAGE_S: float = 25.0
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class WorkerDrainError(Exception):
    """Base typed error for worker drain and lease handoff coordination."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class WorkerDrainValidationError(WorkerDrainError):
    """Raised on invalid drain parameters, unsafe paths, premature drain, or receipt tamper (HTTP 422)."""

    status_code: int = 422


class WorkerDrainNotFoundError(WorkerDrainError):
    """Raised when a worker or lease does not exist within the tenant/cluster boundary (HTTP 404)."""

    status_code: int = 404


class DrainQuorumViolationError(WorkerDrainError):
    """Raised when cordoning a worker violates `min_active_workers` or max draining pct (HTTP 409)."""

    status_code: int = 409


class DrainIdempotencyConflictError(WorkerDrainError):
    """Raised when an idempotency key is replayed with mismatched drain parameters (HTTP 409)."""

    status_code: int = 409


class StaleWorkerLeaseError(WorkerDrainError):
    """Raised when a fenced/old worker attempts to mutate or complete a handed-off lease (HTTP 409)."""

    status_code: int = 409


class WorkerCordonedError(WorkerDrainError):
    """Raised when a job claim targets a non-`ACTIVE` worker node (HTTP 503)."""

    status_code: int = 503

    def __init__(self, message: str, *, retry_on_healthy_worker: bool = True) -> None:
        super().__init__(message, status_code=503)
        self.retry_on_healthy_worker = retry_on_healthy_worker


class DrainSigningKey:
    """HMAC-SHA256 signing key container with redacted `repr` and `str` outputs."""

    __slots__ = ("_key_id", "_raw_bytes")

    def __init__(self, *, key_id: str, raw_bytes: bytes) -> None:
        clean_id = key_id.strip()
        if not clean_id:
            raise WorkerDrainValidationError("Signing key_id must be non-empty.")
        if len(raw_bytes) < 16:
            raise WorkerDrainValidationError("Signing key material must be at least 16 bytes.")
        self._key_id = clean_id
        self._raw_bytes = bytes(raw_bytes)

    @classmethod
    def from_raw_bytes(cls, *, key_id: str, raw_key: bytes) -> DrainSigningKey:
        return cls(key_id=key_id, raw_bytes=raw_key)

    @property
    def key_id(self) -> str:
        return self._key_id

    def sign_bytes(self, payload: bytes) -> str:
        return hmac.new(self._raw_bytes, payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"DrainSigningKey(key_id={self._key_id!r}, key_material='***REDACTED***')"

    def __str__(self) -> str:
        return f"DrainSigningKey(key_id={self._key_id}, key_material=***REDACTED***)"


class FleetQuorumPolicy(BaseModel):
    """Cluster quorum policy guarding rolling deployments from simultaneous capacity collapse."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_active_workers: int = 2
    max_concurrent_draining_pct: float = 0.34
    flush_safety_margin_s: float = 10.0
    near_done_stage_threshold_s: float = DEFAULT_NEAR_DONE_STAGE_S

    @field_validator("min_active_workers")
    @classmethod
    def _check_min_active(cls, v: int) -> int:
        if v < 1:
            raise WorkerDrainValidationError("min_active_workers must be >= 1.")
        return v

    @field_validator("max_concurrent_draining_pct")
    @classmethod
    def _check_draining_pct(cls, v: float) -> float:
        if v <= 0.0 or v > MAX_FLEET_DRAINING_RATIO_CAP:
            raise WorkerDrainValidationError(
                f"max_concurrent_draining_pct must be in (0.0, {MAX_FLEET_DRAINING_RATIO_CAP}]."
            )
        return v

    @field_validator("flush_safety_margin_s")
    @classmethod
    def _check_margin(cls, v: float) -> float:
        if v < MIN_FLUSH_SAFETY_MARGIN_S:
            raise WorkerDrainValidationError(f"flush_safety_margin_s must be >= {MIN_FLUSH_SAFETY_MARGIN_S}s.")
        return v

    @field_validator("near_done_stage_threshold_s")
    @classmethod
    def _check_near_done(cls, v: float) -> float:
        if v <= 0.0:
            raise WorkerDrainValidationError("near_done_stage_threshold_s must be > 0.")
        return v


class WorkerNodeRecord(BaseModel):
    """Point-in-time lifecycle snapshot of a cluster render worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, max_length=128)
    cluster_id: str = Field(min_length=1, max_length=128)
    worker_id: str = Field(min_length=1, max_length=128)
    state: WorkerLifecycleState
    registered_at_ts: float = Field(ge=0.0)
    sigterm_ts: float | None = None
    grace_period_s: float | None = None
    termination_deadline_ts: float | None = None
    drain_reason: str | None = None


class InflightJobSpec(BaseModel):
    """Input descriptor when admitting a render stage onto an `ACTIVE` worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str = Field(min_length=1, max_length=128)
    attempt_count: int = Field(ge=0)
    current_stage_index: int = Field(ge=0)
    stage_name: str = Field(min_length=1, max_length=128)
    is_preemptible: bool = True
    estimated_remaining_stage_s: float = Field(ge=0.0)
    completed_stage_artifact_sha256s: tuple[str, ...] = ()

    @field_validator("completed_stage_artifact_sha256s")
    @classmethod
    def _validate_digests(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for item in v:
            low = item.strip().lower()
            if not _HEX_SHA256_RE.match(low):
                raise WorkerDrainValidationError(f"Invalid SHA-256 artifact digest: '{item}'.")
            normalized.append(low)
        return tuple(normalized)


class ActiveStageLease(BaseModel):
    """Epoch-fenced stage lease owned by a render worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    cluster_id: str
    job_id: str
    worker_id: str
    lease_epoch: int = Field(ge=1)
    lease_handle: str = Field(min_length=8)
    attempt_count: int = Field(ge=0)
    current_stage_index: int = Field(ge=0)
    stage_name: str
    is_preemptible: bool
    estimated_remaining_stage_s: float = Field(ge=0.0)
    completed_stage_artifact_sha256s: tuple[str, ...] = ()
    status: LeaseRowStatus = "RUNNING"

    @property
    def lease_token(self) -> str:
        return self.lease_handle


class LeaseDrainDecision(BaseModel):
    """Per-job drain decision computed from remaining grace budget and stage preemptibility."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    lease_epoch: int = Field(ge=1)
    stage_name: str
    estimated_remaining_stage_s: float = Field(ge=0.0)
    action: LeaseDrainActionKind
    finish_by_ts: float | None = None
    resume_from_stage_index: int | None = None
    completed_stage_artifact_sha256s: tuple[str, ...] = ()
    preserve_retry_budget: bool = True


class WorkerDrainPlan(BaseModel):
    """Complete `SIGTERM` drain plan for all in-flight stage leases on a cordoned worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str
    cluster_id: str
    worker_id: str
    sigterm_ts: float
    grace_period_s: float
    flush_safety_margin_s: float
    termination_deadline_ts: float
    available_grace_s: float
    decisions: tuple[LeaseDrainDecision, ...] = ()


class LeaseHandoffTicket(BaseModel):
    """Fenced checkpoint handoff record awaiting pickup by a healthy `ACTIVE` worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    handoff_id: str
    tenant_id: str
    cluster_id: str
    job_id: str
    previous_worker_id: str
    previous_lease_epoch: int = Field(ge=1)
    fenced_lease_epoch: int = Field(ge=2)
    attempt_count: int = Field(ge=0)
    resume_from_stage_index: int = Field(ge=0)
    completed_stage_artifact_sha256s: tuple[str, ...] = ()
    checkpoint_sha256: str = Field(min_length=64, max_length=64)
    preserve_retry_budget: bool = True
    handoff_ts: float = Field(ge=0.0)


class DrainClearanceReceipt(BaseModel):
    """Tamper-evident HMAC-SHA256 clearance receipt proving safe worker process exit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    cluster_id: str
    worker_id: str
    final_state: Literal["DRAINED_SAFE_TO_STOP"] = "DRAINED_SAFE_TO_STOP"
    safe_to_terminate_process: Literal[True] = True
    active_inflight_leases: Literal[0] = 0
    completed_before_deadline_count: int = Field(ge=0)
    handed_off_lease_count: int = Field(ge=0)
    finalized_at_ts: float = Field(ge=0.0)
    key_id: str = Field(min_length=1, max_length=128)
    signature_hex: str = Field(min_length=64, max_length=64)


def _compute_checkpoint_sha256(
    *,
    tenant_id: str,
    cluster_id: str,
    job_id: str,
    fenced_lease_epoch: int,
    resume_from_stage_index: int,
    completed_stage_artifact_sha256s: tuple[str, ...],
) -> str:
    canonical = json.dumps(
        {
            "artifacts": list(completed_stage_artifact_sha256s),
            "cluster_id": cluster_id,
            "fenced_lease_epoch": fenced_lease_epoch,
            "job_id": job_id,
            "resume_from_stage_index": resume_from_stage_index,
            "tenant_id": tenant_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _receipt_canonical_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    cluster_id: str,
    worker_id: str,
    final_state: str,
    safe_to_terminate_process: bool,
    active_inflight_leases: int,
    completed_before_deadline_count: int,
    handed_off_lease_count: int,
    finalized_at_ts: float,
    key_id: str,
) -> bytes:
    payload = {
        "active_inflight_leases": active_inflight_leases,
        "cluster_id": cluster_id,
        "completed_before_deadline_count": completed_before_deadline_count,
        "final_state": final_state,
        "finalized_at_ts": round(finalized_at_ts, 6),
        "handed_off_lease_count": handed_off_lease_count,
        "key_id": key_id,
        "receipt_id": receipt_id,
        "safe_to_terminate_process": safe_to_terminate_process,
        "tenant_id": tenant_id,
        "worker_id": worker_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_drain_clearance_receipt(
    receipt: DrainClearanceReceipt,
    *,
    signing_key: DrainSigningKey,
) -> bool:
    """Verify HMAC-SHA256 integrity of a `DrainClearanceReceipt` or raise `422`."""
    if receipt.key_id != signing_key.key_id:
        raise WorkerDrainValidationError("DrainClearanceReceipt key_id mismatch.")
    if not receipt.safe_to_terminate_process or receipt.active_inflight_leases != 0:
        raise WorkerDrainValidationError("DrainClearanceReceipt violates zero-inflight invariant.")

    expected = signing_key.sign_bytes(
        _receipt_canonical_bytes(
            receipt_id=receipt.receipt_id,
            tenant_id=receipt.tenant_id,
            cluster_id=receipt.cluster_id,
            worker_id=receipt.worker_id,
            final_state=receipt.final_state,
            safe_to_terminate_process=receipt.safe_to_terminate_process,
            active_inflight_leases=receipt.active_inflight_leases,
            completed_before_deadline_count=receipt.completed_before_deadline_count,
            handed_off_lease_count=receipt.handed_off_lease_count,
            finalized_at_ts=receipt.finalized_at_ts,
            key_id=receipt.key_id,
        )
    )
    if not hmac.compare_digest(receipt.signature_hex, expected):
        raise WorkerDrainValidationError("DrainClearanceReceipt HMAC verification failed.")
    return True


def _validate_safe_sqlite_path(db_path: Path) -> Path:
    raw = Path(db_path)
    if raw.is_symlink():
        raise WorkerDrainValidationError(f"Symlink SQLite database path is forbidden: {raw}")

    probe = raw if raw.is_absolute() else (Path.cwd() / raw)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise WorkerDrainValidationError(
                    f"Symlink directory component in SQLite path is forbidden: {candidate}"
                )

    probe.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags, 0o600)
    except OSError as exc:
        raise WorkerDrainValidationError(f"Unsafe or inaccessible SQLite path: {probe}") from exc
    os.close(fd)
    return probe


class WorkerDrainStore:
    """SQLite WAL state store for worker cordoning, epoch-fenced leases, and drain receipts."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = _validate_safe_sqlite_path(Path(db_path))
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        _validate_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worker_nodes (
                        tenant_id TEXT NOT NULL,
                        cluster_id TEXT NOT NULL,
                        worker_id TEXT NOT NULL,
                        state TEXT NOT NULL,
                        registered_at_ts REAL NOT NULL,
                        sigterm_ts REAL,
                        grace_period_s REAL,
                        termination_deadline_ts REAL,
                        drain_reason TEXT,
                        completed_before_deadline_count INTEGER NOT NULL DEFAULT 0,
                        handed_off_lease_count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (tenant_id, cluster_id, worker_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worker_cordon_idempotency (
                        tenant_id TEXT NOT NULL,
                        cluster_id TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        worker_id TEXT NOT NULL,
                        payload_sha256 TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, cluster_id, idempotency_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS stage_leases (
                        tenant_id TEXT NOT NULL,
                        cluster_id TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        worker_id TEXT,
                        lease_epoch INTEGER NOT NULL,
                        lease_handle TEXT NOT NULL,
                        attempt_count INTEGER NOT NULL,
                        current_stage_index INTEGER NOT NULL,
                        stage_name TEXT NOT NULL,
                        is_preemptible INTEGER NOT NULL,
                        estimated_remaining_stage_s REAL NOT NULL,
                        artifacts_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        checkpoint_sha256 TEXT,
                        previous_worker_id TEXT,
                        PRIMARY KEY (tenant_id, cluster_id, job_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS drain_clearance_receipts (
                        receipt_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        cluster_id TEXT NOT NULL,
                        worker_id TEXT NOT NULL,
                        receipt_json TEXT NOT NULL,
                        UNIQUE (tenant_id, cluster_id, worker_id)
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, str | int]:
        """Inspect SQLite connection pragmas (`WAL`, `busy_timeout=5000`, `foreign_keys=1`)."""
        with closing(self._connect()) as conn:
            j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            b_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            f_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        return {
            "journal_mode": j_mode,
            "busy_timeout": b_timeout,
            "foreign_keys": f_keys,
        }

    def register_worker(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        registered_at_ts: float,
    ) -> WorkerNodeRecord:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()
        if not clean_tenant or not clean_cluster or not clean_worker:
            raise WorkerDrainValidationError("tenant_id, cluster_id, and worker_id must be non-empty.")
        if registered_at_ts < 0.0:
            raise WorkerDrainValidationError("registered_at_ts must be >= 0.")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO worker_nodes (
                        tenant_id, cluster_id, worker_id, state, registered_at_ts
                    ) VALUES (?, ?, ?, 'ACTIVE', ?)
                    ON CONFLICT(tenant_id, cluster_id, worker_id) DO NOTHING
                    """,
                    (clean_tenant, clean_cluster, clean_worker, registered_at_ts),
                )
                row = conn.execute(
                    """
                    SELECT tenant_id, cluster_id, worker_id, state, registered_at_ts,
                           sigterm_ts, grace_period_s, termination_deadline_ts, drain_reason
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return self._row_to_worker(row)

    def get_worker_node(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
    ) -> WorkerNodeRecord:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT tenant_id, cluster_id, worker_id, state, registered_at_ts,
                       sigterm_ts, grace_period_s, termination_deadline_ts, drain_reason
                FROM worker_nodes
                WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                """,
                (tenant_id.strip(), cluster_id.strip(), worker_id.strip()),
            ).fetchone()
        if row is None:
            raise WorkerDrainNotFoundError(
                f"Worker '{worker_id}' not found in cluster '{cluster_id}' for tenant '{tenant_id}'."
            )
        return self._row_to_worker(row)

    def list_inflight_leases_for_worker(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
    ) -> list[ActiveStageLease]:
        with closing(self._connect()) as conn:
            w_row = conn.execute(
                "SELECT 1 FROM worker_nodes WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?",
                (tenant_id.strip(), cluster_id.strip(), worker_id.strip()),
            ).fetchone()
            if w_row is None:
                raise WorkerDrainNotFoundError(f"Worker '{worker_id}' not found.")

            rows = conn.execute(
                """
                SELECT tenant_id, cluster_id, job_id, worker_id, lease_epoch, lease_handle,
                       attempt_count, current_stage_index, stage_name, is_preemptible,
                       estimated_remaining_stage_s, artifacts_json, status
                FROM stage_leases
                WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ? AND status = 'RUNNING'
                ORDER BY job_id ASC
                """,
                (tenant_id.strip(), cluster_id.strip(), worker_id.strip()),
            ).fetchall()
        return [self._row_to_lease(r) for r in rows]

    def cordon_worker(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        sigterm_ts: float,
        grace_period_s: float,
        drain_reason: str,
        policy: FleetQuorumPolicy,
        idempotency_key: str,
    ) -> WorkerNodeRecord:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()
        clean_reason = drain_reason.strip()
        clean_idem = idempotency_key.strip()
        if not clean_reason or not clean_idem:
            raise WorkerDrainValidationError("drain_reason and idempotency_key must be non-empty.")
        if sigterm_ts < 0.0 or grace_period_s <= policy.flush_safety_margin_s:
            raise WorkerDrainValidationError(
                "grace_period_s must exceed flush_safety_margin_s and sigterm_ts must be >= 0."
            )

        payload_digest = hashlib.sha256(
            json.dumps(
                {
                    "cluster_id": clean_cluster,
                    "drain_reason": clean_reason,
                    "grace_period_s": round(grace_period_s, 6),
                    "max_concurrent_draining_pct": round(policy.max_concurrent_draining_pct, 6),
                    "min_active_workers": policy.min_active_workers,
                    "sigterm_ts": round(sigterm_ts, 6),
                    "tenant_id": clean_tenant,
                    "worker_id": clean_worker,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                idem_row = conn.execute(
                    """
                    SELECT worker_id, payload_sha256
                    FROM worker_cordon_idempotency
                    WHERE tenant_id = ? AND cluster_id = ? AND idempotency_key = ?
                    """,
                    (clean_tenant, clean_cluster, clean_idem),
                ).fetchone()
                if idem_row is not None:
                    if str(idem_row["payload_sha256"]) != payload_digest:
                        conn.execute("ROLLBACK")
                        raise DrainIdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' already used with different cordon parameters."
                        )
                    w_row = conn.execute(
                        """
                        SELECT tenant_id, cluster_id, worker_id, state, registered_at_ts,
                               sigterm_ts, grace_period_s, termination_deadline_ts, drain_reason
                        FROM worker_nodes
                        WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                        """,
                        (clean_tenant, clean_cluster, clean_worker),
                    ).fetchone()
                    conn.execute("COMMIT")
                    return self._row_to_worker(w_row)

                fleet_rows = conn.execute(
                    """
                    SELECT worker_id, state
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ?
                    """,
                    (clean_tenant, clean_cluster),
                ).fetchall()

                target_state: str | None = None
                for fr in fleet_rows:
                    if str(fr["worker_id"]) == clean_worker:
                        target_state = str(fr["state"])
                        break
                if target_state is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(
                        f"Worker '{clean_worker}' not registered in cluster '{clean_cluster}'."
                    )
                if target_state != "ACTIVE":
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        f"Worker '{clean_worker}' cannot transition to CORDONED_DRAINING from '{target_state}'."
                    )

                total_fleet = len(fleet_rows)
                active_after = sum(
                    1 for fr in fleet_rows if str(fr["worker_id"]) != clean_worker and str(fr["state"]) == "ACTIVE"
                )
                draining_after = (
                    sum(1 for fr in fleet_rows if str(fr["state"]) in ("CORDONED_DRAINING", "HANDOFF_FLUSHING")) + 1
                )
                draining_ratio = draining_after / float(max(1, total_fleet))

                if active_after < policy.min_active_workers or draining_ratio > policy.max_concurrent_draining_pct:
                    conn.execute("ROLLBACK")
                    raise DrainQuorumViolationError(
                        f"Cordoning '{clean_worker}' violates fleet quorum "
                        f"(active_after={active_after}, min_active={policy.min_active_workers}, "
                        f"draining_ratio={draining_ratio:.3f}, max_pct={policy.max_concurrent_draining_pct:.3f})."
                    )

                deadline_ts = sigterm_ts + grace_period_s
                conn.execute(
                    """
                    UPDATE worker_nodes
                    SET state = 'CORDONED_DRAINING',
                        sigterm_ts = ?,
                        grace_period_s = ?,
                        termination_deadline_ts = ?,
                        drain_reason = ?
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (
                        sigterm_ts,
                        grace_period_s,
                        deadline_ts,
                        clean_reason,
                        clean_tenant,
                        clean_cluster,
                        clean_worker,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO worker_cordon_idempotency (
                        tenant_id, cluster_id, idempotency_key, worker_id, payload_sha256
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (clean_tenant, clean_cluster, clean_idem, clean_worker, payload_digest),
                )
                updated_row = conn.execute(
                    """
                    SELECT tenant_id, cluster_id, worker_id, state, registered_at_ts,
                           sigterm_ts, grace_period_s, termination_deadline_ts, drain_reason
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return self._row_to_worker(updated_row)

    def admit_job(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        job: InflightJobSpec,
    ) -> ActiveStageLease:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                w_row = conn.execute(
                    "SELECT state FROM worker_nodes WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?",
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                if w_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Worker '{clean_worker}' not found in cluster '{clean_cluster}'.")
                w_state = str(w_row["state"])
                if w_state != "ACTIVE":
                    conn.execute("ROLLBACK")
                    raise WorkerCordonedError(
                        f"Worker '{clean_worker}' is in state '{w_state}' and refuses new job claims.",
                        retry_on_healthy_worker=True,
                    )

                fresh_handle = f"lse_{uuid4().hex}"
                artifacts_json = json.dumps(list(job.completed_stage_artifact_sha256s))
                conn.execute(
                    """
                    INSERT INTO stage_leases (
                        tenant_id, cluster_id, job_id, worker_id, lease_epoch, lease_handle,
                        attempt_count, current_stage_index, stage_name, is_preemptible,
                        estimated_remaining_stage_s, artifacts_json, status
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'RUNNING')
                    """,
                    (
                        clean_tenant,
                        clean_cluster,
                        job.job_id,
                        clean_worker,
                        fresh_handle,
                        job.attempt_count,
                        job.current_stage_index,
                        job.stage_name,
                        1 if job.is_preemptible else 0,
                        job.estimated_remaining_stage_s,
                        artifacts_json,
                    ),
                )
                row = conn.execute(
                    """
                    SELECT tenant_id, cluster_id, job_id, worker_id, lease_epoch, lease_handle,
                           attempt_count, current_stage_index, stage_name, is_preemptible,
                           estimated_remaining_stage_s, artifacts_json, status
                    FROM stage_leases
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, job.job_id),
                ).fetchone()
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise WorkerDrainValidationError(f"Job '{job.job_id}' already has a stage lease.") from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return self._row_to_lease(row)

    def complete_inflight_lease(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        job_id: str,
        lease_handle: str,
        lease_epoch: int,
        completed_at_ts: float,
    ) -> None:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()
        if completed_at_ts < 0.0:
            raise WorkerDrainValidationError("completed_at_ts must be >= 0.")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT worker_id, lease_epoch, lease_handle, status
                    FROM stage_leases
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, job_id.strip()),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Lease for job '{job_id}' not found.")

                if (
                    str(row["status"]) != "RUNNING"
                    or row["worker_id"] != clean_worker
                    or int(row["lease_epoch"]) != lease_epoch
                    or str(row["lease_handle"]) != lease_handle
                ):
                    conn.execute("ROLLBACK")
                    raise StaleWorkerLeaseError(
                        f"Stale or fenced lease presented by worker '{clean_worker}' for job '{job_id}' "
                        f"(presented_epoch={lease_epoch}, current_epoch={int(row['lease_epoch'])})."
                    )

                conn.execute(
                    """
                    UPDATE stage_leases
                    SET status = 'COMPLETED', estimated_remaining_stage_s = 0.0
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, job_id.strip()),
                )
                conn.execute(
                    """
                    UPDATE worker_nodes
                    SET completed_before_deadline_count = completed_before_deadline_count + 1
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def handoff_lease(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        job_id: str,
        lease_handle: str,
        lease_epoch: int,
        resume_from_stage_index: int,
        completed_stage_artifact_sha256s: tuple[str, ...],
        handoff_ts: float,
    ) -> LeaseHandoffTicket:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()
        clean_job = job_id.strip()
        if resume_from_stage_index < 0 or handoff_ts < 0.0:
            raise WorkerDrainValidationError("resume_from_stage_index and handoff_ts must be >= 0.")

        normalized_artifacts: list[str] = []
        for digest in completed_stage_artifact_sha256s:
            low = digest.strip().lower()
            if not _HEX_SHA256_RE.match(low):
                raise WorkerDrainValidationError(f"Invalid checkpoint artifact SHA-256: '{digest}'.")
            normalized_artifacts.append(low)
        artifact_tuple = tuple(normalized_artifacts)

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                w_row = conn.execute(
                    "SELECT state FROM worker_nodes WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?",
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                if w_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Worker '{clean_worker}' not found.")
                if str(w_row["state"]) not in ("CORDONED_DRAINING", "HANDOFF_FLUSHING"):
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        f"Worker '{clean_worker}' must be cordoned before handing off leases."
                    )

                l_row = conn.execute(
                    """
                    SELECT worker_id, lease_epoch, lease_handle, attempt_count, status
                    FROM stage_leases
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_job),
                ).fetchone()
                if l_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Lease for job '{clean_job}' not found.")

                if (
                    str(l_row["status"]) != "RUNNING"
                    or l_row["worker_id"] != clean_worker
                    or int(l_row["lease_epoch"]) != lease_epoch
                    or str(l_row["lease_handle"]) != lease_handle
                ):
                    conn.execute("ROLLBACK")
                    raise StaleWorkerLeaseError(
                        f"Stale lease on handoff for job '{clean_job}' from worker '{clean_worker}'."
                    )

                old_epoch = int(l_row["lease_epoch"])
                fenced_epoch = old_epoch + 1
                attempt_count = int(l_row["attempt_count"])
                checkpoint_digest = _compute_checkpoint_sha256(
                    tenant_id=clean_tenant,
                    cluster_id=clean_cluster,
                    job_id=clean_job,
                    fenced_lease_epoch=fenced_epoch,
                    resume_from_stage_index=resume_from_stage_index,
                    completed_stage_artifact_sha256s=artifact_tuple,
                )
                invalidated_handle = f"fenced_{uuid4().hex}"

                conn.execute(
                    """
                    UPDATE stage_leases
                    SET worker_id = NULL,
                        lease_epoch = ?,
                        lease_handle = ?,
                        current_stage_index = ?,
                        artifacts_json = ?,
                        status = 'QUEUED_FOR_HANDOFF',
                        checkpoint_sha256 = ?,
                        previous_worker_id = ?
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (
                        fenced_epoch,
                        invalidated_handle,
                        resume_from_stage_index,
                        json.dumps(list(artifact_tuple)),
                        checkpoint_digest,
                        clean_worker,
                        clean_tenant,
                        clean_cluster,
                        clean_job,
                    ),
                )
                conn.execute(
                    """
                    UPDATE worker_nodes
                    SET state = 'HANDOFF_FLUSHING',
                        handed_off_lease_count = handed_off_lease_count + 1
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return LeaseHandoffTicket(
            handoff_id=f"hoff_{uuid4().hex[:16]}",
            tenant_id=clean_tenant,
            cluster_id=clean_cluster,
            job_id=clean_job,
            previous_worker_id=clean_worker,
            previous_lease_epoch=old_epoch,
            fenced_lease_epoch=fenced_epoch,
            attempt_count=attempt_count,
            resume_from_stage_index=resume_from_stage_index,
            completed_stage_artifact_sha256s=artifact_tuple,
            checkpoint_sha256=checkpoint_digest,
            preserve_retry_budget=True,
            handoff_ts=handoff_ts,
        )

    def claim_handoff(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        replacement_worker_id: str,
        job_id: str,
        expected_checkpoint_sha256: str,
        claimed_at_ts: float,
    ) -> ActiveStageLease:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_replacement = replacement_worker_id.strip()
        clean_job = job_id.strip()
        if claimed_at_ts < 0.0:
            raise WorkerDrainValidationError("claimed_at_ts must be >= 0.")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                w_row = conn.execute(
                    "SELECT state FROM worker_nodes WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?",
                    (clean_tenant, clean_cluster, clean_replacement),
                ).fetchone()
                if w_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Replacement worker '{clean_replacement}' not found.")
                if str(w_row["state"]) != "ACTIVE":
                    conn.execute("ROLLBACK")
                    raise WorkerCordonedError(
                        f"Replacement worker '{clean_replacement}' is not ACTIVE.",
                        retry_on_healthy_worker=True,
                    )

                l_row = conn.execute(
                    """
                    SELECT status, checkpoint_sha256
                    FROM stage_leases
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_job),
                ).fetchone()
                if l_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Handed-off job '{clean_job}' not found.")
                if str(l_row["status"]) != "QUEUED_FOR_HANDOFF":
                    conn.execute("ROLLBACK")
                    raise StaleWorkerLeaseError(
                        f"Job '{clean_job}' is not queued for handoff (status={l_row['status']})."
                    )

                stored_ckpt = str(l_row["checkpoint_sha256"] or "")
                if not hmac.compare_digest(stored_ckpt, expected_checkpoint_sha256.strip().lower()):
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        f"Checkpoint SHA-256 mismatch when claiming handed-off job '{clean_job}'."
                    )

                replacement_handle = f"lse_{uuid4().hex}"
                conn.execute(
                    """
                    UPDATE stage_leases
                    SET worker_id = ?,
                        lease_handle = ?,
                        status = 'RUNNING'
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_replacement, replacement_handle, clean_tenant, clean_cluster, clean_job),
                )
                claimed_row = conn.execute(
                    """
                    SELECT tenant_id, cluster_id, job_id, worker_id, lease_epoch, lease_handle,
                           attempt_count, current_stage_index, stage_name, is_preemptible,
                           estimated_remaining_stage_s, artifacts_json, status
                    FROM stage_leases
                    WHERE tenant_id = ? AND cluster_id = ? AND job_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_job),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return self._row_to_lease(claimed_row)

    def mark_worker_deadline_expired(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        observed_at_ts: float,
    ) -> WorkerNodeRecord:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT state, termination_deadline_ts
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Worker '{clean_worker}' not found.")

                deadline = row["termination_deadline_ts"]
                if deadline is None or observed_at_ts < float(deadline):
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        "Cannot mark FORCED_DEADLINE_EXPIRED before termination_deadline_ts."
                    )

                conn.execute(
                    """
                    UPDATE worker_nodes
                    SET state = 'FORCED_DEADLINE_EXPIRED'
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                )
                updated = conn.execute(
                    """
                    SELECT tenant_id, cluster_id, worker_id, state, registered_at_ts,
                           sigterm_ts, grace_period_s, termination_deadline_ts, drain_reason
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return self._row_to_worker(updated)

    def finalize_worker_drain(
        self,
        *,
        tenant_id: str,
        cluster_id: str,
        worker_id: str,
        finalized_at_ts: float,
        signing_key: DrainSigningKey,
    ) -> DrainClearanceReceipt:
        clean_tenant = tenant_id.strip()
        clean_cluster = cluster_id.strip()
        clean_worker = worker_id.strip()
        if finalized_at_ts < 0.0:
            raise WorkerDrainValidationError("finalized_at_ts must be >= 0.")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_rec = conn.execute(
                    """
                    SELECT receipt_json
                    FROM drain_clearance_receipts
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                if existing_rec is not None:
                    conn.execute("COMMIT")
                    return DrainClearanceReceipt.model_validate_json(str(existing_rec["receipt_json"]))

                w_row = conn.execute(
                    """
                    SELECT state, completed_before_deadline_count, handed_off_lease_count
                    FROM worker_nodes
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                ).fetchone()
                if w_row is None:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainNotFoundError(f"Worker '{clean_worker}' not found.")

                w_state = str(w_row["state"])
                if w_state not in ("CORDONED_DRAINING", "HANDOFF_FLUSHING"):
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        f"Worker '{clean_worker}' cannot finalize drain from state '{w_state}'."
                    )

                active_count = int(
                    conn.execute(
                        """
                        SELECT COUNT(*)
                        FROM stage_leases
                        WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ? AND status = 'RUNNING'
                        """,
                        (clean_tenant, clean_cluster, clean_worker),
                    ).fetchone()[0]
                )
                if active_count > 0:
                    conn.execute("ROLLBACK")
                    raise WorkerDrainValidationError(
                        f"Cannot emit DrainClearanceReceipt: {active_count} active in-flight lease(s) remain."
                    )

                completed_cnt = int(w_row["completed_before_deadline_count"])
                handed_off_cnt = int(w_row["handed_off_lease_count"])
                receipt_id = f"dcr_{uuid4().hex[:16]}"
                sig_hex = signing_key.sign_bytes(
                    _receipt_canonical_bytes(
                        receipt_id=receipt_id,
                        tenant_id=clean_tenant,
                        cluster_id=clean_cluster,
                        worker_id=clean_worker,
                        final_state="DRAINED_SAFE_TO_STOP",
                        safe_to_terminate_process=True,
                        active_inflight_leases=0,
                        completed_before_deadline_count=completed_cnt,
                        handed_off_lease_count=handed_off_cnt,
                        finalized_at_ts=finalized_at_ts,
                        key_id=signing_key.key_id,
                    )
                )
                receipt = DrainClearanceReceipt(
                    receipt_id=receipt_id,
                    tenant_id=clean_tenant,
                    cluster_id=clean_cluster,
                    worker_id=clean_worker,
                    final_state="DRAINED_SAFE_TO_STOP",
                    safe_to_terminate_process=True,
                    active_inflight_leases=0,
                    completed_before_deadline_count=completed_cnt,
                    handed_off_lease_count=handed_off_cnt,
                    finalized_at_ts=finalized_at_ts,
                    key_id=signing_key.key_id,
                    signature_hex=sig_hex,
                )
                conn.execute(
                    """
                    UPDATE worker_nodes
                    SET state = 'DRAINED_SAFE_TO_STOP'
                    WHERE tenant_id = ? AND cluster_id = ? AND worker_id = ?
                    """,
                    (clean_tenant, clean_cluster, clean_worker),
                )
                conn.execute(
                    """
                    INSERT INTO drain_clearance_receipts (
                        receipt_id, tenant_id, cluster_id, worker_id, receipt_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        clean_tenant,
                        clean_cluster,
                        clean_worker,
                        json.dumps(receipt.model_dump(mode="json"), sort_keys=True, separators=(",", ":")),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return receipt

    @staticmethod
    def _row_to_worker(row: sqlite3.Row) -> WorkerNodeRecord:
        return WorkerNodeRecord(
            tenant_id=str(row["tenant_id"]),
            cluster_id=str(row["cluster_id"]),
            worker_id=str(row["worker_id"]),
            state=row["state"],
            registered_at_ts=float(row["registered_at_ts"]),
            sigterm_ts=float(row["sigterm_ts"]) if row["sigterm_ts"] is not None else None,
            grace_period_s=float(row["grace_period_s"]) if row["grace_period_s"] is not None else None,
            termination_deadline_ts=(
                float(row["termination_deadline_ts"]) if row["termination_deadline_ts"] is not None else None
            ),
            drain_reason=str(row["drain_reason"]) if row["drain_reason"] is not None else None,
        )

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> ActiveStageLease:
        artifacts = tuple(json.loads(str(row["artifacts_json"])))
        return ActiveStageLease(
            tenant_id=str(row["tenant_id"]),
            cluster_id=str(row["cluster_id"]),
            job_id=str(row["job_id"]),
            worker_id=str(row["worker_id"]),
            lease_epoch=int(row["lease_epoch"]),
            lease_handle=str(row["lease_handle"]),
            attempt_count=int(row["attempt_count"]),
            current_stage_index=int(row["current_stage_index"]),
            stage_name=str(row["stage_name"]),
            is_preemptible=bool(int(row["is_preemptible"])),
            estimated_remaining_stage_s=float(row["estimated_remaining_stage_s"]),
            completed_stage_artifact_sha256s=artifacts,
            status=row["status"],
        )


def cordon_worker_for_drain(
    store: WorkerDrainStore,
    *,
    tenant_id: str,
    cluster_id: str,
    worker_id: str,
    sigterm_ts: float,
    grace_period_s: float,
    drain_reason: str,
    policy: FleetQuorumPolicy,
    idempotency_key: str,
) -> WorkerNodeRecord:
    """Cordon an `ACTIVE` worker for `SIGTERM` drain while enforcing cluster quorum (`409`)."""
    return store.cordon_worker(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        worker_id=worker_id,
        sigterm_ts=sigterm_ts,
        grace_period_s=grace_period_s,
        drain_reason=drain_reason,
        policy=policy,
        idempotency_key=idempotency_key,
    )


def admit_job_on_worker(
    store: WorkerDrainStore,
    *,
    tenant_id: str,
    cluster_id: str,
    worker_id: str,
    job: InflightJobSpec,
) -> ActiveStageLease:
    """Admit a render job stage onto an `ACTIVE` worker or reject cordoned nodes with `503`."""
    return store.admit_job(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        worker_id=worker_id,
        job=job,
    )


def plan_inflight_lease_drain_actions(
    store: WorkerDrainStore,
    *,
    tenant_id: str,
    cluster_id: str,
    worker_id: str,
    flush_safety_margin_s: float = MIN_FLUSH_SAFETY_MARGIN_S,
    near_done_stage_threshold_s: float = DEFAULT_NEAR_DONE_STAGE_S,
    current_ts: float | None = None,
) -> WorkerDrainPlan:
    """Plan `FINISH_BEFORE_DEADLINE` vs `CHECKPOINT_AND_HANDOFF` for a draining worker."""
    if flush_safety_margin_s < MIN_FLUSH_SAFETY_MARGIN_S:
        raise WorkerDrainValidationError(f"flush_safety_margin_s must be >= {MIN_FLUSH_SAFETY_MARGIN_S}s.")
    node = store.get_worker_node(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        worker_id=worker_id,
    )
    if node.sigterm_ts is None or node.grace_period_s is None or node.termination_deadline_ts is None:
        raise WorkerDrainValidationError(f"Worker '{worker_id}' does not have an active SIGTERM drain window.")

    now_ts = node.sigterm_ts if current_ts is None else current_ts
    available_grace = max(0.0, node.termination_deadline_ts - now_ts - flush_safety_margin_s)
    leases = store.list_inflight_leases_for_worker(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        worker_id=worker_id,
    )

    decisions: list[LeaseDrainDecision] = []
    for lease in leases:
        can_finish = lease.estimated_remaining_stage_s <= available_grace and (
            not lease.is_preemptible or lease.estimated_remaining_stage_s <= near_done_stage_threshold_s
        )
        if can_finish:
            decisions.append(
                LeaseDrainDecision(
                    job_id=lease.job_id,
                    lease_epoch=lease.lease_epoch,
                    stage_name=lease.stage_name,
                    estimated_remaining_stage_s=lease.estimated_remaining_stage_s,
                    action="FINISH_BEFORE_DEADLINE",
                    finish_by_ts=now_ts + lease.estimated_remaining_stage_s,
                    completed_stage_artifact_sha256s=lease.completed_stage_artifact_sha256s,
                    preserve_retry_budget=True,
                )
            )
        else:
            decisions.append(
                LeaseDrainDecision(
                    job_id=lease.job_id,
                    lease_epoch=lease.lease_epoch,
                    stage_name=lease.stage_name,
                    estimated_remaining_stage_s=lease.estimated_remaining_stage_s,
                    action="CHECKPOINT_AND_HANDOFF",
                    resume_from_stage_index=lease.current_stage_index,
                    completed_stage_artifact_sha256s=lease.completed_stage_artifact_sha256s,
                    preserve_retry_budget=True,
                )
            )

    return WorkerDrainPlan(
        tenant_id=node.tenant_id,
        cluster_id=node.cluster_id,
        worker_id=node.worker_id,
        sigterm_ts=node.sigterm_ts,
        grace_period_s=node.grace_period_s,
        flush_safety_margin_s=flush_safety_margin_s,
        termination_deadline_ts=node.termination_deadline_ts,
        available_grace_s=available_grace,
        decisions=tuple(decisions),
    )


def execute_lease_handoff(
    store: WorkerDrainStore,
    *,
    tenant_id: str,
    cluster_id: str,
    worker_id: str,
    job_id: str,
    lease_handle: str,
    lease_epoch: int,
    resume_from_stage_index: int,
    completed_stage_artifact_sha256s: tuple[str, ...],
    handoff_ts: float,
) -> LeaseHandoffTicket:
    """Atomically increment `lease_epoch -> lease_epoch + 1` and queue checkpointed job."""
    return store.handoff_lease(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        worker_id=worker_id,
        job_id=job_id,
        lease_handle=lease_handle,
        lease_epoch=lease_epoch,
        resume_from_stage_index=resume_from_stage_index,
        completed_stage_artifact_sha256s=completed_stage_artifact_sha256s,
        handoff_ts=handoff_ts,
    )


def claim_handed_off_lease(
    store: WorkerDrainStore,
    *,
    tenant_id: str,
    cluster_id: str,
    replacement_worker_id: str,
    job_id: str,
    expected_checkpoint_sha256: str,
    claimed_at_ts: float,
) -> ActiveStageLease:
    """Claim a handed-off stage lease on an `ACTIVE` worker with retry budget preserved."""
    return store.claim_handoff(
        tenant_id=tenant_id,
        cluster_id=cluster_id,
        replacement_worker_id=replacement_worker_id,
        job_id=job_id,
        expected_checkpoint_sha256=expected_checkpoint_sha256,
        claimed_at_ts=claimed_at_ts,
    )
