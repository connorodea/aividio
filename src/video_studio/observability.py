"""Structured logging, request IDs, metrics and an audit trail, stdlib-only.

configure_logging() makes the root logger emit one JSON object per line to stderr.
RequestContextMiddleware (pure ASGI) propagates X-Request-ID and feeds a small thread-safe
metrics registry whose render_prometheus() renders Prometheus text exposition format 0.0.4.
audit() writes redacted INFO records on the 'video_studio.audit' logger.
"""

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)
job_id_var: ContextVar[str | None] = ContextVar("job_id", default=None)
_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "tenant_id": tenant_id_var,
    "job_id": job_id_var,
}


def bind(**values: Any) -> None:
    """Attach request/tenant/job identifiers to the current context; later log lines carry them."""
    unknown = set(values) - set(_CONTEXT_VARS)
    if unknown:
        raise ValueError(f"unsupported context fields: {sorted(unknown)}")
    for name, value in values.items():
        _CONTEXT_VARS[name].set(value)


_RESERVED = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "msecs",
        "module",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

_HTTP_URL = re.compile(r"https?://[^\s<>\"'\\]+", re.IGNORECASE)
_MEDIA_TOKEN = re.compile(
    r"(?P<prefix>/v1/media/)[^/\s?#<>\"'\\]+(?P<query>\?[^#\s<>\"'\\]*)?(?P<fragment>#[^\s<>\"'\\]*)?",
    re.IGNORECASE,
)
# The durable unlisted slug and short-lived media ticket are both access credentials.
_PUBLICATION_PATH = re.compile(
    r"(?P<prefix>/(?:v1/studio/(?:shared|published)|v1/descript/published_projects|published)/)"
    r"[a-f0-9]{32}(?:/media(?:/[A-Za-z0-9_.-]+)?)?(?:[?#][A-Za-z0-9._%=&?#-]*)?",
    re.IGNORECASE,
)
_PUBLICATION_QUERY = re.compile(r"(?P<prefix>[?&](?:publication|ticket)=)[A-Za-z0-9_.-]+", re.IGNORECASE)


def redact_publication_links(value: str) -> str:
    value = _PUBLICATION_PATH.sub(r"\g<prefix>[redacted]", value)
    return _PUBLICATION_QUERY.sub(r"\g<prefix>[redacted]", value)


_SECRET_FIELDS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "password",
        "passwd",
        "apikey",
        "xapikey",
        "xgoogapikey",
        "apitoken",
        "xapitoken",
        "authtoken",
        "xauthtoken",
        "accesstoken",
        "xaccesstoken",
        "refreshtoken",
        "xrefreshtoken",
        "token",
        "slug",
        "publishedprojectslug",
        "ticket",
        "clientsecret",
        "secret",
        "secretaccesskey",
        "signature",
        "xamzsignature",
        "xamzcredential",
        "xamzsecuritytoken",
    }
)


def _redact_url(match: re.Match[str]) -> str:
    """Drop credentials, query parameters and fragments from logged HTTP URLs."""
    url = match.group()
    try:
        parsed = urlsplit(url)
        host = parsed.netloc.rsplit("@", 1)[-1]
        result = urlunsplit((parsed.scheme, host, parsed.path, "", ""))
        if parsed.query or "?" in url:
            result += "?[redacted]"
        if parsed.fragment or "#" in url:
            result += "#[redacted]"
        return result
    except ValueError:
        # Malformed URLs may contain credentials too; do not echo them.
        return "[redacted URL]"


def _redact_media_token(match: re.Match[str]) -> str:
    result = match.group("prefix") + "[redacted]"
    if match.group("query") is not None:
        result += "?[redacted]"
    if match.group("fragment") is not None:
        result += "#[redacted]"
    return result


def _redact_log_value(value: Any, depth: int = 0) -> Any:
    """Sanitize structured values, including unknown objects stringified for JSON."""
    if depth > 12:
        return "[redacted: nesting limit]"
    if isinstance(value, str):
        return redact_publication_links(_MEDIA_TOKEN.sub(_redact_media_token, _HTTP_URL.sub(_redact_url, value)))
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = _redact_log_value(key if isinstance(key, str) else str(key), depth + 1)
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            result[safe_key] = "[redacted]" if normalized in _SECRET_FIELDS else _redact_log_value(item, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact_log_value(item, depth + 1) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact_log_value(str(value), depth + 1)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, context vars, extra fields and exc."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for name, var in _CONTEXT_VARS.items():
            if (value := var.get()) is not None:
                entry[name] = value
        for key, value in record.__dict__.items():
            if key not in _RESERVED and (key not in entry or key in _CONTEXT_VARS):
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(_redact_log_value(entry))


class _Stderr:
    """StreamHandler target that always writes to the *current* sys.stderr (keeps captures working)."""

    def write(self, text: str) -> int:
        return sys.stderr.write(text)

    def flush(self) -> None:
        sys.stderr.flush()


class _AccessLogFilter(logging.Filter):
    """Redact Uvicorn access records before its separate formatter sees them."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_log_value(record.msg)
        if isinstance(record.args, tuple):
            args = [_redact_log_value(value) for value in record.args]
            # Uvicorn access records place the request target at index 2.
            if len(args) == 5 and isinstance(args[2], str):
                target, fragment_sep, _ = args[2].partition("#")
                target, query_sep, _ = target.partition("?")
                args[2] = target + ("?[redacted]" if query_sep else "") + ("#[redacted]" if fragment_sep else "")
            record.args = tuple(args)
        elif isinstance(record.args, dict):
            record.args = _redact_log_value(record.args)
        return True


def configure_logging(level: str = "INFO") -> None:
    """Make the root logger emit exactly one JSON object per line to stderr."""
    handler = logging.StreamHandler(_Stderr())
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogFilter) for f in access.filters):
        access.addFilter(_AccessLogFilter())


BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0)


def _fmt(value: float) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _render_labels(names: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not names:
        return ""
    return "{" + ",".join(f'{n}="{_escape_label(v)}"' for n, v in zip(names, values, strict=True)) + "}"


def _bucket_labels(labels: str, le: str) -> str:
    return f'{labels[:-1]},le="{le}"}}' if labels else f'{{le="{le}"}}'


class _Metric:
    family = ""

    def __init__(self, name: str, documentation: str, label_names: tuple[str, ...]) -> None:
        self.name = name
        self.documentation = documentation
        self.label_names = label_names
        self._lock = threading.Lock()
        self._series: dict[tuple[str, ...], Any] = {}

    def _resolve(self, label_values: tuple[Any, ...], named: dict[str, Any]) -> tuple[str, ...]:
        if label_values and named:
            raise ValueError(f"{self.name}: pass labels positionally or by name, not both")
        if label_values:
            if len(label_values) != len(self.label_names):
                raise ValueError(f"{self.name}: expected {len(self.label_names)} label values")
            return tuple(str(v) for v in label_values)
        if set(named) != set(self.label_names):
            raise ValueError(f"{self.name}: expected labels {list(self.label_names)}, got {sorted(named)}")
        return tuple(str(named[n]) for n in self.label_names)

    def labels(self, *label_values: Any, **named: Any) -> "_Bound":
        """Bind label values prometheus_client-style: metric.labels("x").inc()."""
        return _Bound(self, self._resolve(label_values, named))

    def _preamble(self) -> list[str]:
        return [f"# HELP {self.name} {_escape_help(self.documentation)}", f"# TYPE {self.name} {self.family}"]


class _Bound:
    """A metric view with its label values already resolved."""

    __slots__ = ("_key", "_metric")

    def __init__(self, metric: _Metric, key: tuple[str, ...]) -> None:
        self._metric = metric
        self._key = key

    def inc(self, amount: float = 1.0) -> None:
        self._metric._inc(self._key, amount)

    def observe(self, value: float) -> None:
        self._metric._observe(self._key, value)


class Counter(_Metric):
    family = "counter"

    def inc(self, *label_values: Any, amount: float = 1.0, **named: Any) -> None:
        self._inc(self._resolve(label_values, named), amount)

    def _inc(self, key: tuple[str, ...], amount: float) -> None:
        if amount < 0:
            raise ValueError(f"{self.name}: counters cannot decrease")
        with self._lock:
            self._series[key] = self._series.get(key, 0.0) + amount

    def render(self) -> list[str]:
        with self._lock:
            series = sorted(self._series.items())
        lines = self._preamble()
        for key, value in series:
            lines.append(f"{self.name}{_render_labels(self.label_names, key)} {_fmt(value)}")
        if not series and not self.label_names:
            lines.append(f"{self.name} 0")
        return lines


class Gauge(_Metric):
    family = "gauge"

    def set(self, value: float, *label_values: Any, **named: Any) -> None:
        key = self._resolve(label_values, named)
        with self._lock:
            self._series[key] = float(value)

    def render(self) -> list[str]:
        with self._lock:
            series = sorted(self._series.items())
        lines = self._preamble()
        for key, value in series:
            lines.append(f"{self.name}{_render_labels(self.label_names, key)} {_fmt(value)}")
        return lines


class Histogram(_Metric):
    family = "histogram"

    def observe(self, value: float, *label_values: Any, **named: Any) -> None:
        self._observe(self._resolve(label_values, named), value)

    def _observe(self, key: tuple[str, ...], value: float) -> None:
        with self._lock:
            data = self._series.get(key)
            if data is None:
                data = self._series[key] = [[0] * (len(BUCKETS) + 1), 0.0, 0]
            for i, bound in enumerate(BUCKETS):
                if value <= bound:
                    data[0][i] += 1
            data[0][-1] += 1
            data[1] += value
            data[2] += 1

    def render(self) -> list[str]:
        with self._lock:
            series = sorted(self._series.items())
        lines = self._preamble()
        for key, (buckets, total, count) in series:
            labels = _render_labels(self.label_names, key)
            for i, bound in enumerate(BUCKETS):
                lines.append(f"{self.name}_bucket{_bucket_labels(labels, _fmt(bound))} {buckets[i]}")
            lines.append(f"{self.name}_bucket{_bucket_labels(labels, '+Inf')} {buckets[-1]}")
            lines.append(f"{self.name}_sum{labels} {_fmt(total)}")
            lines.append(f"{self.name}_count{labels} {count}")
        if not series and not self.label_names:
            lines.extend(f'{self.name}_bucket{{le="{_fmt(bound)}"}} 0' for bound in BUCKETS)
            lines.append(f'{self.name}_bucket{{le="+Inf"}} 0')
            lines.append(f"{self.name}_sum 0")
            lines.append(f"{self.name}_count 0")
        return lines


class Registry:
    """Thread-safe metric registry rendering Prometheus text exposition format 0.0.4."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _Metric] = {}

    def counter(self, name: str, documentation: str, label_names: Iterable[str] = ()) -> Counter:
        return self._register(Counter(name, documentation, tuple(label_names)))

    def histogram(self, name: str, documentation: str, label_names: Iterable[str] = ()) -> Histogram:
        return self._register(Histogram(name, documentation, tuple(label_names)))

    def gauge(self, name: str, documentation: str, label_names: Iterable[str] = ()) -> Gauge:
        return self._register(Gauge(name, documentation, tuple(label_names)))

    def _register(self, metric: _Metric) -> _Metric:
        with self._lock:
            if metric.name in self._metrics:
                raise ValueError(f"metric {metric.name} is already registered")
            self._metrics[metric.name] = metric
        return metric

    def render(self) -> str:
        with self._lock:
            metrics = list(self._metrics.values())
        return "".join(f"{line}\n" for metric in metrics for line in metric.render())


REGISTRY = Registry()
http_requests_total = REGISTRY.counter(
    "http_requests_total", "HTTP requests by method, route template and status.", ("method", "route", "status")
)
http_request_duration_seconds = REGISTRY.histogram(
    "http_request_duration_seconds",
    "HTTP request latency by method, route template and status.",
    ("method", "route", "status"),
)
jobs_finished_total = REGISTRY.counter("jobs_finished_total", "Finished jobs by terminal status.", ("status",))
render_duration_seconds = REGISTRY.histogram("render_duration_seconds", "Time spent rendering a video.")
worker_loop_last_run_timestamp_seconds = REGISTRY.gauge(
    "worker_loop_last_run_timestamp_seconds",
    "Unix time a worker scheduler loop last finished a pass, failed or not.",
    ("loop",),
)
provider_budget_overages_total = REGISTRY.counter(
    "provider_budget_overages_total",
    "Provider budget settlements that exceeded a configured cap.",
    ("scope", "provider"),
)
provider_budget_overage_usd_total = REGISTRY.counter(
    "provider_budget_overage_usd_total",
    "Cumulative USD by which provider settlements exceeded a configured cap.",
    ("scope", "provider"),
)


def render_prometheus() -> str:
    """Render every registered metric as Prometheus text exposition format 0.0.4."""
    return REGISTRY.render()


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_HTTP_LOG = logging.getLogger("video_studio.http")


class RequestContextMiddleware:
    """Pure ASGI middleware: request-id propagation and per-(method, route, status) metrics."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        candidate = Headers(scope=scope).get("x-request-id")
        rid = candidate if candidate and _REQUEST_ID_RE.fullmatch(candidate) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = rid
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", [])
                MutableHeaders(scope=message)["x-request-id"] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            elapsed = time.perf_counter() - started
            http_requests_total.inc(method=scope["method"], route=route, status=str(status))
            http_request_duration_seconds.observe(elapsed, method=scope["method"], route=route, status=str(status))
            _HTTP_LOG.info(
                "http_request",
                extra={"method": scope["method"], "route": route, "status": status, "duration_s": round(elapsed, 6)},
            )
            request_id_var.reset(token)


_SENSITIVE_FIELDS = re.compile(r"key|secret|token|password|authorization", re.IGNORECASE)
_AUDIT_LOG = logging.getLogger("video_studio.audit")

GENESIS_AUDIT_HASH = "0" * 64
_AUDIT_PAYLOAD_KEYS = ("seq", "ts", "event", "context", "fields", "prev_hash")
_AUDIT_ENTRY_KEYS = frozenset((*_AUDIT_PAYLOAD_KEYS, "hash"))


class AuditVerificationError(ValueError):
    """Raised when an append-only audit log fails sequence, hash-chain, or JSON verification."""

    def __init__(self, line_number: int, reason: str) -> None:
        self.line_number = line_number
        self.reason = reason
        super().__init__(f"audit log verification failed at line {line_number}: {reason}")


def _compute_audit_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_audit_log(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Verify every JSONL record's sequence number, prev_hash link, and SHA-256 digest."""
    log_path = Path(path)
    content = log_path.read_text(encoding="utf-8")
    if not content:
        return []

    raw_lines = content.splitlines(keepends=True)
    verified: list[dict[str, Any]] = []
    expected_seq = 1
    expected_prev_hash = GENESIS_AUDIT_HASH

    for line_number, raw_line in enumerate(raw_lines, start=1):
        if not raw_line.endswith("\n"):
            raise AuditVerificationError(line_number, "truncated line (missing trailing newline)")
        stripped = raw_line.rstrip("\r\n")
        if not stripped:
            raise AuditVerificationError(line_number, "empty line in audit log")
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise AuditVerificationError(line_number, f"invalid JSON: {exc.msg}") from exc

        if not isinstance(entry, dict):
            raise AuditVerificationError(line_number, "entry must be a JSON object")
        if set(entry) != _AUDIT_ENTRY_KEYS:
            raise AuditVerificationError(line_number, f"unexpected entry keys: {sorted(entry)}")

        seq = entry["seq"]
        if type(seq) is not int or seq != expected_seq:
            raise AuditVerificationError(line_number, f"expected seq {expected_seq}, got {seq!r}")

        prev_hash = entry["prev_hash"]
        if not isinstance(prev_hash, str) or prev_hash != expected_prev_hash:
            raise AuditVerificationError(
                line_number,
                f"prev_hash mismatch (expected {expected_prev_hash}, got {prev_hash!r})",
            )

        payload = {key: entry[key] for key in _AUDIT_PAYLOAD_KEYS}
        expected_hash = _compute_audit_hash(payload)
        actual_hash = entry["hash"]
        if not isinstance(actual_hash, str) or actual_hash != expected_hash:
            raise AuditVerificationError(line_number, "entry SHA-256 hash mismatch")

        verified.append(entry)
        expected_seq += 1
        expected_prev_hash = expected_hash

    return verified


class AuditStore:
    """Thread-safe, append-only, SHA-256 hash-chained JSONL audit log store."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._fd: int | None = None

        parent = self.path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            parent.chmod(0o700)

        if self.path.exists() and self.path.stat().st_size > 0:
            existing = verify_audit_log(self.path)
            self._seq = existing[-1]["seq"]
            self._prev_hash = existing[-1]["hash"]
        else:
            self._seq = 0
            self._prev_hash = GENESIS_AUDIT_HASH

        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        self._fd = fd

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                finally:
                    self._fd = None

    def append(self, event: str, fields: Mapping[str, Any]) -> dict[str, Any]:
        bound_context = {name: value for name, var in _CONTEXT_VARS.items() if (value := var.get()) is not None}
        with self._lock:
            if self._fd is None:
                raise RuntimeError("AuditStore is closed")
            next_seq = self._seq + 1
            payload: dict[str, Any] = {
                "seq": next_seq,
                "ts": datetime.now(tz=UTC).isoformat(),
                "event": _redact_log_value(event),
                "context": _redact_log_value(bound_context),
                "fields": _redact_log_value(dict(fields)),
                "prev_hash": self._prev_hash,
            }
            digest = _compute_audit_hash(payload)
            entry = {**payload, "hash": digest}
            encoded = (json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
                "utf-8"
            )

            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(self._fd, view[written:])
            os.fsync(self._fd)

            self._seq = next_seq
            self._prev_hash = digest
            return entry


_AUDIT_CONFIG_LOCK = threading.Lock()
_ACTIVE_AUDIT_STORE: AuditStore | None = None
_AUDIT_STORE_PINNED: bool = False
_AUDIT_ENV_PATH: str = ""
_AUDIT_SUPPRESSED_ENV_PATH: str | None = None


def configure_audit_store(path: str | os.PathLike[str] | None) -> AuditStore | None:
    """Explicitly configure or disable the append-only audit store."""
    global _ACTIVE_AUDIT_STORE, _AUDIT_STORE_PINNED, _AUDIT_ENV_PATH, _AUDIT_SUPPRESSED_ENV_PATH
    with _AUDIT_CONFIG_LOCK:
        if _ACTIVE_AUDIT_STORE is not None:
            _ACTIVE_AUDIT_STORE.close()
            _ACTIVE_AUDIT_STORE = None
        if path is None:
            _AUDIT_STORE_PINNED = False
            _AUDIT_ENV_PATH = ""
            current_env = os.environ.get("VS_AUDIT_LOG_PATH", "").strip()
            _AUDIT_SUPPRESSED_ENV_PATH = current_env if current_env else None
            return None
        store = AuditStore(path)
        _ACTIVE_AUDIT_STORE = store
        _AUDIT_STORE_PINNED = True
        _AUDIT_ENV_PATH = str(store.path)
        _AUDIT_SUPPRESSED_ENV_PATH = None
        return store


def _get_active_audit_store() -> AuditStore | None:
    global _ACTIVE_AUDIT_STORE, _AUDIT_ENV_PATH, _AUDIT_SUPPRESSED_ENV_PATH
    with _AUDIT_CONFIG_LOCK:
        if _AUDIT_STORE_PINNED:
            return _ACTIVE_AUDIT_STORE
        env_path = os.environ.get("VS_AUDIT_LOG_PATH", "").strip()
        if not env_path:
            if _ACTIVE_AUDIT_STORE is not None:
                _ACTIVE_AUDIT_STORE.close()
                _ACTIVE_AUDIT_STORE = None
            _AUDIT_ENV_PATH = ""
            _AUDIT_SUPPRESSED_ENV_PATH = None
            return None
        if _AUDIT_SUPPRESSED_ENV_PATH is not None:
            if env_path == _AUDIT_SUPPRESSED_ENV_PATH:
                return None
            _AUDIT_SUPPRESSED_ENV_PATH = None
        if _ACTIVE_AUDIT_STORE is None or _AUDIT_ENV_PATH != env_path:
            if _ACTIVE_AUDIT_STORE is not None:
                _ACTIVE_AUDIT_STORE.close()
            _ACTIVE_AUDIT_STORE = AuditStore(env_path)
            _AUDIT_ENV_PATH = env_path
        return _ACTIVE_AUDIT_STORE


def audit(event: str, **fields: Any) -> None:
    """INFO audit record on 'video_studio.audit'; secret-looking fields are dropped with a warning."""
    safe: dict[str, Any] = {}
    dropped: list[str] = []
    for name, value in fields.items():
        if _SENSITIVE_FIELDS.search(name) or name in _RESERVED:
            dropped.append(name)
        else:
            safe[name] = value
    if dropped:
        _AUDIT_LOG.warning("dropped audit fields: %s", ",".join(sorted(dropped)))
    _AUDIT_LOG.info(event, extra={**safe, "event": event})
    try:
        store = _get_active_audit_store()
        if store is not None:
            store.append(event, safe)
    except Exception as exc:
        _AUDIT_LOG.error("audit store append failed: %s", exc)
