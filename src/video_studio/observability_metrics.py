"""Bounded-cardinality Prometheus metrics for budget burn, deferred jobs, Celery queues, and worker loops.

All metrics register on `video_studio.observability.REGISTRY` so `render_prometheus()` and `GET /metrics`
emit a single canonical Prometheus text exposition document with no duplicate metric families.

Because Prometheus scrapes `api:8080/metrics` while renders and supervisors run in separate `worker` /
`worker-fast` containers, `refresh_observability_metrics()` reconciles Postgres ledger/job aggregates and
Redis queue lengths / supervisor heartbeats on every scrape without ever failing `/metrics` on a transient
Redis error.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio.config import Settings, get_settings
from video_studio.db import AgentLedgerEntry, Job
from video_studio.observability import (
    REGISTRY,
    Counter,
    Gauge,
    worker_loop_last_run_timestamp_seconds,
)

log = logging.getLogger(__name__)

MICROS_PER_USD = 1_000_000
DEFER_COUNT_KEY = "_defer_count"

CELERY_QUEUES: tuple[str, ...] = ("render", "fast", "publish")
WORKER_SUPERVISOR_LOOPS: tuple[str, ...] = ("reaper", "webhook", "agent-schedules")
WORKER_LOOP_REDIS_KEY = "vs:worker:loop_last_run"

KNOWN_BUDGET_PROVIDERS: frozenset[str] = frozenset(
    {
        "agent",
        "anthropic",
        "deepgram",
        "director",
        "fal",
        "fish_audio",
        "google",
        "ollama",
        "openai",
        "openrouter",
        "pexels",
        "pixabay",
        "replicate",
        "voicebox",
        "other",
    }
)

_PROVIDER_PREFIX_MAP: tuple[tuple[str, str], ...] = (
    ("anthropic", "anthropic"),
    ("claude", "anthropic"),
    ("openai", "openai"),
    ("gpt-", "openai"),
    ("o1-", "openai"),
    ("o3-", "openai"),
    ("google", "google"),
    ("gemini", "google"),
    ("openrouter", "openrouter"),
    ("replicate", "replicate"),
    ("fal", "fal"),
    ("deepgram", "deepgram"),
    ("fish_audio", "fish_audio"),
    ("fish-audio", "fish_audio"),
    ("fishaudio", "fish_audio"),
    ("voicebox", "voicebox"),
    ("ollama", "ollama"),
    ("pexels", "pexels"),
    ("pixabay", "pixabay"),
    ("director", "director"),
    ("agent", "agent"),
)


def normalize_provider_label(provider: str | None, *, entry_kind: str = "provider") -> str:
    """Map an arbitrary provider or model string onto the strictly bounded `KNOWN_BUDGET_PROVIDERS` set."""
    if not provider or not isinstance(provider, str):
        return "agent" if entry_kind == "agent" else "other"
    cleaned = provider.strip().lower()
    if not cleaned or "://" in cleaned:
        return "other"
    if cleaned in KNOWN_BUDGET_PROVIDERS:
        return cleaned
    head = cleaned.split("/", 1)[0]
    if head in KNOWN_BUDGET_PROVIDERS:
        return head
    for prefix, canonical in _PROVIDER_PREFIX_MAP:
        if cleaned == prefix or cleaned.startswith((f"{prefix}-", f"{prefix}_", f"{prefix}:", f"{prefix}.")):
            return canonical
        if head == prefix or head.startswith((f"{prefix}-", f"{prefix}_")):
            return canonical
    return "other"


def _get_or_register_counter(name: str, documentation: str, label_names: tuple[str, ...] = ()) -> Counter:
    existing = REGISTRY._metrics.get(name)
    if isinstance(existing, Counter):
        return existing
    return REGISTRY.counter(name, documentation, label_names)


def _get_or_register_gauge(name: str, documentation: str, label_names: tuple[str, ...] = ()) -> Gauge:
    existing = REGISTRY._metrics.get(name)
    if isinstance(existing, Gauge):
        return existing
    return REGISTRY.gauge(name, documentation, label_names)


vs_budget_settled_usd_total = _get_or_register_counter(
    "vs_budget_settled_usd_total",
    "Total settled paid provider and agent spend in USD by normalized provider.",
    ("provider",),
)
vs_budget_uncertain_entries = _get_or_register_gauge(
    "vs_budget_uncertain_entries",
    "Current count of un-reconciled ledger entries in state=uncertain (all tenants).",
)
vs_budget_overage_total = _get_or_register_counter(
    "vs_budget_overage_total",
    "Total provider settlements that exceeded a configured job, tenant, or deployment USD cap.",
)
vs_jobs_deferred_total = _get_or_register_counter(
    "vs_jobs_deferred_total",
    "Total JobDeferred concurrency-limit deferrals across workers.",
)
vs_queue_depth = _get_or_register_gauge(
    "vs_queue_depth",
    "Current queued task count per Celery queue.",
    ("queue",),
)

# Emit explicit 0 baselines for bounded gauges immediately on startup so alerts and scrapes never see gaps.
vs_budget_uncertain_entries.set(0)
for _queue in CELERY_QUEUES:
    vs_queue_depth.set(0, queue=_queue)


def sync_counter_floor(counter: Counter, target: float, **labels: Any) -> None:
    """Advance a monotonic counter to at least `target` without ever decreasing it."""
    value = float(target)
    if not math.isfinite(value) or value <= 0.0:
        return
    key = counter._resolve((), labels)
    with counter._lock:
        current = float(counter._series.get(key, 0.0))
        if value > current:
            counter._series[key] = value


def sync_gauge_max(gauge: Gauge, value: float, **labels: Any) -> None:
    """Keep the newest (largest) timestamp observed across local process and shared Redis state."""
    numeric = float(value)
    if not math.isfinite(numeric):
        return
    key = gauge._resolve((), labels)
    with gauge._lock:
        current = gauge._series.get(key)
        if current is None or numeric > float(current):
            gauge._series[key] = numeric


def record_budget_settled(provider: str | None, usd: float, *, entry_kind: str = "provider") -> None:
    """Increment `vs_budget_settled_usd_total` for a confirmed settlement using a bounded provider label."""
    if not math.isfinite(usd) or usd <= 0:
        return
    vs_budget_settled_usd_total.inc(
        provider=normalize_provider_label(provider, entry_kind=entry_kind), amount=float(usd)
    )


def record_budget_overage() -> None:
    """Increment `vs_budget_overage_total` when a settlement exceeds its configured budget cap."""
    vs_budget_overage_total.inc()


def record_job_deferred() -> None:
    """Increment `vs_jobs_deferred_total` when a job is deferred due to tenant concurrency limits."""
    vs_jobs_deferred_total.inc()


def set_queue_depth(queue: str, depth: int) -> None:
    """Set `vs_queue_depth` for a known Celery queue (rejecting unbounded queue names)."""
    if queue not in CELERY_QUEUES:
        raise ValueError(f"unsupported queue label: {queue!r}; expected one of {CELERY_QUEUES}")
    vs_queue_depth.set(max(0, int(depth)), queue=queue)


def _decode_str(raw: Any) -> str:
    return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)


def publish_worker_loop_heartbeat(
    loop_name: str,
    timestamp: float,
    *,
    settings: Settings | None = None,
    redis_client: Any = None,
) -> None:
    """Mirror a known worker supervisor loop timestamp to Redis so `api:/metrics` sees worker health."""
    if loop_name not in WORKER_SUPERVISOR_LOOPS or not math.isfinite(timestamp):
        return
    client = redis_client
    if client is None:
        cfg = settings or get_settings()
        if cfg.celery_eager:
            return
        try:
            import redis

            client = redis.Redis.from_url(cfg.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5)
        except Exception:
            log.debug("worker loop heartbeat skipped: redis unavailable", exc_info=True)
            return
    try:
        client.hset(WORKER_LOOP_REDIS_KEY, loop_name, f"{float(timestamp):.6f}")
    except Exception:
        log.debug("worker loop heartbeat write failed for %s", loop_name, exc_info=True)


def _refresh_db_metrics(db: Session) -> None:
    # 1) Settled USD totals grouped by bounded provider label (covers both API and worker settlements).
    settled_rows = db.execute(
        select(
            AgentLedgerEntry.entry_kind,
            AgentLedgerEntry.provider,
            func.coalesce(func.sum(AgentLedgerEntry.actual_micros), 0),
        )
        .where(AgentLedgerEntry.state == "settled")
        .group_by(AgentLedgerEntry.entry_kind, AgentLedgerEntry.provider)
    ).all()
    settled_by_provider: dict[str, int] = {}
    for entry_kind, provider, total_micros in settled_rows:
        label = normalize_provider_label(provider, entry_kind=entry_kind or "provider")
        settled_by_provider[label] = settled_by_provider.get(label, 0) + int(total_micros or 0)
    for label, total_micros in settled_by_provider.items():
        sync_counter_floor(vs_budget_settled_usd_total, round(total_micros / MICROS_PER_USD, 6), provider=label)

    # 2) Current unresolved `uncertain` ledger entries across all tenants.
    uncertain_count = int(
        db.scalar(select(func.count()).select_from(AgentLedgerEntry).where(AgentLedgerEntry.state == "uncertain")) or 0
    )
    vs_budget_uncertain_entries.set(uncertain_count)

    # 3) Confirmed settlement cap overages recorded in provider_meta (cross-dialect SQLite + PostgreSQL).
    meta_rows = db.execute(
        select(AgentLedgerEntry.provider_meta).where(AgentLedgerEntry.provider_meta.is_not(None))
    ).scalars()
    overage_count = sum(
        1
        for meta in meta_rows
        if isinstance(meta, dict)
        and bool(
            meta.get("cap_overage")
            or meta.get("cap_overages")
            or meta.get("over_cap")
            or meta.get("cap_overage_micros")
        )
    )
    sync_counter_floor(vs_budget_overage_total, overage_count)

    # 4) Total JobDeferred retries persisted on Job.options["_defer_count"] across all workers.
    opt_rows = db.execute(select(Job.options).where(Job.options.is_not(None))).scalars()
    deferred_total = 0
    for opts in opt_rows:
        if isinstance(opts, dict):
            count = opts.get(DEFER_COUNT_KEY)
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                deferred_total += count
    sync_counter_floor(vs_jobs_deferred_total, deferred_total)


def _refresh_redis_metrics(settings: Settings, *, redis_client: Any = None) -> None:
    client = redis_client
    if client is None:
        if settings.celery_eager:
            return
        try:
            import redis

            client = redis.Redis.from_url(settings.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5)
        except Exception:
            log.debug("redis metrics refresh skipped: client init failed", exc_info=True)
            return

    try:
        pipe = client.pipeline(transaction=False)
        for queue in CELERY_QUEUES:
            pipe.llen(queue)
        pipe.hgetall(WORKER_LOOP_REDIS_KEY)
        results = pipe.execute()
    except Exception:
        log.debug("redis metrics refresh failed", exc_info=True)
        return

    if not isinstance(results, (list, tuple)) or len(results) != len(CELERY_QUEUES) + 1:
        return

    for queue, raw_depth in zip(CELERY_QUEUES, results[:-1], strict=True):
        try:
            set_queue_depth(queue, int(raw_depth or 0))
        except (TypeError, ValueError):
            continue

    raw_loops = results[-1]
    if isinstance(raw_loops, dict):
        for raw_name, raw_ts in raw_loops.items():
            loop_name = _decode_str(raw_name)
            if loop_name not in WORKER_SUPERVISOR_LOOPS:
                continue
            try:
                ts = float(_decode_str(raw_ts))
            except ValueError:
                continue
            sync_gauge_max(worker_loop_last_run_timestamp_seconds, ts, loop=loop_name)


def refresh_observability_metrics(db: Session, settings: Settings, *, redis_client: Any = None) -> None:
    """Reconcile multi-process budget, deferral, queue depth, and supervisor loop metrics before scraping."""
    _refresh_db_metrics(db)
    _refresh_redis_metrics(settings, redis_client=redis_client)
