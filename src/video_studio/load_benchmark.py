"""Multi-tenant queue fairness simulator, async ASGI load harness, render throughput probe, and SLO gates.

Implements deterministic discrete-event queue fairness benchmarking (``fifo`` vs ``deficit_round_robin``),
concurrent ASGI HTTP load generation with route-template cardinality normalization, real host ``1080x1920``
H.264+AAC render throughput measurement, multi-window error-budget burn-rate SLO evaluation, and SQLite WAL
persistence with strict ``404`` scope isolation.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import json
import math
import re
import shutil
import sqlite3
import struct
import tempfile
import time
import uuid
import wave
import zlib
from collections import deque
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from video_studio import render as render_mod
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip

QueuePolicy = Literal["fifo", "deficit_round_robin"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_UUID_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_OR_INT_SEGMENT_RE = re.compile(r"^(?:\d+|[0-9a-fA-F]{16,64})$")
_PREFIXED_RANDOM_ID_RE = re.compile(r"^[a-z]{2,12}_[0-9a-fA-F]{12,64}$")


class LoadBenchmarkError(Exception):
    """Raised when benchmark inputs, fairness vectors, or SLO parameters are invalid."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class BenchmarkNotFoundError(LoadBenchmarkError):
    """Raised when a benchmark record does not exist inside the caller's scope."""

    status_code: int = 404

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


def _ensure_utc_datetime(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise LoadBenchmarkError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise LoadBenchmarkError(f"{field_name} must be timezone-aware UTC")
    return value.astimezone(UTC)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 1. Exact Latency Quantiles & Jain's Fairness Index
# ---------------------------------------------------------------------------


class LatencySummary(BaseModel):
    """Exact empirical distribution summary in milliseconds."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float


def _interpolated_quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def compute_latency_summary(samples_ms: Sequence[float]) -> LatencySummary:
    """Compute exact ``min``, ``p50``, ``p95``, ``p99``, ``max``, and ``mean`` in milliseconds."""
    cleaned: list[float] = []
    for raw in samples_ms:
        val = float(raw)
        if math.isnan(val) or math.isinf(val) or val < 0.0:
            raise LoadBenchmarkError(f"Invalid latency sample {raw!r}; must be finite and >= 0")
        cleaned.append(val)

    if not cleaned:
        return LatencySummary(
            count=0,
            min_ms=0.0,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
        )

    ordered = sorted(cleaned)
    total = math.fsum(ordered)
    return LatencySummary(
        count=len(ordered),
        min_ms=round(ordered[0], 4),
        p50_ms=round(_interpolated_quantile(ordered, 0.50), 4),
        p95_ms=round(_interpolated_quantile(ordered, 0.95), 4),
        p99_ms=round(_interpolated_quantile(ordered, 0.99), 4),
        max_ms=round(ordered[-1], 4),
        mean_ms=round(total / len(ordered), 4),
    )


def jains_fairness_index(allocations: Sequence[float]) -> float:
    """Compute Jain's fairness index $J = (\\sum x_i)^2 / (n \\sum x_i^2) \\in (0, 1]$."""
    if len(allocations) == 0:
        raise LoadBenchmarkError("allocations must be non-empty for Jain's fairness index")

    vals: list[float] = []
    for raw in allocations:
        val = float(raw)
        if math.isnan(val) or math.isinf(val) or val < 0.0:
            raise LoadBenchmarkError(f"Invalid allocation {raw!r} for Jain's fairness index; must be finite and >= 0")
        vals.append(val)

    n = len(vals)
    sum_x = math.fsum(vals)
    sum_sq = math.fsum(v * v for v in vals)
    if sum_sq == 0.0:
        return 1.0
    j_val = (sum_x * sum_x) / (n * sum_sq)
    return min(1.0, max(0.0, j_val))


# ---------------------------------------------------------------------------
# 2. Multi-Tenant Queue, Backpressure & Noisy-Neighbor Simulator
# ---------------------------------------------------------------------------


class QueuedJobArrival(BaseModel):
    """Single job submission event in a deterministic multi-tenant workload trace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    arrival_ms: float = Field(ge=0.0)
    estimated_render_ms: float = Field(gt=0.0)
    weight: float = Field(default=1.0, gt=0.0)
    steady_interactive: bool = False


class SimulatedJobOutcome(BaseModel):
    """Per-job admission, wait, execution, or 503 backpressure outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str
    tenant_id: str
    admitted: bool
    status_code: Literal[202, 503]
    arrival_ms: float
    start_ms: float | None = None
    complete_ms: float | None = None
    queue_wait_ms: float | None = None
    render_ms: float | None = None
    turnaround_ms: float | None = None
    retry_after_seconds: float | None = None


class TenantQueueStats(BaseModel):
    """Per-tenant admission, wait-time distribution, and contended service rate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    submitted_count: int
    admitted_count: int
    rejected_503_count: int
    queue_wait: LatencySummary
    turnaround: LatencySummary
    service_share_score: float


class QueueSimulationReport(BaseModel):
    """Aggregate and per-tenant results from ``simulate_queue_workload``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy: QueuePolicy
    worker_slots: int
    max_queue_depth: int
    per_tenant_max_concurrent_jobs: int
    submitted_count: int
    admitted_count: int
    rejected_503_count: int
    max_observed_queue_depth: int
    max_observed_tenant_concurrency: dict[str, int]
    retry_after_samples_s: tuple[float, ...]
    overall_queue_wait: LatencySummary
    steady_tenant_queue_wait: LatencySummary
    burst_tenant_queue_wait: LatencySummary
    per_tenant: dict[str, TenantQueueStats]
    jains_fairness_index: float
    throughput_jains_fairness: float
    job_outcomes: tuple[SimulatedJobOutcome, ...]


def simulate_queue_workload(
    arrivals: Sequence[QueuedJobArrival],
    *,
    worker_slots: int = 2,
    max_queue_depth: int = 64,
    per_tenant_max_concurrent_jobs: int = 2,
    policy: QueuePolicy = "deficit_round_robin",
    quantum_ms: float = 1000.0,
    steady_tenant_ids: Collection[str] | None = None,
) -> QueueSimulationReport:
    """Run an exact discrete-event multi-tenant queue simulation under ``fifo`` or ``deficit_round_robin``."""
    if worker_slots < 1:
        raise LoadBenchmarkError("worker_slots must be >= 1")
    if max_queue_depth < 1:
        raise LoadBenchmarkError("max_queue_depth must be >= 1")
    if per_tenant_max_concurrent_jobs < 1:
        raise LoadBenchmarkError("per_tenant_max_concurrent_jobs must be >= 1")
    if policy not in {"fifo", "deficit_round_robin"}:
        raise LoadBenchmarkError(f"Unsupported queue policy: {policy!r}")
    if quantum_ms <= 0.0 or math.isnan(quantum_ms) or math.isinf(quantum_ms):
        raise LoadBenchmarkError("quantum_ms must be finite and > 0")
    if len(arrivals) == 0:
        raise LoadBenchmarkError("arrivals must be non-empty")

    indexed_arrivals = sorted(
        enumerate(arrivals),
        key=lambda pair: (pair[1].arrival_ms, pair[0]),
    )
    outcomes: list[SimulatedJobOutcome | None] = [None] * len(arrivals)

    tenant_queues: dict[str, deque[tuple[int, QueuedJobArrival]]] = {}
    tenant_in_flight: dict[str, int] = {}
    max_tenant_conc: dict[str, int] = {}
    tenant_submitted: dict[str, int] = {}
    tenant_admitted: dict[str, int] = {}
    tenant_rejected: dict[str, int] = {}

    drr_ring: deque[str] = deque()
    drr_in_ring: set[str] = set()
    deficit_ms: dict[str, float] = {}

    # Running heap entries: (complete_ms, finish_seq, tenant_id, orig_idx)
    running_heap: list[tuple[float, int, str, int]] = []
    finish_seq_counter = 0
    waiting_total = 0
    max_observed_queue_depth = 0
    retry_after_samples: list[float] = []

    # Continuous-time multi-tenant contention accounting for Jain's fairness index:
    # Whenever >= 2 tenants simultaneously have unfinished work (running or queued),
    # integrate active_contended_ms[t] and worker_served_contended_ms[t].
    last_accounting_ms = indexed_arrivals[0][1].arrival_ms
    contended_active_ms: dict[str, float] = {}
    contended_served_ms: dict[str, float] = {}

    def _accrue_contention_interval(until_ms: float) -> None:
        nonlocal last_accounting_ms
        dt = until_ms - last_accounting_ms
        if dt > 0.0:
            unfinished_tenants = [
                tid for tid in tenant_submitted if tenant_in_flight.get(tid, 0) > 0 or bool(tenant_queues.get(tid))
            ]
            if len(unfinished_tenants) >= 2:
                for tid in unfinished_tenants:
                    contended_active_ms[tid] = contended_active_ms.get(tid, 0.0) + dt
                    in_fl = tenant_in_flight.get(tid, 0)
                    if in_fl > 0:
                        contended_served_ms[tid] = contended_served_ms.get(tid, 0.0) + (dt * in_fl)
        if until_ms > last_accounting_ms:
            last_accounting_ms = until_ms

    def _start_job(orig_idx: int, job: QueuedJobArrival, start_ms: float) -> None:
        nonlocal finish_seq_counter
        tid = job.tenant_id
        tenant_in_flight[tid] = tenant_in_flight.get(tid, 0) + 1
        if tenant_in_flight[tid] > max_tenant_conc.get(tid, 0):
            max_tenant_conc[tid] = tenant_in_flight[tid]
        comp_ms = start_ms + job.estimated_render_ms
        finish_seq_counter += 1
        heapq.heappush(running_heap, (comp_ms, finish_seq_counter, tid, orig_idx))
        outcomes[orig_idx] = SimulatedJobOutcome(
            job_id=job.job_id,
            tenant_id=tid,
            admitted=True,
            status_code=202,
            arrival_ms=round(job.arrival_ms, 4),
            start_ms=round(start_ms, 4),
            complete_ms=round(comp_ms, 4),
            queue_wait_ms=round(max(0.0, start_ms - job.arrival_ms), 4),
            render_ms=round(job.estimated_render_ms, 4),
            turnaround_ms=round(comp_ms - job.arrival_ms, 4),
            retry_after_seconds=None,
        )

    def _dispatch_waiting(now_ms: float) -> None:
        nonlocal waiting_total
        while len(running_heap) < worker_slots and waiting_total > 0:
            eligible_tenants = [
                tid
                for tid, q in tenant_queues.items()
                if q and tenant_in_flight.get(tid, 0) < per_tenant_max_concurrent_jobs
            ]
            if not eligible_tenants:
                break

            if policy == "fifo":
                chosen_tid = min(
                    eligible_tenants,
                    key=lambda tid: (
                        tenant_queues[tid][0][1].arrival_ms,
                        tenant_queues[tid][0][0],
                    ),
                )
                orig_idx, chosen_job = tenant_queues[chosen_tid].popleft()
                waiting_total -= 1
                _start_job(orig_idx, chosen_job, now_ms)
            else:
                eligible_set = set(eligible_tenants)
                chosen_pair: tuple[int, QueuedJobArrival] | None = None
                while chosen_pair is None:
                    # Fast-forward if only a single eligible tenant exists and its deficit is below head cost.
                    if len(eligible_set) == 1:
                        only_tid = next(iter(eligible_set))
                        head_cost = tenant_queues[only_tid][0][1].estimated_render_ms
                        if deficit_ms.get(only_tid, 0.0) < head_cost:
                            deficit_ms[only_tid] = head_cost

                    ring_len = len(drr_ring)
                    progressed = False
                    for _ in range(max(1, ring_len)):
                        tid = drr_ring[0]
                        t_queue = tenant_queues.get(tid)
                        if not t_queue:
                            drr_ring.popleft()
                            drr_in_ring.discard(tid)
                            deficit_ms[tid] = 0.0
                            continue
                        if tid not in eligible_set:
                            drr_ring.rotate(-1)
                            continue

                        progressed = True
                        head_idx, head_job = t_queue[0]
                        cur_def = deficit_ms.get(tid, 0.0)
                        if cur_def < head_job.estimated_render_ms:
                            cur_def += quantum_ms * head_job.weight
                            deficit_ms[tid] = cur_def

                        if cur_def >= head_job.estimated_render_ms:
                            t_queue.popleft()
                            waiting_total -= 1
                            deficit_ms[tid] = cur_def - head_job.estimated_render_ms
                            drr_ring.popleft()
                            if t_queue:
                                drr_ring.append(tid)
                            else:
                                drr_in_ring.discard(tid)
                                deficit_ms[tid] = 0.0
                            chosen_pair = (head_idx, head_job)
                            break

                        drr_ring.rotate(-1)

                    if not progressed and chosen_pair is None:
                        break

                if chosen_pair is None:
                    break
                orig_idx, chosen_job = chosen_pair
                _start_job(orig_idx, chosen_job, now_ms)

    def _advance_completions_until(cutoff_ms: float) -> None:
        while running_heap and running_heap[0][0] <= cutoff_ms:
            t_done = running_heap[0][0]
            _accrue_contention_interval(t_done)
            while running_heap and running_heap[0][0] == t_done:
                _, _, done_tid, _ = heapq.heappop(running_heap)
                tenant_in_flight[done_tid] = max(0, tenant_in_flight.get(done_tid, 0) - 1)
            _dispatch_waiting(t_done)

    for orig_idx, job in indexed_arrivals:
        t_arr = float(job.arrival_ms)
        _advance_completions_until(t_arr)
        _accrue_contention_interval(t_arr)

        tid = job.tenant_id
        tenant_submitted[tid] = tenant_submitted.get(tid, 0) + 1
        tenant_queues.setdefault(tid, deque())
        tenant_in_flight.setdefault(tid, 0)
        max_tenant_conc.setdefault(tid, 0)

        can_start_immediately = (
            waiting_total == 0
            and len(running_heap) < worker_slots
            and tenant_in_flight[tid] < per_tenant_max_concurrent_jobs
        )
        if can_start_immediately:
            tenant_admitted[tid] = tenant_admitted.get(tid, 0) + 1
            if policy == "deficit_round_robin":
                # Charge unqueued burst starts against initial deficit (floored at -quantum_ms)
                # so newly arriving idle interactive tenants are not stuck behind an already-running burst.
                deficit_ms[tid] = max(-quantum_ms, deficit_ms.get(tid, 0.0) - job.estimated_render_ms)
            _start_job(orig_idx, job, t_arr)
            continue

        if waiting_total >= max_queue_depth:
            tenant_rejected[tid] = tenant_rejected.get(tid, 0) + 1
            rem_running_ms = math.fsum(max(0.0, comp_ms - t_arr) for comp_ms, _, _, _ in running_heap)
            rem_queued_ms = math.fsum(
                q_job.estimated_render_ms for q_deque in tenant_queues.values() for _, q_job in q_deque
            )
            est_retry_s = max(0.05, round(((rem_running_ms + rem_queued_ms) / worker_slots) / 1000.0, 4))
            retry_after_samples.append(est_retry_s)
            outcomes[orig_idx] = SimulatedJobOutcome(
                job_id=job.job_id,
                tenant_id=tid,
                admitted=False,
                status_code=503,
                arrival_ms=round(t_arr, 4),
                retry_after_seconds=est_retry_s,
            )
            continue

        tenant_admitted[tid] = tenant_admitted.get(tid, 0) + 1
        tenant_queues[tid].append((orig_idx, job))
        waiting_total += 1
        if waiting_total > max_observed_queue_depth:
            max_observed_queue_depth = waiting_total
        if policy == "deficit_round_robin" and tid not in drr_in_ring:
            drr_ring.append(tid)
            drr_in_ring.add(tid)
            deficit_ms.setdefault(tid, 0.0)

        _dispatch_waiting(t_arr)

    _advance_completions_until(float("inf"))

    finalized_outcomes = tuple(o for o in outcomes if o is not None)
    explicit_steady_ids = set(steady_tenant_ids) if steady_tenant_ids is not None else None
    inferred_steady_ids = {a.tenant_id for a in arrivals if a.steady_interactive}
    steady_set = explicit_steady_ids if explicit_steady_ids is not None else inferred_steady_ids
    if not steady_set:
        # Fallback heuristic if caller tagged neither: tenants submitting <= median count.
        counts_sorted = sorted(tenant_submitted.values())
        med = counts_sorted[len(counts_sorted) // 2]
        steady_set = {t for t, c in tenant_submitted.items() if c <= med}

    overall_waits: list[float] = []
    steady_waits: list[float] = []
    burst_waits: list[float] = []
    waits_by_tenant: dict[str, list[float]] = {t: [] for t in tenant_submitted}
    turnarounds_by_tenant: dict[str, list[float]] = {t: [] for t in tenant_submitted}

    for out in finalized_outcomes:
        if out.admitted and out.queue_wait_ms is not None and out.turnaround_ms is not None:
            overall_waits.append(out.queue_wait_ms)
            waits_by_tenant[out.tenant_id].append(out.queue_wait_ms)
            turnarounds_by_tenant[out.tenant_id].append(out.turnaround_ms)
            if out.tenant_id in steady_set:
                steady_waits.append(out.queue_wait_ms)
            else:
                burst_waits.append(out.queue_wait_ms)

    per_tenant_stats: dict[str, TenantQueueStats] = {}
    fairness_vector: list[float] = []
    admitted_vector: list[float] = []

    for tid in sorted(tenant_submitted):
        adm = tenant_admitted.get(tid, 0)
        rej = tenant_rejected.get(tid, 0)
        act_ms = contended_active_ms.get(tid, 0.0)
        srv_ms = contended_served_ms.get(tid, 0.0)
        if act_ms > 0.0:
            share_score = srv_ms / act_ms
        else:
            share_score = 1.0 if adm > 0 else 0.0
        fairness_vector.append(share_score)
        admitted_vector.append(float(adm))
        per_tenant_stats[tid] = TenantQueueStats(
            tenant_id=tid,
            submitted_count=tenant_submitted[tid],
            admitted_count=adm,
            rejected_503_count=rej,
            queue_wait=compute_latency_summary(waits_by_tenant[tid]),
            turnaround=compute_latency_summary(turnarounds_by_tenant[tid]),
            service_share_score=round(share_score, 6),
        )

    return QueueSimulationReport(
        policy=policy,
        worker_slots=worker_slots,
        max_queue_depth=max_queue_depth,
        per_tenant_max_concurrent_jobs=per_tenant_max_concurrent_jobs,
        submitted_count=len(arrivals),
        admitted_count=sum(tenant_admitted.values()),
        rejected_503_count=sum(tenant_rejected.values()),
        max_observed_queue_depth=max_observed_queue_depth,
        max_observed_tenant_concurrency=dict(sorted(max_tenant_conc.items())),
        retry_after_samples_s=tuple(retry_after_samples),
        overall_queue_wait=compute_latency_summary(overall_waits),
        steady_tenant_queue_wait=compute_latency_summary(steady_waits),
        burst_tenant_queue_wait=compute_latency_summary(burst_waits),
        per_tenant=per_tenant_stats,
        jains_fairness_index=round(jains_fairness_index(fairness_vector), 6),
        throughput_jains_fairness=round(jains_fairness_index(admitted_vector), 6),
        job_outcomes=finalized_outcomes,
    )


# ---------------------------------------------------------------------------
# 3. Async ASGI HTTP Load Harness
# ---------------------------------------------------------------------------


def normalize_route_template(method: str, raw_path: str) -> str:
    """Normalize dynamic UUID, hex, and integer path segments to ``{id}`` to prevent metric cardinality leaks."""
    path_only = raw_path.split("?", 1)[0].strip() or "/"
    segments = [seg for seg in path_only.split("/") if seg]
    normalized_segments: list[str] = []
    for seg in segments:
        if _UUID_SEGMENT_RE.match(seg) or _HEX_OR_INT_SEGMENT_RE.match(seg) or _PREFIXED_RANDOM_ID_RE.match(seg):
            normalized_segments.append("{id}")
        else:
            normalized_segments.append(seg)
    norm_path = "/" + "/".join(normalized_segments) if normalized_segments else "/"
    return f"{method.upper()} {norm_path}"


class AsgiBenchmarkRequest(BaseModel):
    """Single HTTP request descriptor for ``run_asgi_load_benchmark``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1)
    method: HttpMethod = "GET"
    path: str = Field(min_length=1)
    route_template: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: Any = None


class RouteLoadStats(BaseModel):
    """Aggregated status counts and latency quantiles per normalized route template."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    route_template: str
    total_requests: int
    status_2xx: int
    status_429: int
    status_503: int
    status_5xx: int
    status_4xx_other: int
    retry_after_samples_s: tuple[float, ...]
    latency: LatencySummary


class AsgiLoadReport(BaseModel):
    """Summary of an async multi-tenant ASGI load benchmark run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    concurrency: int
    wall_elapsed_ms: float
    requests_per_second: float
    total_requests: int
    status_2xx: int
    status_429: int
    status_503: int
    status_5xx: int
    status_4xx_other: int
    retried_429_count: int
    overall_latency: LatencySummary
    read_latency: LatencySummary
    per_route: dict[str, RouteLoadStats]
    per_tenant_2xx: dict[str, int]
    tenant_fairness_jains: float


def _parse_retry_after_header(raw_header: str | None) -> float | None:
    if not raw_header:
        return None
    try:
        val = float(raw_header.strip())
    except ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val < 0.0:
        return None
    return val


async def run_asgi_load_benchmark(
    app: Any,
    requests: Sequence[AsgiBenchmarkRequest],
    *,
    concurrency: int = 20,
    base_url: str = "http://benchmark.local",
    honor_retry_after: bool = False,
    max_429_retries: int = 1,
    max_retry_sleep_s: float = 0.05,
    timeout_s: float = 30.0,
) -> AsgiLoadReport:
    """Drive ``app`` concurrently via ``httpx.ASGITransport`` and classify outcomes by route template."""
    if concurrency < 1:
        raise LoadBenchmarkError("concurrency must be >= 1")
    if len(requests) == 0:
        raise LoadBenchmarkError("requests must be non-empty")
    if max_429_retries < 0:
        raise LoadBenchmarkError("max_429_retries must be >= 0")

    sem = asyncio.Semaphore(concurrency)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    recorded_outcomes: list[tuple[str, str, HttpMethod, int, float, float | None]] = []
    retried_429_total = 0

    async with httpx.AsyncClient(transport=transport, base_url=base_url, timeout=timeout_s) as client:

        async def _run_one(req: AsgiBenchmarkRequest) -> None:
            nonlocal retried_429_total
            route_key = (
                req.route_template.strip() if req.route_template else normalize_route_template(req.method, req.path)
            )
            attempts = 0
            while True:
                async with sem:
                    t0 = time.perf_counter()
                    resp = await client.request(
                        req.method,
                        req.path,
                        headers=req.headers,
                        json=req.json_body,
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0

                retry_hdr = _parse_retry_after_header(resp.headers.get("Retry-After"))
                recorded_outcomes.append(
                    (req.tenant_id, route_key, req.method, resp.status_code, elapsed_ms, retry_hdr)
                )

                if honor_retry_after and resp.status_code == 429 and attempts < max_429_retries:
                    attempts += 1
                    retried_429_total += 1
                    sleep_s = min(max_retry_sleep_s, retry_hdr if retry_hdr is not None else 0.01)
                    if sleep_s > 0.0:
                        await asyncio.sleep(sleep_s)
                    continue
                break

        wall_t0 = time.perf_counter()
        await asyncio.gather(*(_run_one(r) for r in requests))
        wall_elapsed_ms = max(0.001, (time.perf_counter() - wall_t0) * 1000.0)

    overall_latencies: list[float] = []
    read_latencies: list[float] = []
    route_buckets: dict[str, dict[str, Any]] = {}
    tenant_2xx: dict[str, int] = {r.tenant_id: 0 for r in requests}

    s_2xx = 0
    s_429 = 0
    s_503 = 0
    s_5xx = 0
    s_4xx_other = 0

    for tid, route_key, method, code, lat_ms, retry_s in recorded_outcomes:
        overall_latencies.append(lat_ms)
        if method == "GET":
            read_latencies.append(lat_ms)

        bucket = route_buckets.setdefault(
            route_key,
            {
                "total": 0,
                "2xx": 0,
                "429": 0,
                "503": 0,
                "5xx": 0,
                "4xx_other": 0,
                "retry_after": [],
                "latencies": [],
            },
        )
        bucket["total"] += 1
        bucket["latencies"].append(lat_ms)
        if retry_s is not None and code in {429, 503}:
            bucket["retry_after"].append(round(retry_s, 4))

        if 200 <= code < 300:
            s_2xx += 1
            bucket["2xx"] += 1
            tenant_2xx[tid] = tenant_2xx.get(tid, 0) + 1
        elif code == 429:
            s_429 += 1
            bucket["429"] += 1
        elif code == 503:
            s_503 += 1
            bucket["503"] += 1
        elif code >= 500:
            s_5xx += 1
            bucket["5xx"] += 1
        elif 400 <= code < 500:
            s_4xx_other += 1
            bucket["4xx_other"] += 1

    per_route_stats: dict[str, RouteLoadStats] = {}
    for route_key in sorted(route_buckets):
        b = route_buckets[route_key]
        per_route_stats[route_key] = RouteLoadStats(
            route_template=route_key,
            total_requests=b["total"],
            status_2xx=b["2xx"],
            status_429=b["429"],
            status_503=b["503"],
            status_5xx=b["5xx"],
            status_4xx_other=b["4xx_other"],
            retry_after_samples_s=tuple(b["retry_after"]),
            latency=compute_latency_summary(b["latencies"]),
        )

    total_reqs = len(recorded_outcomes)
    rps = total_reqs / (wall_elapsed_ms / 1000.0)
    sorted_tenant_2xx = dict(sorted(tenant_2xx.items()))
    tenant_fairness = jains_fairness_index([float(v) for v in sorted_tenant_2xx.values()])

    return AsgiLoadReport(
        concurrency=concurrency,
        wall_elapsed_ms=round(wall_elapsed_ms, 4),
        requests_per_second=round(rps, 4),
        total_requests=total_reqs,
        status_2xx=s_2xx,
        status_429=s_429,
        status_503=s_503,
        status_5xx=s_5xx,
        status_4xx_other=s_4xx_other,
        retried_429_count=retried_429_total,
        overall_latency=compute_latency_summary(overall_latencies),
        read_latency=compute_latency_summary(read_latencies),
        per_route=per_route_stats,
        per_tenant_2xx=sorted_tenant_2xx,
        tenant_fairness_jains=round(tenant_fairness, 6),
    )


# ---------------------------------------------------------------------------
# 4. Real Host Render Throughput Probe (Pure-Stdlib Asset Synthesis + FFmpeg)
# ---------------------------------------------------------------------------


class RenderThroughputReport(BaseModel):
    """Measured wall-clock render speed and verified output stream metrics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    output_path: str
    width: int
    height: int
    fps: int
    video_codec: str
    audio_codec: str
    video_duration_ms: int
    render_ms: float
    realtime_factor: float
    ms_per_video_second: float
    size_bytes: int
    bitrate_kbps: float


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_synthetic_rgb_png(path: Path, *, width: int = 360, height: int = 640) -> str:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        r = (32 + (y * 160) // max(1, height)) & 0xFF
        g = 68
        b = (180 - (y * 120) // max(1, height)) & 0xFF
        row_rgb = bytes((r, g, b)) * width
        raw_rows.extend(row_rgb)

    compressed = zlib.compress(bytes(raw_rows), level=6)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return hashlib.sha256(png_bytes).hexdigest()


def _write_synthetic_pcm_wav(path: Path, *, duration_ms: int, sample_rate: int = 44_100) -> str:
    num_samples = max(1, round(sample_rate * (duration_ms / 1000.0)))
    frames = bytearray(num_samples * 2)
    freq_hz = 220.0
    amp = 4096.0
    two_pi_f = 2.0 * math.pi * freq_hz / sample_rate
    for i in range(num_samples):
        sample = int(amp * math.sin(two_pi_f * i))
        struct.pack_into("<h", frames, i * 2, sample)

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_synthetic_benchmark_timeline(
    asset_root: Path,
    *,
    duration_ms: int = 1000,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
) -> Timeline:
    """Create a self-contained ``Timeline`` + PNG/WAV assets requiring zero external media."""
    if duration_ms < 300:
        raise LoadBenchmarkError("duration_ms must be >= 300")
    img_rel = "bench_visual.png"
    wav_rel = "bench_audio.wav"
    img_sha = _write_synthetic_rgb_png(asset_root / img_rel)
    wav_sha = _write_synthetic_pcm_wav(asset_root / wav_rel, duration_ms=duration_ms)

    prov = Provenance(source="synthetic-load-benchmark", license="CC0-1.0")
    return Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=duration_ms,
        assets=[
            Asset(id="vis_01", kind="image", path=img_rel, sha256=img_sha, provenance=prov),
            Asset(id="aud_01", kind="audio", path=wav_rel, sha256=wav_sha, provenance=prov),
        ],
        items=[
            VisualClip(asset_id="vis_01", start_ms=0, duration_ms=duration_ms, motion="zoom_in"),
            AudioClip(asset_id="aud_01", start_ms=0, duration_ms=duration_ms, gain_db=-6.0),
            Caption(
                text="Load benchmark throughput probe",
                start_ms=0,
                duration_ms=min(duration_ms, 900),
            ),
        ],
    )


def measure_render_throughput(
    output_path: Path | str,
    *,
    timeline: Timeline | None = None,
    asset_root: Path | str | None = None,
    work_dir: Path | str | None = None,
    duration_ms: int = 1000,
    timeout_s: int = 180,
) -> RenderThroughputReport:
    """Render a real ``1080x1920`` H.264+AAC MP4 and measure wall-clock render throughput."""
    out_p = Path(output_path)
    temp_ctx = tempfile.TemporaryDirectory(prefix="render-bench-") if (asset_root is None or work_dir is None) else None
    try:
        base_tmp = Path(temp_ctx.name) if temp_ctx is not None else Path(".")
        a_root = Path(asset_root) if asset_root is not None else (base_tmp / "assets")
        w_dir = Path(work_dir) if work_dir is not None else (base_tmp / "work")
        a_root.mkdir(parents=True, exist_ok=True)
        w_dir.mkdir(parents=True, exist_ok=True)

        tl = timeline if timeline is not None else build_synthetic_benchmark_timeline(a_root, duration_ms=duration_ms)

        t0 = time.perf_counter()
        render_mod.render(tl, a_root, w_dir, out_p, timeout_s=timeout_s)
        render_ms = max(0.001, (time.perf_counter() - t0) * 1000.0)

        verified = render_mod.verify_output(out_p, tl)
    finally:
        if temp_ctx is not None:
            shutil.rmtree(temp_ctx.name, ignore_errors=True)

    vid_dur_ms = int(verified["duration_ms"])
    size_bytes = int(verified["size_bytes"])
    vid_seconds = max(0.001, vid_dur_ms / 1000.0)
    realtime_factor = vid_dur_ms / render_ms
    ms_per_sec = render_ms / vid_seconds
    bitrate_kbps = (size_bytes * 8.0) / vid_seconds / 1000.0

    return RenderThroughputReport(
        output_path=str(out_p),
        width=int(verified["width"]),
        height=int(verified["height"]),
        fps=tl.fps,
        video_codec=str(verified["video_codec"]),
        audio_codec=str(verified["audio_codec"]),
        video_duration_ms=vid_dur_ms,
        render_ms=round(render_ms, 4),
        realtime_factor=round(realtime_factor, 4),
        ms_per_video_second=round(ms_per_sec, 4),
        size_bytes=size_bytes,
        bitrate_kbps=round(bitrate_kbps, 4),
    )


# ---------------------------------------------------------------------------
# 5. SLO & Multi-Window Error-Budget Burn-Rate Gate + SQLite WAL Store
# ---------------------------------------------------------------------------


class SloTargets(BaseModel):
    """Production Service Level Objective thresholds and multi-window burn-rate triggers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    availability_target: float = Field(default=0.995, gt=0.0, lt=1.0)
    read_p95_ms_max: float = Field(default=250.0, gt=0.0)
    queue_wait_p95_ms_max: float = Field(default=5000.0, gt=0.0)
    render_ms_per_video_second_max: float = Field(default=15_000.0, gt=0.0)
    jains_fairness_min: float = Field(default=0.75, gt=0.0, le=1.0)
    fast_burn_threshold: float = Field(default=14.4, gt=0.0)
    slow_burn_threshold: float = Field(default=6.0, gt=0.0)


class WindowHttpCounts(BaseModel):
    """HTTP response counters over an observation window for availability & burn-rate math."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_requests: int = Field(ge=0)
    status_429: int = Field(default=0, ge=0)
    status_5xx: int = Field(default=0, ge=0)


class SloVerdict(BaseModel):
    """Evaluated SLO and multi-window error-budget burn-rate verdict."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    benchmark_id: str
    scope_id: str
    passed: bool
    availability: float
    error_budget_fraction: float
    short_window_burn_rate: float
    long_window_burn_rate: float
    fast_burn_page: bool
    slow_burn_ticket: bool
    read_p95_ms: float
    queue_wait_p95_ms: float
    render_ms_per_video_second: float
    jains_fairness_index: float
    violations: tuple[str, ...]
    evaluated_at: datetime


def _window_error_rate(counts: WindowHttpCounts, *, label: str) -> float:
    if counts.status_429 + counts.status_5xx > counts.total_requests:
        raise LoadBenchmarkError(
            f"{label} status_429 + status_5xx ({counts.status_429 + counts.status_5xx}) "
            f"exceeds total_requests ({counts.total_requests})"
        )
    non_throttled = counts.total_requests - counts.status_429
    if non_throttled <= 0:
        return 0.0
    return counts.status_5xx / non_throttled


def evaluate_slo_report(
    targets: SloTargets,
    *,
    scope_id: str = "global",
    benchmark_id: str | None = None,
    http_counts: WindowHttpCounts | None = None,
    asgi_report: AsgiLoadReport | None = None,
    short_window: WindowHttpCounts | None = None,
    long_window: WindowHttpCounts | None = None,
    read_p95_ms: float | None = None,
    queue_wait_p95_ms: float | None = None,
    queue_report: QueueSimulationReport | None = None,
    render_ms_per_video_second: float | None = None,
    render_report: RenderThroughputReport | None = None,
    jains_fairness: float | None = None,
    now: datetime | None = None,
) -> SloVerdict:
    """Evaluate availability, latency p95s, Jain's fairness floor, and multi-window error-budget burn."""
    if not _SAFE_ID_RE.match(scope_id):
        raise LoadBenchmarkError(f"Invalid scope_id: {scope_id!r}")
    resolved_bench_id = benchmark_id if benchmark_id is not None else f"bench_{uuid.uuid4().hex}"
    if not _SAFE_ID_RE.match(resolved_bench_id):
        raise LoadBenchmarkError(f"Invalid benchmark_id: {resolved_bench_id!r}")

    eval_ts = _ensure_utc_datetime(now, field_name="now") if now is not None else datetime.now(UTC)

    primary_counts: WindowHttpCounts
    if http_counts is not None:
        primary_counts = http_counts
    elif asgi_report is not None:
        primary_counts = WindowHttpCounts(
            total_requests=asgi_report.total_requests,
            status_429=asgi_report.status_429,
            status_5xx=asgi_report.status_5xx,
        )
    else:
        raise LoadBenchmarkError("Either http_counts or asgi_report must be provided")

    eff_read_p95 = (
        float(read_p95_ms)
        if read_p95_ms is not None
        else (asgi_report.read_latency.p95_ms if asgi_report is not None else 0.0)
    )
    eff_queue_p95 = (
        float(queue_wait_p95_ms)
        if queue_wait_p95_ms is not None
        else (queue_report.steady_tenant_queue_wait.p95_ms if queue_report is not None else 0.0)
    )
    eff_render_ms_per_s = (
        float(render_ms_per_video_second)
        if render_ms_per_video_second is not None
        else (render_report.ms_per_video_second if render_report is not None else 0.0)
    )
    eff_fairness = (
        float(jains_fairness)
        if jains_fairness is not None
        else (queue_report.jains_fairness_index if queue_report is not None else 1.0)
    )

    for metric_name, metric_val in (
        ("read_p95_ms", eff_read_p95),
        ("queue_wait_p95_ms", eff_queue_p95),
        ("render_ms_per_video_second", eff_render_ms_per_s),
        ("jains_fairness", eff_fairness),
    ):
        if math.isnan(metric_val) or math.isinf(metric_val) or metric_val < 0.0:
            raise LoadBenchmarkError(f"{metric_name} must be finite and >= 0")
    if eff_fairness > 1.0:
        raise LoadBenchmarkError("jains_fairness must be <= 1.0")

    overall_err_rate = _window_error_rate(primary_counts, label="http_counts")
    short_err_rate = (
        _window_error_rate(short_window, label="short_window") if short_window is not None else overall_err_rate
    )
    long_err_rate = (
        _window_error_rate(long_window, label="long_window") if long_window is not None else overall_err_rate
    )

    availability = 1.0 - overall_err_rate
    error_budget = 1.0 - targets.availability_target
    short_burn = short_err_rate / error_budget
    long_burn = long_err_rate / error_budget

    fast_burn_page = short_burn >= targets.fast_burn_threshold and long_burn >= targets.fast_burn_threshold
    slow_burn_ticket = short_burn >= targets.slow_burn_threshold and long_burn >= targets.slow_burn_threshold

    violations: list[str] = []
    if availability < targets.availability_target:
        violations.append(f"availability {availability:.6f} < target {targets.availability_target:.6f}")
    if fast_burn_page:
        violations.append(
            f"fast_burn_page triggered: short_burn={short_burn:.2f}x, long_burn={long_burn:.2f}x "
            f"(>= {targets.fast_burn_threshold:.2f}x)"
        )
    elif slow_burn_ticket:
        violations.append(
            f"slow_burn_ticket triggered: short_burn={short_burn:.2f}x, long_burn={long_burn:.2f}x "
            f"(>= {targets.slow_burn_threshold:.2f}x)"
        )
    if eff_read_p95 > targets.read_p95_ms_max:
        violations.append(f"read_p95_ms {eff_read_p95:.2f} > max {targets.read_p95_ms_max:.2f}")
    if eff_queue_p95 > targets.queue_wait_p95_ms_max:
        violations.append(f"queue_wait_p95_ms {eff_queue_p95:.2f} > max {targets.queue_wait_p95_ms_max:.2f}")
    if eff_render_ms_per_s > targets.render_ms_per_video_second_max:
        violations.append(
            f"render_ms_per_video_second {eff_render_ms_per_s:.2f} > max {targets.render_ms_per_video_second_max:.2f}"
        )
    if eff_fairness < targets.jains_fairness_min:
        violations.append(f"jains_fairness_index {eff_fairness:.4f} < min {targets.jains_fairness_min:.4f}")

    return SloVerdict(
        benchmark_id=resolved_bench_id,
        scope_id=scope_id,
        passed=len(violations) == 0,
        availability=round(availability, 8),
        error_budget_fraction=round(error_budget, 8),
        short_window_burn_rate=round(short_burn, 6),
        long_window_burn_rate=round(long_burn, 6),
        fast_burn_page=fast_burn_page,
        slow_burn_ticket=slow_burn_ticket,
        read_p95_ms=round(eff_read_p95, 4),
        queue_wait_p95_ms=round(eff_queue_p95, 4),
        render_ms_per_video_second=round(eff_render_ms_per_s, 4),
        jains_fairness_index=round(eff_fairness, 6),
        violations=tuple(violations),
        evaluated_at=eval_ts,
    )


class BenchmarkRunRecord(BaseModel):
    """Persisted benchmark envelope stored in ``LoadBenchmarkStore``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    benchmark_id: str
    scope_id: str
    verdict: SloVerdict
    queue_report: QueueSimulationReport | None = None
    asgi_report: AsgiLoadReport | None = None
    render_report: RenderThroughputReport | None = None


_INIT_BENCHMARK_STORE_SQL = """
CREATE TABLE IF NOT EXISTS load_benchmark_runs (
    scope_id TEXT NOT NULL,
    benchmark_id TEXT NOT NULL,
    passed INTEGER NOT NULL,
    evaluated_at TEXT NOT NULL,
    record_json TEXT NOT NULL,
    PRIMARY KEY (scope_id, benchmark_id)
);

CREATE INDEX IF NOT EXISTS idx_load_benchmark_runs_scope_evaluated
    ON load_benchmark_runs (scope_id, evaluated_at DESC);
"""


class LoadBenchmarkStore:
    """SQLite WAL store for benchmark runs and SLO verdicts with strict 404 scope isolation."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_INIT_BENCHMARK_STORE_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def save_benchmark_record(
        self,
        verdict: SloVerdict,
        *,
        queue_report: QueueSimulationReport | None = None,
        asgi_report: AsgiLoadReport | None = None,
        render_report: RenderThroughputReport | None = None,
    ) -> BenchmarkRunRecord:
        record = BenchmarkRunRecord(
            benchmark_id=verdict.benchmark_id,
            scope_id=verdict.scope_id,
            verdict=verdict,
            queue_report=queue_report,
            asgi_report=asgi_report,
            render_report=render_report,
        )
        payload_json = _canonical_json(record.model_dump(mode="json"))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO load_benchmark_runs (
                    scope_id, benchmark_id, passed, evaluated_at, record_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_id, benchmark_id) DO UPDATE SET
                    passed = excluded.passed,
                    evaluated_at = excluded.evaluated_at,
                    record_json = excluded.record_json
                """,
                (
                    verdict.scope_id,
                    verdict.benchmark_id,
                    1 if verdict.passed else 0,
                    verdict.evaluated_at.astimezone(UTC).isoformat(),
                    payload_json,
                ),
            )
        return record

    def get_benchmark_record(self, scope_id: str, benchmark_id: str) -> BenchmarkRunRecord:
        row = self._conn.execute(
            "SELECT record_json FROM load_benchmark_runs WHERE scope_id = ? AND benchmark_id = ?",
            (scope_id, benchmark_id),
        ).fetchone()
        if row is None:
            raise BenchmarkNotFoundError(f"Benchmark {benchmark_id!r} not found")
        return BenchmarkRunRecord.model_validate_json(str(row["record_json"]))

    def list_benchmark_records(
        self,
        scope_id: str,
        *,
        limit: int = 50,
    ) -> list[BenchmarkRunRecord]:
        if limit <= 0:
            raise LoadBenchmarkError("limit must be > 0")
        rows = self._conn.execute(
            """
            SELECT record_json FROM load_benchmark_runs
            WHERE scope_id = ?
            ORDER BY evaluated_at DESC, benchmark_id DESC
            LIMIT ?
            """,
            (scope_id, limit),
        ).fetchall()
        return [BenchmarkRunRecord.model_validate_json(str(r["record_json"])) for r in rows]

    def delete_benchmark_record(self, scope_id: str, benchmark_id: str) -> None:
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM load_benchmark_runs WHERE scope_id = ? AND benchmark_id = ?",
                (scope_id, benchmark_id),
            )
            if cur.rowcount == 0:
                raise BenchmarkNotFoundError(f"Benchmark {benchmark_id!r} not found")
