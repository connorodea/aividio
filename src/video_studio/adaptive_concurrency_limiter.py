"""Netflix Gradient2 RTT-adaptive concurrency limiter, WFQ scheduler, and load-shedding gate.

Protects FilmFusion downstream TTS, LLM, storage, and FFmpeg worker pools from
queuing collapse and noisy-neighbor starvation via:
1. Netflix Gradient2 / TCP-Vegas RTT-adaptive concurrency control (`update_gradient2_concurrency_limit`).
2. `O(log M)` Virtual-Finish-Time Weighted Fair Queueing admission scheduling (`schedule_wfq_admission_batch`).
3. 4-tier priority watermark load-shedding with Little's Law + HMAC-jittered
   `Retry-After` (`evaluate_overload_load_shed`).
4. SQLite WAL `AdaptiveConcurrencyStore` with fenced inflight permits, self-healing TTL reaper,
   tenant-isolated WFQ clocks, and HMAC-SHA256 `BackpressureTelemetryReceipt` verification.
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import math
import os
import sqlite3
import stat
from contextlib import closing
from enum import IntEnum
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

UpstreamOutcome = Literal[
    "ok",
    "rate_limited_429",
    "unavailable_503",
    "timeout",
]

TenantBillingTier = Literal[
    "free",
    "pro",
    "enterprise",
]

PermitStatus = Literal[
    "ACTIVE",
    "RELEASED",
    "EXPIRED_REAPED",
]

WFQ_TIER_WEIGHTS: dict[TenantBillingTier, float] = {
    "enterprise": 4.0,
    "pro": 2.0,
    "free": 1.0,
}


class RequestPriorityTier(IntEnum):
    """4-tier request priority hierarchy (lower integer = higher preservation priority)."""

    CRITICAL_WEBHOOK_AUTH = 0
    INTERACTIVE_PREVIEW = 1
    PAID_RENDER_COMMIT = 2
    BACKGROUND_BATCH_PREFETCH = 3


class AdaptiveConcurrencyError(Exception):
    """Base typed error for adaptive concurrency, WFQ, and load-shedding operations."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ConcurrencyValidationError(AdaptiveConcurrencyError):
    """Raised on `NaN`/`Inf`/non-positive metrics, unsafe paths, or receipt tamper (HTTP 422)."""

    status_code: int = 422


class ConcurrencyTenantNotFoundError(AdaptiveConcurrencyError):
    """Raised when a tenant or upstream record does not exist within scope (HTTP 404)."""

    status_code: int = 404


class StalePermitFenceError(AdaptiveConcurrencyError):
    """Raised when releasing an already-released or TTL-reaped inflight permit (HTTP 409)."""

    status_code: int = 409


class OverloadShedError(AdaptiveConcurrencyError):
    """Raised when queue utilization breaches a priority tier's load-shedding watermark (HTTP 503)."""

    status_code: int = 503

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float,
        priority_tier: RequestPriorityTier,
        queue_utilization: float,
    ) -> None:
        super().__init__(message, status_code=503)
        self.retry_after_seconds = retry_after_seconds
        self.priority_tier = priority_tier
        self.queue_utilization = queue_utilization


def _require_finite_positive(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0.0:
        raise ConcurrencyValidationError(f"{field_name} must be a finite number > 0 (got {value!r}).")
    return float(value)


def _require_finite_non_negative(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0.0:
        raise ConcurrencyValidationError(f"{field_name} must be a finite number >= 0 (got {value!r}).")
    return float(value)


class BackpressureSigningKey:
    """HMAC-SHA256 key holder with redacted `repr` and `str` representations."""

    __slots__ = ("_key_id", "_raw_bytes")

    def __init__(self, *, key_id: str, raw_bytes: bytes) -> None:
        clean_id = key_id.strip()
        if not clean_id:
            raise ConcurrencyValidationError("key_id must be non-empty.")
        if len(raw_bytes) < 16:
            raise ConcurrencyValidationError("Signing key material must be at least 16 bytes.")
        self._key_id = clean_id
        self._raw_bytes = bytes(raw_bytes)

    @classmethod
    def from_raw_bytes(cls, *, key_id: str, raw_key: bytes) -> BackpressureSigningKey:
        return cls(key_id=key_id, raw_bytes=raw_key)

    @property
    def key_id(self) -> str:
        return self._key_id

    def sign_bytes(self, payload: bytes) -> str:
        return hmac.new(self._raw_bytes, payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return f"BackpressureSigningKey(key_id={self._key_id!r}, material='***REDACTED***')"

    def __str__(self) -> str:
        return f"BackpressureSigningKey(key_id={self._key_id}, material=***REDACTED***)"


class Gradient2ControllerState(BaseModel):
    """Per-upstream Netflix Gradient2 adaptive concurrency controller state."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    upstream_id: str = Field(min_length=1, max_length=128)
    current_limit: float
    min_limit: int = Field(ge=1)
    max_limit: int = Field(ge=1)
    short_rtt_ms: float
    long_baseline_rtt_ms: float
    tolerance: float = 1.15
    short_ewma_alpha: float = 0.50
    long_ewma_alpha: float = 0.05
    smoothing: float = 0.25
    error_backoff_factor: float = 0.70
    last_gradient: float = 1.0
    sample_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> Gradient2ControllerState:
        if self.max_limit < self.min_limit:
            raise ConcurrencyValidationError("max_limit must be >= min_limit.")
        _require_finite_positive(self.short_rtt_ms, "short_rtt_ms")
        _require_finite_positive(self.long_baseline_rtt_ms, "long_baseline_rtt_ms")
        _require_finite_positive(self.current_limit, "current_limit")
        if self.current_limit < float(self.min_limit) or self.current_limit > float(self.max_limit):
            raise ConcurrencyValidationError("current_limit must lie within [min_limit, max_limit].")
        if not (1.0 <= self.tolerance <= 2.0):
            raise ConcurrencyValidationError("tolerance must lie within [1.0, 2.0].")
        if not (0.0 < self.short_ewma_alpha <= 1.0) or not (0.0 < self.long_ewma_alpha <= 1.0):
            raise ConcurrencyValidationError("EWMA alphas must lie within (0.0, 1.0].")
        if not (0.0 < self.smoothing <= 1.0):
            raise ConcurrencyValidationError("smoothing must lie within (0.0, 1.0].")
        if not (0.1 <= self.error_backoff_factor < 1.0):
            raise ConcurrencyValidationError("error_backoff_factor must lie within [0.1, 1.0).")
        return self

    @property
    def effective_max_inflight(self) -> int:
        return max(self.min_limit, min(self.max_limit, int(math.floor(self.current_limit))))


def update_gradient2_concurrency_limit(
    state: Gradient2ControllerState,
    *,
    observed_rtt_ms: float,
    inflight: int,
    outcome: UpstreamOutcome = "ok",
) -> Gradient2ControllerState:
    """Update `max_inflight_limit` using Netflix Gradient2 / TCP-Vegas RTT gradient control."""
    rtt = _require_finite_positive(observed_rtt_ms, "observed_rtt_ms")
    if inflight < 0:
        raise ConcurrencyValidationError("inflight must be >= 0.")

    if outcome in ("rate_limited_429", "unavailable_503", "timeout"):
        shrunk = max(
            float(state.min_limit),
            min(float(state.max_limit), state.current_limit * state.error_backoff_factor),
        )
        return state.model_copy(
            update={
                "current_limit": shrunk,
                "last_gradient": state.error_backoff_factor,
                "sample_count": state.sample_count + 1,
            }
        )

    if state.sample_count == 0 and state.short_rtt_ms <= 0.0:
        new_short = rtt
        new_long = rtt
    else:
        new_short = state.short_ewma_alpha * rtt + (1.0 - state.short_ewma_alpha) * state.short_rtt_ms
        # Fast downward recovery if actual RTT drops below long baseline; slow upward drift otherwise
        if rtt < state.long_baseline_rtt_ms:
            new_long = 0.20 * rtt + 0.80 * state.long_baseline_rtt_ms
        else:
            new_long = state.long_ewma_alpha * rtt + (1.0 - state.long_ewma_alpha) * state.long_baseline_rtt_ms

    raw_gradient = (state.tolerance * new_long) / new_short
    gradient = min(1.0, max(0.5, raw_gradient))
    queue_allowance = math.sqrt(state.current_limit)

    if gradient < 0.85:
        # Standing queue buildup detected -> immediate multiplicative decrease
        next_limit = state.current_limit * gradient
    elif inflight >= state.current_limit * 0.5 and gradient >= 0.95:
        # Active utilization with flat latency -> smooth Gradient2 expansion
        target_limit = state.current_limit * gradient + queue_allowance
        next_limit = state.current_limit + state.smoothing * (target_limit - state.current_limit)
    else:
        # Low utilization or mild jitter -> hold steady to prevent idle limit runaway
        target_limit = state.current_limit * gradient + (0.25 * queue_allowance if inflight > 0 else 0.0)
        next_limit = state.current_limit + 0.10 * (target_limit - state.current_limit)

    clamped_limit = max(float(state.min_limit), min(float(state.max_limit), next_limit))
    return state.model_copy(
        update={
            "current_limit": clamped_limit,
            "short_rtt_ms": new_short,
            "long_baseline_rtt_ms": new_long,
            "last_gradient": gradient,
            "sample_count": state.sample_count + 1,
        }
    )


class QueuedWorkRequest(BaseModel):
    """Single tenant job awaiting WFQ admission when upstream pool is saturated."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    request_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    tenant_tier: TenantBillingTier = "free"
    job_cost_units: float
    priority_tier: RequestPriorityTier = RequestPriorityTier.PAID_RENDER_COMMIT
    enqueued_seq: int = Field(ge=0)
    explicit_weight: float | None = None

    @field_validator("job_cost_units")
    @classmethod
    def _check_cost(cls, v: float) -> float:
        return _require_finite_positive(v, "job_cost_units")

    @field_validator("explicit_weight")
    @classmethod
    def _check_weight(cls, v: float | None) -> float | None:
        if v is not None:
            return _require_finite_positive(v, "explicit_weight")
        return None


class ScheduledWfqItem(BaseModel):
    """Admitted WFQ job annotated with its virtual finish tag and applied weight."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: QueuedWorkRequest
    virtual_finish_tag: float
    applied_weight: float


class WfqBatchScheduleResult(BaseModel):
    """Result of an `O(log M)` WFQ scheduling pass across `M` active tenants."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    admitted: tuple[ScheduledWfqItem, ...]
    remaining_queue: tuple[QueuedWorkRequest, ...]
    updated_virtual_time: float
    tenant_last_finish_tags: dict[str, float]


def schedule_wfq_admission_batch(
    requests: list[QueuedWorkRequest] | tuple[QueuedWorkRequest, ...],
    *,
    available_slots: int,
    initial_virtual_time: float = 0.0,
    prior_tenant_finish_tags: dict[str, float] | None = None,
) -> WfqBatchScheduleResult:
    """Schedule up to `available_slots` jobs in `O(log M)` Virtual-Finish-Time WFQ order."""
    if available_slots < 0:
        raise ConcurrencyValidationError("available_slots must be >= 0.")
    v_time = _require_finite_non_negative(initial_virtual_time, "initial_virtual_time")

    last_finish: dict[str, float] = dict(prior_tenant_finish_tags or {})
    per_tenant_queues: dict[str, list[QueuedWorkRequest]] = {}
    for req in requests:
        per_tenant_queues.setdefault(req.tenant_id, []).append(req)

    # Ensure deterministic FIFO per tenant sorted by enqueued_seq
    for t_list in per_tenant_queues.values():
        t_list.sort(key=lambda r: (r.enqueued_seq, r.request_id))

    tenant_head_idx: dict[str, int] = {tid: 0 for tid in per_tenant_queues}

    # Min-heap over M active tenants: (finish_tag, priority_tier, enqueued_seq, tenant_id, request_id, weight)
    heap: list[tuple[float, int, int, str, str, float]] = []

    def _push_tenant_head(tid: str) -> None:
        idx = tenant_head_idx[tid]
        q = per_tenant_queues[tid]
        if idx >= len(q):
            return
        head_req = q[idx]
        weight = (
            head_req.explicit_weight if head_req.explicit_weight is not None else WFQ_TIER_WEIGHTS[head_req.tenant_tier]
        )
        start_tag = max(v_time, last_finish.get(tid, 0.0))
        finish_tag = start_tag + (head_req.job_cost_units / weight)
        heapq.heappush(
            heap,
            (
                finish_tag,
                int(head_req.priority_tier),
                head_req.enqueued_seq,
                tid,
                head_req.request_id,
                weight,
            ),
        )

    for tid in sorted(per_tenant_queues):
        _push_tenant_head(tid)

    admitted: list[ScheduledWfqItem] = []
    while heap and len(admitted) < available_slots:
        f_tag, _, _, tid, _, weight = heapq.heappop(heap)
        idx = tenant_head_idx[tid]
        req = per_tenant_queues[tid][idx]
        tenant_head_idx[tid] = idx + 1

        start_tag = f_tag - (req.job_cost_units / weight)
        v_time = max(v_time, start_tag)
        last_finish[tid] = f_tag
        admitted.append(
            ScheduledWfqItem(
                request=req,
                virtual_finish_tag=f_tag,
                applied_weight=weight,
            )
        )
        _push_tenant_head(tid)

    # Collect remaining un-admitted requests in deterministic WFQ order without mutating live clocks
    remaining: list[QueuedWorkRequest] = []
    shadow_finish = dict(last_finish)
    shadow_v_time = v_time
    while heap:
        f_tag, _, _, tid, _, weight = heapq.heappop(heap)
        idx = tenant_head_idx[tid]
        req = per_tenant_queues[tid][idx]
        tenant_head_idx[tid] = idx + 1
        remaining.append(req)

        shadow_v_time = max(shadow_v_time, f_tag - (req.job_cost_units / weight))
        shadow_finish[tid] = f_tag
        if tenant_head_idx[tid] < len(per_tenant_queues[tid]):
            nxt = per_tenant_queues[tid][tenant_head_idx[tid]]
            nxt_w = nxt.explicit_weight if nxt.explicit_weight is not None else WFQ_TIER_WEIGHTS[nxt.tenant_tier]
            nxt_f = max(shadow_v_time, shadow_finish.get(tid, 0.0)) + (nxt.job_cost_units / nxt_w)
            heapq.heappush(
                heap,
                (nxt_f, int(nxt.priority_tier), nxt.enqueued_seq, tid, nxt.request_id, nxt_w),
            )

    return WfqBatchScheduleResult(
        admitted=tuple(admitted),
        remaining_queue=tuple(remaining),
        updated_virtual_time=v_time,
        tenant_last_finish_tags=last_finish,
    )


class LoadShedPolicy(BaseModel):
    """Progressive 4-tier queue utilization watermarks and Little's Law retry bounds."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    tier3_watermark: float = 0.70
    tier2_watermark: float = 0.85
    tier1_watermark: float = 0.95
    tier0_hard_cap: float = 1.00
    jitter_ratio: float = 0.25
    min_retry_after_s: float = 0.50
    max_retry_after_s: float = 300.0

    @model_validator(mode="after")
    def _validate_watermarks(self) -> LoadShedPolicy:
        if not (0.0 < self.tier3_watermark < self.tier2_watermark < self.tier1_watermark <= self.tier0_hard_cap):
            raise ConcurrencyValidationError("Watermarks must satisfy 0 < tier3 < tier2 < tier1 <= tier0_hard_cap.")
        if not (0.0 <= self.jitter_ratio <= 1.0):
            raise ConcurrencyValidationError("jitter_ratio must lie within [0.0, 1.0].")
        if self.min_retry_after_s <= 0.0 or self.max_retry_after_s < self.min_retry_after_s:
            raise ConcurrencyValidationError("Invalid retry_after bounds.")
        return self


class LoadShedDecision(BaseModel):
    """Outcome of priority watermark load-shedding evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    admitted: bool
    priority_tier: RequestPriorityTier
    queue_utilization: float
    retry_after_seconds: float | None = None


def _compute_hmac_jitter_unit(
    signing_key: BackpressureSigningKey,
    *,
    tenant_id: str,
    request_id: str,
    priority_tier: RequestPriorityTier,
) -> float:
    msg = f"{tenant_id}:{request_id}:{int(priority_tier)}".encode()
    digest_hex = signing_key.sign_bytes(msg)
    # Convert top 48 bits to [0.0, 1.0)
    int_val = int(digest_hex[:12], 16)
    return int_val / float(0x1000000000000)


def evaluate_overload_load_shed(
    *,
    priority_tier: RequestPriorityTier,
    current_queue_depth: int,
    max_queue_capacity: int,
    queued_cost_units: float,
    throughput_cost_per_s: float,
    tenant_id: str,
    request_id: str,
    signing_key: BackpressureSigningKey,
    policy: LoadShedPolicy | None = None,
    raise_on_shed: bool = True,
) -> LoadShedDecision:
    """Evaluate 4-tier overload load-shedding and Little's Law `Retry-After` calibration."""
    if current_queue_depth < 0 or max_queue_capacity <= 0:
        raise ConcurrencyValidationError("current_queue_depth >= 0 and max_queue_capacity > 0 required.")
    _require_finite_non_negative(queued_cost_units, "queued_cost_units")
    _require_finite_positive(throughput_cost_per_s, "throughput_cost_per_s")

    cfg = policy or LoadShedPolicy()
    utilization = current_queue_depth / float(max_queue_capacity)

    should_shed = False
    if priority_tier == RequestPriorityTier.BACKGROUND_BATCH_PREFETCH:
        should_shed = utilization >= cfg.tier3_watermark
    elif priority_tier == RequestPriorityTier.PAID_RENDER_COMMIT:
        should_shed = utilization >= cfg.tier2_watermark
    elif priority_tier == RequestPriorityTier.INTERACTIVE_PREVIEW:
        should_shed = utilization >= cfg.tier1_watermark
    else:
        # CRITICAL_WEBHOOK_AUTH preserved up to 100% (shed only if queue strictly exceeds hard cap)
        should_shed = utilization > cfg.tier0_hard_cap

    if not should_shed:
        return LoadShedDecision(
            admitted=True,
            priority_tier=priority_tier,
            queue_utilization=utilization,
            retry_after_seconds=None,
        )

    # Little's Law expected queue drain time + deterministic HMAC jitter
    littles_law_drain_s = queued_cost_units / throughput_cost_per_s
    u_jitter = _compute_hmac_jitter_unit(
        signing_key,
        tenant_id=tenant_id.strip(),
        request_id=request_id.strip(),
        priority_tier=priority_tier,
    )
    raw_retry_s = littles_law_drain_s * (1.0 + cfg.jitter_ratio * u_jitter)
    retry_after_s = round(max(cfg.min_retry_after_s, min(cfg.max_retry_after_s, raw_retry_s)), 4)

    if raise_on_shed:
        raise OverloadShedError(
            f"Shed request '{request_id}' at priority tier {priority_tier.name} "
            f"(utilization={utilization:.2%}, retry_after={retry_after_s}s).",
            retry_after_seconds=retry_after_s,
            priority_tier=priority_tier,
            queue_utilization=utilization,
        )

    return LoadShedDecision(
        admitted=False,
        priority_tier=priority_tier,
        queue_utilization=utilization,
        retry_after_seconds=retry_after_s,
    )


class FencedInflightPermit(BaseModel):
    """Epoch-fenced inflight concurrency permit tracked in SQLite WAL storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    permit_id: str
    upstream_id: str
    tenant_id: str
    fence_epoch: int = Field(ge=1)
    acquired_at_ts: float
    expires_at_ts: float
    status: PermitStatus = "ACTIVE"


class TenantWfqClockRecord(BaseModel):
    """Persisted tenant WFQ virtual finish tag for cross-batch fairness continuity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    upstream_id: str
    tenant_id: str
    tenant_tier: TenantBillingTier
    last_finish_tag: float
    virtual_time: float


class BackpressureTelemetryReceipt(BaseModel):
    """Tamper-evident HMAC-SHA256 telemetry receipt for adaptive concurrency audit trails."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    upstream_id: str
    current_limit: float
    effective_max_inflight: int
    short_rtt_ms: float
    long_baseline_rtt_ms: float
    last_gradient: float
    active_inflight: int = Field(ge=0)
    reaped_permit_count: int = Field(ge=0)
    shed_request_count: int = Field(ge=0)
    issued_at_ts: float = Field(ge=0.0)
    key_id: str
    signature_hex: str = Field(min_length=64, max_length=64)


def _telemetry_canonical_bytes(
    *,
    receipt_id: str,
    tenant_id: str,
    upstream_id: str,
    current_limit: float,
    effective_max_inflight: int,
    short_rtt_ms: float,
    long_baseline_rtt_ms: float,
    last_gradient: float,
    active_inflight: int,
    reaped_permit_count: int,
    shed_request_count: int,
    issued_at_ts: float,
    key_id: str,
) -> bytes:
    envelope = {
        "active_inflight": active_inflight,
        "current_limit": round(current_limit, 6),
        "effective_max_inflight": effective_max_inflight,
        "issued_at_ts": round(issued_at_ts, 6),
        "key_id": key_id,
        "last_gradient": round(last_gradient, 6),
        "long_baseline_rtt_ms": round(long_baseline_rtt_ms, 6),
        "reaped_permit_count": reaped_permit_count,
        "receipt_id": receipt_id,
        "shed_request_count": shed_request_count,
        "short_rtt_ms": round(short_rtt_ms, 6),
        "tenant_id": tenant_id,
        "upstream_id": upstream_id,
    }
    return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")


def issue_backpressure_receipt(
    *,
    tenant_id: str,
    upstream_state: Gradient2ControllerState,
    active_inflight: int,
    reaped_permit_count: int,
    shed_request_count: int,
    issued_at_ts: float,
    signing_key: BackpressureSigningKey,
    receipt_id: str | None = None,
) -> BackpressureTelemetryReceipt:
    """Sign an HMAC-SHA256 `BackpressureTelemetryReceipt` over controller and permit state."""
    clean_tenant = tenant_id.strip()
    if not clean_tenant:
        raise ConcurrencyValidationError("tenant_id must be non-empty.")
    if active_inflight < 0 or reaped_permit_count < 0 or shed_request_count < 0:
        raise ConcurrencyValidationError("Telemetry counters must be >= 0.")
    _require_finite_non_negative(issued_at_ts, "issued_at_ts")

    rid = receipt_id or f"bpr_{uuid4().hex[:16]}"
    sig_hex = signing_key.sign_bytes(
        _telemetry_canonical_bytes(
            receipt_id=rid,
            tenant_id=clean_tenant,
            upstream_id=upstream_state.upstream_id,
            current_limit=upstream_state.current_limit,
            effective_max_inflight=upstream_state.effective_max_inflight,
            short_rtt_ms=upstream_state.short_rtt_ms,
            long_baseline_rtt_ms=upstream_state.long_baseline_rtt_ms,
            last_gradient=upstream_state.last_gradient,
            active_inflight=active_inflight,
            reaped_permit_count=reaped_permit_count,
            shed_request_count=shed_request_count,
            issued_at_ts=issued_at_ts,
            key_id=signing_key.key_id,
        )
    )
    return BackpressureTelemetryReceipt(
        receipt_id=rid,
        tenant_id=clean_tenant,
        upstream_id=upstream_state.upstream_id,
        current_limit=upstream_state.current_limit,
        effective_max_inflight=upstream_state.effective_max_inflight,
        short_rtt_ms=upstream_state.short_rtt_ms,
        long_baseline_rtt_ms=upstream_state.long_baseline_rtt_ms,
        last_gradient=upstream_state.last_gradient,
        active_inflight=active_inflight,
        reaped_permit_count=reaped_permit_count,
        shed_request_count=shed_request_count,
        issued_at_ts=issued_at_ts,
        key_id=signing_key.key_id,
        signature_hex=sig_hex,
    )


def verify_backpressure_receipt(
    receipt: BackpressureTelemetryReceipt,
    *,
    signing_key: BackpressureSigningKey,
) -> bool:
    """Verify HMAC-SHA256 signature on a `BackpressureTelemetryReceipt` or raise `422`."""
    if receipt.key_id != signing_key.key_id:
        raise ConcurrencyValidationError("BackpressureTelemetryReceipt key_id mismatch.")
    expected = signing_key.sign_bytes(
        _telemetry_canonical_bytes(
            receipt_id=receipt.receipt_id,
            tenant_id=receipt.tenant_id,
            upstream_id=receipt.upstream_id,
            current_limit=receipt.current_limit,
            effective_max_inflight=receipt.effective_max_inflight,
            short_rtt_ms=receipt.short_rtt_ms,
            long_baseline_rtt_ms=receipt.long_baseline_rtt_ms,
            last_gradient=receipt.last_gradient,
            active_inflight=receipt.active_inflight,
            reaped_permit_count=receipt.reaped_permit_count,
            shed_request_count=receipt.shed_request_count,
            issued_at_ts=receipt.issued_at_ts,
            key_id=receipt.key_id,
        )
    )
    if not hmac.compare_digest(receipt.signature_hex, expected):
        raise ConcurrencyValidationError("BackpressureTelemetryReceipt HMAC verification failed.")
    return True


def _validate_safe_sqlite_path(db_path: Path) -> Path:
    raw = Path(db_path)
    if raw.is_symlink():
        raise ConcurrencyValidationError(f"Symlink SQLite database path is forbidden: {raw}")

    probe = raw if raw.is_absolute() else (Path.cwd() / raw)
    for candidate in (probe, *probe.parents):
        if candidate.exists() or candidate.is_symlink():
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode):
                raise ConcurrencyValidationError(
                    f"Symlink directory component in SQLite path is forbidden: {candidate}"
                )

    probe.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(probe), flags, 0o600)
    except OSError as exc:
        raise ConcurrencyValidationError(f"Unsafe or inaccessible SQLite path: {probe}") from exc
    os.close(fd)
    return probe


class AdaptiveConcurrencyStore:
    """SQLite WAL persistence for Gradient2 controllers, fenced permits, and tenant WFQ clocks."""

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
                    CREATE TABLE IF NOT EXISTS upstream_controllers (
                        upstream_id TEXT PRIMARY KEY,
                        state_json TEXT NOT NULL,
                        next_fence_epoch INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inflight_permits (
                        permit_id TEXT PRIMARY KEY,
                        upstream_id TEXT NOT NULL REFERENCES upstream_controllers(upstream_id)
                            ON DELETE CASCADE,
                        tenant_id TEXT NOT NULL,
                        fence_epoch INTEGER NOT NULL,
                        acquired_at_ts REAL NOT NULL,
                        expires_at_ts REAL NOT NULL,
                        status TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tenant_wfq_clocks (
                        upstream_id TEXT NOT NULL REFERENCES upstream_controllers(upstream_id)
                            ON DELETE CASCADE,
                        tenant_id TEXT NOT NULL,
                        tenant_tier TEXT NOT NULL,
                        last_finish_tag REAL NOT NULL,
                        virtual_time REAL NOT NULL,
                        PRIMARY KEY (upstream_id, tenant_id)
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def inspect_connection_pragmas(self) -> dict[str, str | int]:
        """Inspect active SQLite connection pragmas (`WAL`, `busy_timeout=5000`, `foreign_keys=1`)."""
        with closing(self._connect()) as conn:
            j_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            b_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            f_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        return {
            "journal_mode": j_mode,
            "busy_timeout": b_timeout,
            "foreign_keys": f_keys,
        }

    def upsert_upstream_state(self, state: Gradient2ControllerState) -> Gradient2ControllerState:
        state_json = json.dumps(state.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO upstream_controllers (upstream_id, state_json, next_fence_epoch)
                    VALUES (?, ?, 1)
                    ON CONFLICT(upstream_id) DO UPDATE SET state_json = excluded.state_json
                    """,
                    (state.upstream_id, state_json),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return state

    def get_upstream_state(self, upstream_id: str) -> Gradient2ControllerState:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT state_json FROM upstream_controllers WHERE upstream_id = ?",
                (upstream_id.strip(),),
            ).fetchone()
        if row is None:
            raise ConcurrencyTenantNotFoundError(f"Upstream '{upstream_id}' not found.")
        return Gradient2ControllerState.model_validate_json(str(row["state_json"]))

    def count_active_permits(self, upstream_id: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM inflight_permits
                WHERE upstream_id = ? AND status = 'ACTIVE'
                """,
                (upstream_id.strip(),),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def acquire_inflight_permit(
        self,
        *,
        upstream_id: str,
        tenant_id: str,
        now_ts: float,
        ttl_s: float = 60.0,
    ) -> FencedInflightPermit:
        clean_up = upstream_id.strip()
        clean_tenant = tenant_id.strip()
        _require_finite_non_negative(now_ts, "now_ts")
        _require_finite_positive(ttl_s, "ttl_s")
        if not clean_up or not clean_tenant:
            raise ConcurrencyValidationError("upstream_id and tenant_id must be non-empty.")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                u_row = conn.execute(
                    "SELECT state_json, next_fence_epoch FROM upstream_controllers WHERE upstream_id = ?",
                    (clean_up,),
                ).fetchone()
                if u_row is None:
                    conn.execute("ROLLBACK")
                    raise ConcurrencyTenantNotFoundError(f"Upstream '{clean_up}' not found.")

                state = Gradient2ControllerState.model_validate_json(str(u_row["state_json"]))
                active_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM inflight_permits WHERE upstream_id = ? AND status = 'ACTIVE'",
                        (clean_up,),
                    ).fetchone()[0]
                )
                if active_cnt >= state.effective_max_inflight:
                    conn.execute("ROLLBACK")
                    raise OverloadShedError(
                        f"Upstream '{clean_up}' saturated ({active_cnt}/{state.effective_max_inflight}).",
                        retry_after_seconds=1.0,
                        priority_tier=RequestPriorityTier.PAID_RENDER_COMMIT,
                        queue_utilization=1.0,
                    )

                epoch = int(u_row["next_fence_epoch"])
                permit_id = f"prm_{uuid4().hex[:16]}"
                expires_at = now_ts + ttl_s
                conn.execute(
                    "UPDATE upstream_controllers SET next_fence_epoch = ? WHERE upstream_id = ?",
                    (epoch + 1, clean_up),
                )
                conn.execute(
                    """
                    INSERT INTO inflight_permits (
                        permit_id, upstream_id, tenant_id, fence_epoch,
                        acquired_at_ts, expires_at_ts, status
                    ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE')
                    """,
                    (permit_id, clean_up, clean_tenant, epoch, now_ts, expires_at),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return FencedInflightPermit(
            permit_id=permit_id,
            upstream_id=clean_up,
            tenant_id=clean_tenant,
            fence_epoch=epoch,
            acquired_at_ts=now_ts,
            expires_at_ts=expires_at,
            status="ACTIVE",
        )

    def reap_expired_permits(self, upstream_id: str, *, now_ts: float) -> int:
        """Self-heal leaked inflight permits whose TTL expired (`now_ts >= expires_at_ts`)."""
        clean_up = upstream_id.strip()
        _require_finite_non_negative(now_ts, "now_ts")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE inflight_permits
                    SET status = 'EXPIRED_REAPED'
                    WHERE upstream_id = ? AND status = 'ACTIVE' AND expires_at_ts <= ?
                    """,
                    (clean_up, now_ts),
                )
                reaped_cnt = int(cur.rowcount)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return reaped_cnt

    def release_inflight_permit(
        self,
        *,
        upstream_id: str,
        permit_id: str,
        fence_epoch: int,
        observed_rtt_ms: float,
        outcome: UpstreamOutcome = "ok",
    ) -> Gradient2ControllerState:
        """Release an `ACTIVE` fenced permit and update Gradient2 limits atomically."""
        clean_up = upstream_id.strip()
        clean_pid = permit_id.strip()
        _require_finite_positive(observed_rtt_ms, "observed_rtt_ms")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                p_row = conn.execute(
                    """
                    SELECT fence_epoch, status
                    FROM inflight_permits
                    WHERE upstream_id = ? AND permit_id = ?
                    """,
                    (clean_up, clean_pid),
                ).fetchone()
                if p_row is None:
                    conn.execute("ROLLBACK")
                    raise ConcurrencyTenantNotFoundError(f"Permit '{clean_pid}' not found.")

                if str(p_row["status"]) != "ACTIVE" or int(p_row["fence_epoch"]) != fence_epoch:
                    conn.execute("ROLLBACK")
                    raise StalePermitFenceError(
                        f"Cannot release permit '{clean_pid}': status={p_row['status']}, "
                        f"expected_epoch={p_row['fence_epoch']}, got={fence_epoch}."
                    )

                inflight_before_release = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM inflight_permits WHERE upstream_id = ? AND status = 'ACTIVE'",
                        (clean_up,),
                    ).fetchone()[0]
                )
                u_row = conn.execute(
                    "SELECT state_json FROM upstream_controllers WHERE upstream_id = ?",
                    (clean_up,),
                ).fetchone()
                current_state = Gradient2ControllerState.model_validate_json(str(u_row["state_json"]))
                updated_state = update_gradient2_concurrency_limit(
                    current_state,
                    observed_rtt_ms=observed_rtt_ms,
                    inflight=inflight_before_release,
                    outcome=outcome,
                )

                conn.execute(
                    "UPDATE inflight_permits SET status = 'RELEASED' WHERE permit_id = ?",
                    (clean_pid,),
                )
                conn.execute(
                    "UPDATE upstream_controllers SET state_json = ? WHERE upstream_id = ?",
                    (
                        json.dumps(
                            updated_state.model_dump(mode="json"),
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        clean_up,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return updated_state

    def record_tenant_wfq_tag(
        self,
        *,
        upstream_id: str,
        tenant_id: str,
        tenant_tier: TenantBillingTier,
        last_finish_tag: float,
        virtual_time: float,
    ) -> TenantWfqClockRecord:
        clean_up = upstream_id.strip()
        clean_tenant = tenant_id.strip()
        _require_finite_non_negative(last_finish_tag, "last_finish_tag")
        _require_finite_non_negative(virtual_time, "virtual_time")

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO tenant_wfq_clocks (
                        upstream_id, tenant_id, tenant_tier, last_finish_tag, virtual_time
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(upstream_id, tenant_id) DO UPDATE SET
                        tenant_tier = excluded.tenant_tier,
                        last_finish_tag = excluded.last_finish_tag,
                        virtual_time = excluded.virtual_time
                    """,
                    (clean_up, clean_tenant, tenant_tier, last_finish_tag, virtual_time),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise ConcurrencyTenantNotFoundError(f"Upstream '{clean_up}' not registered.") from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return TenantWfqClockRecord(
            upstream_id=clean_up,
            tenant_id=clean_tenant,
            tenant_tier=tenant_tier,
            last_finish_tag=last_finish_tag,
            virtual_time=virtual_time,
        )

    def get_tenant_wfq_clock(
        self,
        *,
        upstream_id: str,
        tenant_id: str,
    ) -> TenantWfqClockRecord:
        """Fetch tenant WFQ clock enforcing strict `404` tenant isolation."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT upstream_id, tenant_id, tenant_tier, last_finish_tag, virtual_time
                FROM tenant_wfq_clocks
                WHERE upstream_id = ? AND tenant_id = ?
                """,
                (upstream_id.strip(), tenant_id.strip()),
            ).fetchone()
        if row is None:
            raise ConcurrencyTenantNotFoundError(
                f"WFQ clock not found for tenant '{tenant_id}' on upstream '{upstream_id}'."
            )
        return TenantWfqClockRecord(
            upstream_id=str(row["upstream_id"]),
            tenant_id=str(row["tenant_id"]),
            tenant_tier=row["tenant_tier"],
            last_finish_tag=float(row["last_finish_tag"]),
            virtual_time=float(row["virtual_time"]),
        )
