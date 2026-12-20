"""Per-tenant synchronous CPU-heavy subprocess concurrency quota guard.

Bounds concurrent synchronous CPU subprocesses (such as Sculta 3D evaluation and Three.js
shot renders in `model3d_api.py`) per tenant so one tenant cannot monopolize API worker
threads without affecting other tenants.

Uses a Redis sorted-set lease semaphore (`vs:cpu_ops:<tenant_id>`) when Redis is configured
and reachable (automatically expiring crashed worker leases by TTL), with a thread-safe
in-memory fallback matching `ratelimit.py`. Rejections raise the uniform `#375` HTTP 429
error envelope with `error.code = "concurrency_limit_reached"` and `Retry-After`.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import NoReturn, Protocol

import redis
import redis.exceptions

from video_studio.api_errors import APIError
from video_studio.config import Settings, get_settings
from video_studio.observability import audit
from video_studio.quotas import CONCURRENCY_RETRY_S, check_cpu_concurrency

log = logging.getLogger(__name__)

_ACQUIRE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local lease_id = ARGV[2]
local ttl_ms = tonumber(ARGV[3])
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms)
local active = redis.call('ZCARD', key)
if active >= limit then
  return {0, active}
end
local expires_at = now_ms + ttl_ms
redis.call('ZADD', key, expires_at, lease_id)
local cur_ttl = redis.call('PTTL', key)
if cur_ttl < ttl_ms then
  redis.call('PEXPIRE', key, ttl_ms)
end
return {1, active + 1}
"""

_RELEASE_LUA = """
local key = KEYS[1]
local lease_id = ARGV[1]
redis.call('ZREM', key, lease_id)
return redis.call('ZCARD', key)
"""

_COUNT_LUA = """
local key = KEYS[1]
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms)
return redis.call('ZCARD', key)
"""


@dataclass(frozen=True, slots=True)
class ComputeLease:
    """An acquired synchronous compute slot held by a tenant."""

    tenant_key: str
    lease_id: str
    active: int
    limit: int


@dataclass(frozen=True, slots=True)
class ComputeAcquireResult:
    allowed: bool
    active: int
    limit: int
    lease_id: str | None = None
    retry_after_s: int = 0


class ComputeConcurrencyExceeded(Exception):
    """Tenant has reached its `max_concurrent_cpu_ops` synchronous subprocess limit."""

    def __init__(
        self,
        message: str,
        *,
        limit: int,
        active: int,
        retry_after_s: int = CONCURRENCY_RETRY_S,
        operation: str = "",
    ) -> None:
        super().__init__(message)
        self.limit = limit
        self.active = active
        self.retry_after_s = max(1, int(retry_after_s))
        self.operation = operation


class ComputeQuotaLimiter(Protocol):
    def acquire(self, tenant_key: str, *, limit: int, ttl_s: float) -> ComputeAcquireResult: ...

    def release(self, tenant_key: str, lease_id: str) -> int: ...

    def active_count(self, tenant_key: str) -> int: ...


class MemoryComputeQuota:
    """Thread-safe in-memory per-tenant lease semaphore with TTL expiry."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict[str, dict[str, float]] = {}

    def _prune_locked(self, tenant_key: str, now: float) -> dict[str, float]:
        active = self._leases.get(tenant_key)
        if not active:
            return {}
        expired = [lid for lid, exp in active.items() if exp <= now]
        for lid in expired:
            del active[lid]
        if not active:
            self._leases.pop(tenant_key, None)
            return {}
        return active

    def acquire(self, tenant_key: str, *, limit: int, ttl_s: float) -> ComputeAcquireResult:
        eff_limit = max(1, int(limit))
        now = self._clock()
        with self._lock:
            active = self._prune_locked(tenant_key, now)
            if len(active) >= eff_limit:
                return ComputeAcquireResult(
                    allowed=False,
                    active=len(active),
                    limit=eff_limit,
                    lease_id=None,
                    retry_after_s=CONCURRENCY_RETRY_S,
                )
            lease_id = uuid.uuid4().hex
            bucket = self._leases.setdefault(tenant_key, {})
            bucket[lease_id] = now + max(1.0, float(ttl_s))
            return ComputeAcquireResult(
                allowed=True,
                active=len(bucket),
                limit=eff_limit,
                lease_id=lease_id,
                retry_after_s=0,
            )

    def release(self, tenant_key: str, lease_id: str) -> int:
        now = self._clock()
        with self._lock:
            active = self._prune_locked(tenant_key, now)
            active.pop(lease_id, None)
            if not active:
                self._leases.pop(tenant_key, None)
                return 0
            return len(active)

    def active_count(self, tenant_key: str) -> int:
        now = self._clock()
        with self._lock:
            return len(self._prune_locked(tenant_key, now))

    def clear(self) -> None:
        with self._lock:
            self._leases.clear()


class RedisComputeQuota:
    """Redis ZSET-backed per-tenant lease semaphore with thread-safe in-memory fallback on Redis failure."""

    def __init__(
        self,
        client: redis.Redis,
        *,
        prefix: str = "vs:cpu_ops:",
        fallback: MemoryComputeQuota | None = None,
    ) -> None:
        self._client = client
        self._prefix = prefix
        self._acquire_script = client.register_script(_ACQUIRE_LUA)
        self._release_script = client.register_script(_RELEASE_LUA)
        self._count_script = client.register_script(_COUNT_LUA)
        self._fallback = fallback or MemoryComputeQuota()
        self._fallback_leases: set[str] = set()
        self._fb_lock = threading.Lock()

    def acquire(self, tenant_key: str, *, limit: int, ttl_s: float) -> ComputeAcquireResult:
        eff_limit = max(1, int(limit))
        lease_id = uuid.uuid4().hex
        ttl_ms = max(1000, int(float(ttl_s) * 1000))
        try:
            allowed, active = self._acquire_script(
                keys=[self._prefix + tenant_key],
                args=[eff_limit, lease_id, ttl_ms],
                client=self._client,
            )
            allowed_b = bool(int(allowed))
            return ComputeAcquireResult(
                allowed=allowed_b,
                active=int(active),
                limit=eff_limit,
                lease_id=lease_id if allowed_b else None,
                retry_after_s=0 if allowed_b else CONCURRENCY_RETRY_S,
            )
        except redis.exceptions.RedisError:
            log.warning("Redis compute quota unavailable; falling back to local memory semaphore")
            res = self._fallback.acquire(tenant_key, limit=eff_limit, ttl_s=ttl_s)
            if res.allowed and res.lease_id:
                with self._fb_lock:
                    self._fallback_leases.add(res.lease_id)
            return res

    def release(self, tenant_key: str, lease_id: str) -> int:
        with self._fb_lock:
            from_fallback = lease_id in self._fallback_leases
            self._fallback_leases.discard(lease_id)
        if from_fallback:
            return self._fallback.release(tenant_key, lease_id)
        try:
            return int(
                self._release_script(
                    keys=[self._prefix + tenant_key],
                    args=[lease_id],
                    client=self._client,
                )
            )
        except redis.exceptions.RedisError:
            return self._fallback.release(tenant_key, lease_id)

    def active_count(self, tenant_key: str) -> int:
        try:
            return int(self._count_script(keys=[self._prefix + tenant_key], args=[], client=self._client))
        except redis.exceptions.RedisError:
            return self._fallback.active_count(tenant_key)


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_LIMITER: ComputeQuotaLimiter | None = None
_DEFAULT_BACKEND_SIG: tuple[str, str] | None = None


def get_compute_limiter(settings: Settings | None = None) -> ComputeQuotaLimiter:
    """Return the process-shared compute quota limiter configured from settings."""
    global _DEFAULT_LIMITER, _DEFAULT_BACKEND_SIG
    cfg = settings or get_settings()
    sig = (cfg.rate_limit_backend, cfg.redis_url)
    with _DEFAULT_LOCK:
        if _DEFAULT_LIMITER is not None and _DEFAULT_BACKEND_SIG == sig:
            return _DEFAULT_LIMITER
        if cfg.rate_limit_backend == "redis":
            client = redis.Redis.from_url(
                cfg.redis_url,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
                decode_responses=False,
            )
            _DEFAULT_LIMITER = RedisComputeQuota(client)
        else:
            _DEFAULT_LIMITER = MemoryComputeQuota()
        _DEFAULT_BACKEND_SIG = sig
        return _DEFAULT_LIMITER


def set_compute_limiter(limiter: ComputeQuotaLimiter | None) -> None:
    """Override or reset the default compute quota limiter (for tests)."""
    global _DEFAULT_LIMITER, _DEFAULT_BACKEND_SIG
    with _DEFAULT_LOCK:
        _DEFAULT_LIMITER = limiter
        _DEFAULT_BACKEND_SIG = None


def active_cpu_ops(
    tenant_id: uuid.UUID,
    *,
    settings: Settings | None = None,
    limiter: ComputeQuotaLimiter | None = None,
) -> int:
    """Number of currently active synchronous CPU-heavy operations for `tenant_id`."""
    lim = limiter or get_compute_limiter(settings)
    return lim.active_count(str(tenant_id))


def raise_cpu_concurrency_http_error(exc: ComputeConcurrencyExceeded) -> NoReturn:
    """Translate a synchronous compute concurrency denial into the uniform #375 HTTP 429 envelope."""
    raise APIError(
        status_code=429,
        message=str(exc),
        code="concurrency_limit_reached",
        retryable=True,
        details={
            "scope": "tenant_cpu_concurrency",
            "limit": exc.limit,
            "active": exc.active,
            "operation": exc.operation or None,
            "retry_after_s": exc.retry_after_s,
        },
        headers={"Retry-After": str(exc.retry_after_s)},
    ) from exc


@contextmanager
def acquire_cpu_slot(
    tenant_id: uuid.UUID,
    limit: int,
    *,
    lease_ttl_s: float = 330.0,
    operation: str = "cpu_op",
    limiter: ComputeQuotaLimiter | None = None,
    settings: Settings | None = None,
) -> Iterator[ComputeLease]:
    """Acquire one synchronous CPU concurrency slot for `tenant_id`, releasing automatically on exit."""
    lim = limiter or get_compute_limiter(settings)
    tenant_key = str(tenant_id)
    res = lim.acquire(tenant_key, limit=limit, ttl_s=lease_ttl_s)
    if not res.allowed or res.lease_id is None:
        decision = check_cpu_concurrency(res.limit, res.active)
        audit(
            "compute_quota.concurrency_limit_reached",
            tenant_id=tenant_key,
            operation=operation,
            active=res.active,
            limit=res.limit,
        )
        raise ComputeConcurrencyExceeded(
            decision.reason or "concurrency limit reached",
            limit=res.limit,
            active=res.active,
            retry_after_s=decision.retry_after_s or CONCURRENCY_RETRY_S,
            operation=operation,
        )
    lease = ComputeLease(
        tenant_key=tenant_key,
        lease_id=res.lease_id,
        active=res.active,
        limit=res.limit,
    )
    try:
        yield lease
    finally:
        lim.release(tenant_key, lease.lease_id)
