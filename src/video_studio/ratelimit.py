"""Per-API-key token-bucket rate limiting (Redis-backed, with in-memory fallback)."""

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import redis
import redis.exceptions

logger = logging.getLogger(__name__)

_MIN_TTL_MS = 1000
_FAIL_OPEN_LOG_INTERVAL_S = 60.0

# Refill a bucket to full; then allow capacity tokens at once, then deny with
# a retry_after that accounts for the cost being requested.
_REFILL_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_per_s = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now_ms = redis.call('TIME')
local now = tonumber(now_ms[1]) * 1000 + math.floor(tonumber(now_ms[2]) / 1000)

local bucket = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(bucket[1])
local ts = tonumber(bucket[2])
if tokens == nil then
  tokens = capacity
  ts = now
end

local elapsed_ms = math.max(0, now - ts)
local refill_ms = 0
if refill_per_s > 0 then
  refill_ms = elapsed_ms * refill_per_s
end
tokens = math.min(capacity, tokens + refill_ms / 1000.0)

local allowed = 0
if cost <= tokens then
  tokens = tokens - cost
  allowed = 1
end
local remaining = math.floor(tokens)

local retry_after_ms = 0
if allowed == 0 then
  local deficit = cost - tokens
  if refill_per_s > 0 then
    retry_after_ms = math.ceil(deficit / refill_per_s * 1000.0)
  else
    retry_after_ms = -1
  end
end

local ttl_ms
if refill_per_s > 0 then
  ttl_ms = math.ceil((capacity - tokens) / refill_per_s * 1000.0)
else
  ttl_ms = 0
end
ttl_ms = math.max(1, ttl_ms)
redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', key, ttl_ms)

return {allowed, remaining, retry_after_ms}
"""


@dataclass(frozen=True)
class Limit:
    """Token bucket shape: burst capacity and steady-state refill rate."""

    capacity: int
    refill_per_s: float


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    remaining: int
    retry_after_s: int


class RateLimiter(Protocol):
    def hit(self, key: str, limit: Limit, cost: int = 1) -> Verdict: ...


class _FailOpen:
    _last_warning_ts: float = 0.0
    _lock = threading.Lock()

    @classmethod
    def warn(cls) -> Verdict:
        now = time.monotonic()
        with cls._lock:
            if now - cls._last_warning_ts >= _FAIL_OPEN_LOG_INTERVAL_S:
                cls._last_warning_ts = now
                logger.warning("RateLimiter unavailable; failing open", exc_info=True)
        return Verdict(allowed=True, remaining=-1, retry_after_s=0)


class RedisRateLimiter:
    def __init__(self, client: redis.Redis, prefix: str = "vs:rl:") -> None:
        self._client = client
        self._prefix = prefix
        self._script = client.register_script(_REFILL_LUA)

    def hit(self, key: str, limit: Limit, cost: int = 1) -> Verdict:
        try:
            allowed, remaining, retry_after_ms = self._script(
                keys=[self._prefix + key],
                args=[limit.capacity, limit.refill_per_s, cost],
                client=self._client,
            )
        except redis.exceptions.RedisError:
            return _FailOpen.warn()
        allowed_b = bool(int(allowed))
        retry_ms = int(retry_after_ms)
        retry_s = -1 if retry_ms < 0 else -(-retry_ms // 1000)  # ceil div
        return Verdict(allowed_b, int(remaining), retry_s)


class MemoryRateLimiter:
    """Thread-safe in-memory bucket, clock injectable for deterministic tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, float] = {}
        self._ts: dict[str, float] = {}

    def _state(self, key: str, limit: Limit) -> tuple[float, float]:
        now = self._clock()
        tokens = self._tokens.get(key)
        ts = self._ts.get(key)
        if tokens is None:
            return float(limit.capacity), now
        elapsed = max(0.0, now - ts)
        return min(float(limit.capacity), tokens + elapsed * limit.refill_per_s), now

    def hit(self, key: str, limit: Limit, cost: int = 1) -> Verdict:
        with self._lock:
            tokens, now = self._state(key, limit)
            if cost <= tokens:
                tokens -= cost
                allowed = True
                retry_after_s = 0
            else:
                allowed = False
                if limit.refill_per_s > 0:
                    retry_after_s = -(-int((cost - tokens) / limit.refill_per_s * 1000) // 1000)
                else:
                    retry_after_s = -1
            self._tokens[key] = tokens
            self._ts[key] = now
            return Verdict(allowed, int(tokens), retry_after_s)


# Upload chunks (PATCH /v1/uploads/{id}) have their own bucket: a 1 GB file is ~250 chunks, far past the write burst.
# Renders, edits, translations and exports each start minutes of CPU/GPU work, so they get a tighter bucket than
# ordinary writes: a burst of 10, then one every 10 s. Studio calls that start a job get their own 10 / 0.2/s bucket.
LIMITS = {
    "write": Limit(30, 0.5),
    "read": Limit(240, 4.0),
    "upload": Limit(300, 10.0),
    "export": Limit(10, 0.1),
    "studio": Limit(10, 0.2),
    # Paid LLM calls (POST /v1/scripts, POST /v1/research): stricter than writes, since each one costs real money.
    "llm": Limit(10, 0.1),
}

# Unauthenticated /v1/auth/* buckets (per-IP and per-email) to prevent password brute force and email bombing.
AUTH_LIMITS: dict[str, Limit] = {
    "login_ip": Limit(20, 20 / 300.0),
    "login_email": Limit(8, 8 / 300.0),
    "signup_ip": Limit(10, 10 / 600.0),
    "signup_email": Limit(4, 4 / 600.0),
    "reset_request_ip": Limit(10, 10 / 600.0),
    "reset_request_email": Limit(3, 3 / 600.0),
    "reset_confirm_ip": Limit(10, 10 / 300.0),
    "verify_email_ip": Limit(15, 15 / 300.0),
    "invite_accept_ip": Limit(15, 15 / 300.0),
    "oidc_start_ip": Limit(30, 30 / 300.0),
    "oidc_callback_ip": Limit(20, 20 / 300.0),
    "magic_request_ip": Limit(10, 10 / 600.0),
    "magic_request_email": Limit(4, 4 / 600.0),
    "magic_verify_ip": Limit(15, 15 / 300.0),
    "welcome_exchange_ip": Limit(20, 20 / 300.0),
    "public_checkout_ip": Limit(20, 20 / 300.0),
}

_EXPORT_PATHS = (
    re.compile(r"^/v1/jobs/[^/]+/(exports|edits|translations|dub)$"),
    re.compile(r"^/v1/drafts/[^/]+/render$"),
    re.compile(r"^/v1/batches$"),
)
_LLM_PATHS = frozenset(
    {"/v1/scripts", "/v1/research", "/v1/intel/format-profiles", "/v1/intel/topic-demand", "/v1/intel/niche"}
)
_STUDIO_JOB_ACTIONS = frozenset(
    {
        "transcribe",
        "render",
        "clips",
        "cleanup",
        "revoice",
        "animations",
        "animate",
        "instructions",
        "import",
        "compositions",
    }
)


def tier_for(method: str, path: str) -> str:
    """Which LIMITS bucket a request is charged to: read, write, upload, export, studio or llm."""
    if method in ("GET", "HEAD"):
        return "read"
    if method == "PATCH" and path.startswith("/v1/uploads/"):
        return "upload"
    if method == "POST" and any(p.match(path) for p in _EXPORT_PATHS):
        return "export"
    if (
        method == "POST"
        and path.startswith("/v1/studio/")
        and path.rstrip("/").rsplit("/", 1)[-1] in _STUDIO_JOB_ACTIONS
    ):
        return "studio"
    if method == "POST" and path.rstrip("/") in {
        "/v1/creative/renders",
        "/v1/creative/renders/estimate",
        "/v1/creative/batches",
        "/v1/descript/jobs/agent",
        "/v1/descript/jobs/import/project_media",
        "/v1/descript/jobs/publish",
    }:
        return "studio"
    if method == "POST" and path.rstrip("/") in _LLM_PATHS:
        return "llm"
    return "write"
