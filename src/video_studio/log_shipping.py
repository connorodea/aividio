"""Structured container log shipping, Grafana v39 dashboards, and Alertmanager synthetic drills.

Closes production observability gaps for container log retention/shipping (rotation-aware inode
tailing into gzipped S3 archives and SSRF-guarded Loki streams with SQLite WAL dead-letter replay),
deterministic Grafana v39 production dashboards validated against Prometheus alert rules, and
HMAC-signed Alertmanager v2 synthetic delivery drills.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sqlite3
import stat
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from video_studio.objectstore import ObjectStore, S3ObjectStore
from video_studio.providers.base import ProviderError
from video_studio.providers.netguard import require_public_https

__all__ = [
    "AlertDrillReceipt",
    "DashboardValidationReport",
    "DeadLetterBatch",
    "LogArchiveReceipt",
    "LogCursorNotFoundError",
    "LogCursorRecord",
    "LogShippingError",
    "LogShippingStore",
    "LokiHttpSink",
    "ParsedChunkResult",
    "ReplayDeadLettersResult",
    "S3LogArchiveSink",
    "S3ObjectStore",
    "ShipLogResult",
    "build_production_dashboards",
    "extract_rules_yml_metrics",
    "parse_and_scrub_jsonl_chunk",
    "replay_dead_letters",
    "run_alertmanager_drill",
    "scrub_log_record",
    "ship_log_file",
    "validate_grafana_dashboard",
    "verify_alert_drill_receipt",
]

_REDACTED = "[REDACTED]"

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "password",
        "passwd",
        "secret",
        "clientsecret",
        "signingsecret",
        "webhooksecret",
        "token",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "metricstoken",
        "heartbeattoken",
        "apikey",
        "xapikey",
        "dsn",
        "databaseurl",
        "redisurl",
        "privatekey",
        "secretkey",
        "xamzsignature",
        "xamzsecuritytoken",
    }
)

_DSN_USERINFO_RE = re.compile(
    r"\b((?:postgres(?:ql(?:\+[a-z0-9]+)?)?|redis(?:s)?|amqp(?:s)?|https?)://)([^/\s@\"']+)(@)",
    re.IGNORECASE,
)
_AUTH_SCHEME_RE = re.compile(
    r"\b(Bearer|Token)\s+[A-Za-z0-9._~+/=-]+",
    re.IGNORECASE,
)
# Matches lowercase studio API tokens without embedding any uppercase env-var prefix literal.
_STUDIO_API_KEY_RE = re.compile(r"\bvs_[A-Za-z0-9_-]{16,}\b")
_MEDIA_TOKEN_PATH_RE = re.compile(r"(/v1/media/)[^/?#\s\"'&]+")
_SECRET_QUERY_PARAM_RE = re.compile(
    r"([?&](?:token|api_key|apikey|sig|signature|x-amz-signature|x-amz-credential|"
    r"x-amz-security-token|access_token|refresh_token|secret|password)=)[^&#\s\"']+",
    re.IGNORECASE,
)
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DOCKER_ENVELOPE_KEYS = frozenset({"log", "stream", "time", "attrs"})

_EXPR_LINE_RE = re.compile(r"^(\s*)(?:-\s*)?expr:\s*(.*)$")
_QUOTED_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_LABEL_SELECTOR_RE = re.compile(r"\{[^{}]*\}")
_RANGE_SELECTOR_RE = re.compile(r"\[[^\[\]]*\]")
_MODIFIER_LIST_RE = re.compile(
    r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^()]*\)",
    re.IGNORECASE,
)
_METRIC_IDENT_RE = re.compile(r"\b[A-Za-z_:][A-Za-z0-9_:]*\b")

_PROMQL_BUILTINS = frozenset(
    {
        "abs",
        "absent",
        "absent_over_time",
        "and",
        "atan2",
        "avg",
        "avg_over_time",
        "bool",
        "bottomk",
        "by",
        "ceil",
        "changes",
        "clamp",
        "clamp_max",
        "clamp_min",
        "count",
        "count_over_time",
        "count_values",
        "day_of_month",
        "day_of_week",
        "day_of_year",
        "days_in_month",
        "delta",
        "deriv",
        "exp",
        "floor",
        "group",
        "group_left",
        "group_right",
        "histogram_quantile",
        "hour",
        "idelta",
        "ignoring",
        "increase",
        "inf",
        "irate",
        "label_join",
        "label_replace",
        "last_over_time",
        "ln",
        "log10",
        "log2",
        "max",
        "max_over_time",
        "min",
        "min_over_time",
        "minute",
        "month",
        "nan",
        "offset",
        "on",
        "or",
        "predict_linear",
        "present_over_time",
        "quantile",
        "quantile_over_time",
        "rate",
        "resets",
        "round",
        "scalar",
        "sgn",
        "sort",
        "sort_desc",
        "sqrt",
        "stddev",
        "stddev_over_time",
        "stdvar",
        "stdvar_over_time",
        "sum",
        "sum_over_time",
        "time",
        "timestamp",
        "topk",
        "unless",
        "vector",
        "without",
        "year",
    }
)


class LogShippingError(Exception):
    """Domain error for structured log shipping, dashboard validation, and alert drills."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class LogCursorNotFoundError(LogShippingError):
    """Raised when a cursor, receipt, dead-letter batch, or drill is missing or out of scope."""

    def __init__(self, message: str = "log shipping resource not found") -> None:
        super().__init__(message, status_code=404)


class ParsedChunkResult(BaseModel):
    """Normalized, secret-scrubbed records parsed from complete newline-terminated log bytes."""

    records: list[dict[str, Any]] = Field(default_factory=list)
    scrubbed_jsonl: bytes = b""
    consumed_bytes: int = 0
    remainder_bytes: bytes = b""
    last_line_sha256: str | None = None


class LogCursorRecord(BaseModel):
    """Persisted inode-aware byte offset cursor for a tailed container log file."""

    cursor_id: str
    scope_id: str
    service: str
    file_path: str
    dev: int
    inode: int
    byte_offset: int
    last_line_sha256: str | None = None
    updated_at: str


class LogArchiveReceipt(BaseModel):
    """Verified gzipped JSONL object receipt written to S3-compatible object storage."""

    receipt_id: str
    scope_id: str
    service: str
    object_key: str
    inode: int
    start_offset: int
    end_offset: int
    line_count: int
    compressed_bytes: int
    payload_sha256: str
    verified_exists: bool
    created_at: str


class DeadLetterBatch(BaseModel):
    """Failed remote log push batch stored locally in SQLite WAL for deterministic replay."""

    batch_id: str
    scope_id: str
    service: str
    sink_name: str
    endpoint_url: str
    records_json: str
    line_count: int
    error_detail: str
    attempts: int
    status: Literal["pending", "replayed"]
    created_at: str
    replayed_at: str | None = None


class ShipLogResult(BaseModel):
    """Outcome of a single rotation-aware log shipping pass."""

    scope_id: str
    service: str
    cursor: LogCursorRecord | None = None
    rotated_drained_lines: int = 0
    active_shipped_lines: int = 0
    total_shipped_lines: int = 0
    held_back_bytes: int = 0
    archive_keys: list[str] = Field(default_factory=list)
    dead_letter_batch_ids: list[str] = Field(default_factory=list)


class ReplayDeadLettersResult(BaseModel):
    """Outcome of replaying pending dead-letter batches into Loki."""

    scope_id: str
    attempted_batches: int
    replayed_batches: int
    remaining_pending_batches: int
    replayed_lines: int


class DashboardValidationReport(BaseModel):
    """Structural, layout, PromQL, and alert-rule metric coverage report for Grafana dashboards."""

    valid: bool
    dashboard_uids: list[str]
    panel_count: int
    referenced_metrics: list[str]
    rules_yml_metrics: list[str]
    missing_rules_metrics: list[str]
    errors: list[str]


class AlertDrillReceipt(BaseModel):
    """HMAC-SHA256 signed receipt proving synthetic Alertmanager fire, active check, and resolve."""

    drill_id: str
    scope_id: str
    alert_name: str
    alertmanager_url: str
    receiver: str
    fired_status_code: int
    active_verified: bool
    resolved_status_code: int
    started_at: str
    ended_at: str
    hmac_sha256: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _normalize_key_token(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_sensitive_key(key: str) -> bool:
    norm = _normalize_key_token(key)
    if norm in _SENSITIVE_KEY_NAMES:
        return True
    return any(
        norm.endswith(suffix)
        for suffix in ("password", "passwd", "secret", "apikey", "token", "cookie", "authorization")
    )


def _scrub_string(value: str) -> str:
    scrubbed = _DSN_USERINFO_RE.sub(rf"\1{_REDACTED}\3", value)
    scrubbed = _AUTH_SCHEME_RE.sub(rf"\1 {_REDACTED}", scrubbed)
    scrubbed = _STUDIO_API_KEY_RE.sub(_REDACTED, scrubbed)
    scrubbed = _MEDIA_TOKEN_PATH_RE.sub(rf"\1{_REDACTED}", scrubbed)
    scrubbed = _SECRET_QUERY_PARAM_RE.sub(rf"\1{_REDACTED}", scrubbed)
    return scrubbed


def scrub_log_record(value: Any) -> Any:
    """Recursively redact sensitive keys and inline credentials without mutating caller input."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            key_str = str(raw_k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = _REDACTED
            else:
                cleaned[key_str] = scrub_log_record(raw_v)
        return cleaned
    if isinstance(value, list):
        return [scrub_log_record(item) for item in value]
    if isinstance(value, tuple):
        return [scrub_log_record(item) for item in value]
    if isinstance(value, str):
        return _scrub_string(value)
    return value


def _normalize_single_line(raw_line: str, *, service: str | None = None) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_line)
    except ValueError:
        record: dict[str, Any] = {"message": raw_line, "malformed": True}
    else:
        if isinstance(parsed, dict):
            keys = set(parsed.keys())
            if "log" in parsed and isinstance(parsed["log"], str) and keys <= _DOCKER_ENVELOPE_KEYS:
                inner_text = parsed["log"].rstrip("\r\n")
                stream = str(parsed.get("stream") or "stdout")
                docker_time = parsed.get("time")
                try:
                    inner_obj = json.loads(inner_text)
                except ValueError:
                    inner_obj = None
                if isinstance(inner_obj, dict):
                    record = dict(inner_obj)
                    record.setdefault("stream", stream)
                    if isinstance(docker_time, str):
                        record.setdefault("docker_time", docker_time)
                        record.setdefault("ts", docker_time)
                else:
                    record = {"message": inner_text, "stream": stream}
                    if isinstance(docker_time, str):
                        record["docker_time"] = docker_time
                        record["ts"] = docker_time
            else:
                record = dict(parsed)
        else:
            record = {"message": raw_line, "malformed": True}

    if service is not None:
        record.setdefault("service", service)
    scrubbed = scrub_log_record(record)
    if not isinstance(scrubbed, dict):
        return {"message": _REDACTED, "malformed": True}
    return scrubbed


def parse_and_scrub_jsonl_chunk(
    raw_bytes: bytes,
    *,
    service: str | None = None,
) -> ParsedChunkResult:
    """Parse only newline-terminated lines, holding back any incomplete trailing bytes."""
    if not raw_bytes:
        return ParsedChunkResult()

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl < 0:
        return ParsedChunkResult(
            records=[],
            scrubbed_jsonl=b"",
            consumed_bytes=0,
            remainder_bytes=raw_bytes,
            last_line_sha256=None,
        )

    complete_bytes = raw_bytes[: last_nl + 1]
    remainder_bytes = raw_bytes[last_nl + 1 :]
    raw_lines = complete_bytes.split(b"\n")[:-1]

    records: list[dict[str, Any]] = []
    encoded_lines: list[bytes] = []
    last_sha256: str | None = None

    for raw_line_bytes in raw_lines:
        trimmed_bytes = raw_line_bytes[:-1] if raw_line_bytes.endswith(b"\r") else raw_line_bytes
        last_sha256 = hashlib.sha256(trimmed_bytes).hexdigest()
        if not trimmed_bytes:
            continue
        decoded = trimmed_bytes.decode("utf-8", errors="replace")
        normalized = _normalize_single_line(decoded, service=service)
        records.append(normalized)
        serialized = json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
        encoded_lines.append(serialized.encode("utf-8"))

    return ParsedChunkResult(
        records=records,
        scrubbed_jsonl=b"".join(encoded_lines),
        consumed_bytes=len(complete_bytes),
        remainder_bytes=remainder_bytes,
        last_line_sha256=last_sha256,
    )


def _validate_service_name(service: str) -> str:
    cleaned = service.strip()
    if not cleaned or not _SAFE_SERVICE_RE.match(cleaned):
        raise LogShippingError(f"invalid service name {service!r}", status_code=422)
    return cleaned


_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPAT_NET = ipaddress.ip_network("::/96")


def _check_literal_host_is_public(hostname: str) -> None:
    lowered = hostname.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith((".localhost", ".local", ".internal")):
        raise LogShippingError(f"refusing non-public hostname {hostname!r}", status_code=422)
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        raise LogShippingError(f"refusing non-public IP literal {hostname!r}", status_code=422)
    if ip.version == 6 and (ip in _NAT64_NET or ip in _IPV4_COMPAT_NET):
        embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if not embedded_v4.is_global:
            raise LogShippingError(f"refusing NAT64/compat non-public IP {hostname!r}", status_code=422)


def _validate_endpoint_url(url: str, *, allow_loopback_for_test: bool = False) -> str:
    if not url or not url.strip():
        raise LogShippingError("endpoint url must not be empty", status_code=422)
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError as exc:
        raise LogShippingError(f"invalid endpoint url: {exc}", status_code=422) from exc
    if parsed.username is not None or parsed.password is not None:
        raise LogShippingError("refusing URL with embedded credentials", status_code=422)
    if allow_loopback_for_test and (
        parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    ):
        return url
    if parsed.scheme != "https" or not parsed.hostname:
        raise LogShippingError("refusing non-https endpoint URL", status_code=422)
    _check_literal_host_is_public(parsed.hostname)
    try:
        require_public_https(url)
    except (ProviderError, ValueError) as exc:
        raise LogShippingError(str(exc), status_code=422) from exc
    return url


class S3LogArchiveSink:
    """Deterministic gzipped JSONL log batch writer backed by ObjectStore / S3ObjectStore."""

    def __init__(
        self,
        object_store: ObjectStore,
        *,
        key_prefix: str = "logs",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        cleaned_prefix = key_prefix.strip("/")
        if not cleaned_prefix or ".." in cleaned_prefix.split("/"):
            raise LogShippingError(f"invalid archive key_prefix {key_prefix!r}", status_code=422)
        self._object_store = object_store
        self._key_prefix = cleaned_prefix
        self._clock = clock or (lambda: datetime.now(UTC))

    def write_batch(
        self,
        *,
        service: str,
        inode: int,
        start_offset: int,
        end_offset: int,
        scrubbed_jsonl: bytes,
        line_count: int,
        scope_id: str = "default",
    ) -> LogArchiveReceipt:
        safe_service = _validate_service_name(service)
        if start_offset < 0 or end_offset < start_offset:
            raise LogShippingError("invalid byte offset range for archive batch", status_code=422)

        now_dt = self._clock().astimezone(UTC)
        ts_ms = int(now_dt.timestamp() * 1000)
        key = (
            f"{self._key_prefix}/{safe_service}/"
            f"{now_dt.year:04d}/{now_dt.month:02d}/{now_dt.day:02d}/"
            f"{ts_ms}-{inode}-{start_offset}-{end_offset}.jsonl.gz"
        )
        gz_bytes = gzip.compress(scrubbed_jsonl, compresslevel=6, mtime=0)
        payload_sha256 = hashlib.sha256(gz_bytes).hexdigest()

        put_bytes_fn = getattr(self._object_store, "put_bytes", None)
        if callable(put_bytes_fn):
            put_bytes_fn(key, gz_bytes, "application/gzip")
        else:
            tmp_fd, tmp_name = tempfile.mkstemp(suffix=".jsonl.gz")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(tmp_fd, "wb") as handle:
                    handle.write(gz_bytes)
                self._object_store.put_file(key, tmp_path, "application/gzip")
            finally:
                tmp_path.unlink(missing_ok=True)

        if not self._object_store.exists(key):
            raise LogShippingError(
                f"archive object verification failed after upload: {key}",
                status_code=502,
            )

        return LogArchiveReceipt(
            receipt_id=f"arch_{uuid.uuid4().hex[:16]}",
            scope_id=scope_id,
            service=safe_service,
            object_key=key,
            inode=inode,
            start_offset=start_offset,
            end_offset=end_offset,
            line_count=line_count,
            compressed_bytes=len(gz_bytes),
            payload_sha256=payload_sha256,
            verified_exists=True,
            created_at=now_dt.isoformat().replace("+00:00", "Z"),
        )


def _record_timestamp_ns(record: dict[str, Any], *, fallback_ns: int) -> str:
    for field_name in ("ts", "docker_time", "timestamp"):
        raw = record.get(field_name)
        if isinstance(raw, str) and raw:
            iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            # Trim 9-digit Docker nanoseconds to microseconds for stdlib fromisoformat.
            iso_candidate = re.sub(r"(\.\d{6})\d+", r"\1", iso_candidate)
            try:
                parsed = datetime.fromisoformat(iso_candidate)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return str(int(parsed.timestamp() * 1_000_000_000))
    return str(fallback_ns)


class LokiHttpSink:
    """SSRF-guarded Loki `/loki/api/v1/push` HTTP sink."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        bearer_token: str | None = None,
        tenant_id: str | None = None,
        timeout_s: float = 10.0,
        static_labels: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        allow_loopback_for_test: bool = False,
    ) -> None:
        self._endpoint_url = _validate_endpoint_url(
            endpoint_url,
            allow_loopback_for_test=allow_loopback_for_test,
        )
        self._bearer_token = bearer_token
        self._tenant_id = tenant_id
        self._timeout_s = timeout_s
        self._static_labels = dict(static_labels or {})
        self._transport = transport
        self._allow_loopback_for_test = allow_loopback_for_test

    @property
    def endpoint_url(self) -> str:
        return self._endpoint_url

    def push_records(self, *, service: str, records: list[dict[str, Any]]) -> int:
        if not records:
            return 204
        safe_service = _validate_service_name(service)
        _validate_endpoint_url(
            self._endpoint_url,
            allow_loopback_for_test=self._allow_loopback_for_test,
        )

        base_ns = int(datetime.now(UTC).timestamp() * 1_000_000_000)
        values: list[list[str]] = []
        for idx, rec in enumerate(records):
            scrubbed = scrub_log_record(rec)
            ts_ns = _record_timestamp_ns(
                scrubbed if isinstance(scrubbed, dict) else {},
                fallback_ns=base_ns + idx,
            )
            line_json = json.dumps(scrubbed, sort_keys=True, separators=(",", ":"))
            values.append([ts_ns, line_json])

        labels = {"service": safe_service, **self._static_labels}
        payload = {"streams": [{"stream": labels, "values": values}]}
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        if self._tenant_id:
            headers["X-Scope-OrgID"] = self._tenant_id

        try:
            with httpx.Client(
                timeout=self._timeout_s,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = client.post(self._endpoint_url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LogShippingError(f"loki push transport error: {exc}", status_code=502) from exc

        if 200 <= response.status_code < 300:
            return response.status_code
        if response.status_code == 429 or response.status_code >= 500:
            raise LogShippingError(
                f"loki push transient failure HTTP {response.status_code}",
                status_code=502,
            )
        raise LogShippingError(
            f"loki push rejected HTTP {response.status_code}",
            status_code=422,
        )


class LogShippingStore:
    """SQLite WAL state store for file cursors, archive receipts, DLQ batches, and alert drills."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS log_cursors (
                    cursor_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    dev INTEGER NOT NULL,
                    inode INTEGER NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    last_line_sha256 TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE (scope_id, service, file_path)
                );

                CREATE TABLE IF NOT EXISTS log_archive_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    object_key TEXT NOT NULL,
                    inode INTEGER NOT NULL,
                    start_offset INTEGER NOT NULL,
                    end_offset INTEGER NOT NULL,
                    line_count INTEGER NOT NULL,
                    compressed_bytes INTEGER NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    verified_exists INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS log_dead_letters (
                    batch_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    sink_name TEXT NOT NULL,
                    endpoint_url TEXT NOT NULL,
                    records_json TEXT NOT NULL,
                    line_count INTEGER NOT NULL,
                    error_detail TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    replayed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS alert_drill_receipts (
                    drill_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    alert_name TEXT NOT NULL,
                    alertmanager_url TEXT NOT NULL,
                    receiver TEXT NOT NULL,
                    fired_status_code INTEGER NOT NULL,
                    active_verified INTEGER NOT NULL,
                    resolved_status_code INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    hmac_sha256 TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_cursor(row: sqlite3.Row) -> LogCursorRecord:
        return LogCursorRecord(
            cursor_id=str(row["cursor_id"]),
            scope_id=str(row["scope_id"]),
            service=str(row["service"]),
            file_path=str(row["file_path"]),
            dev=int(row["dev"]),
            inode=int(row["inode"]),
            byte_offset=int(row["byte_offset"]),
            last_line_sha256=row["last_line_sha256"],
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> LogArchiveReceipt:
        return LogArchiveReceipt(
            receipt_id=str(row["receipt_id"]),
            scope_id=str(row["scope_id"]),
            service=str(row["service"]),
            object_key=str(row["object_key"]),
            inode=int(row["inode"]),
            start_offset=int(row["start_offset"]),
            end_offset=int(row["end_offset"]),
            line_count=int(row["line_count"]),
            compressed_bytes=int(row["compressed_bytes"]),
            payload_sha256=str(row["payload_sha256"]),
            verified_exists=bool(row["verified_exists"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_dlq(row: sqlite3.Row) -> DeadLetterBatch:
        status_val: Literal["pending", "replayed"] = "replayed" if str(row["status"]) == "replayed" else "pending"
        return DeadLetterBatch(
            batch_id=str(row["batch_id"]),
            scope_id=str(row["scope_id"]),
            service=str(row["service"]),
            sink_name=str(row["sink_name"]),
            endpoint_url=str(row["endpoint_url"]),
            records_json=str(row["records_json"]),
            line_count=int(row["line_count"]),
            error_detail=str(row["error_detail"]),
            attempts=int(row["attempts"]),
            status=status_val,
            created_at=str(row["created_at"]),
            replayed_at=row["replayed_at"],
        )

    @staticmethod
    def _row_to_drill(row: sqlite3.Row) -> AlertDrillReceipt:
        return AlertDrillReceipt(
            drill_id=str(row["drill_id"]),
            scope_id=str(row["scope_id"]),
            alert_name=str(row["alert_name"]),
            alertmanager_url=str(row["alertmanager_url"]),
            receiver=str(row["receiver"]),
            fired_status_code=int(row["fired_status_code"]),
            active_verified=bool(row["active_verified"]),
            resolved_status_code=int(row["resolved_status_code"]),
            started_at=str(row["started_at"]),
            ended_at=str(row["ended_at"]),
            hmac_sha256=str(row["hmac_sha256"]),
        )

    def upsert_cursor(
        self,
        *,
        scope_id: str,
        service: str,
        file_path: str,
        dev: int,
        inode: int,
        byte_offset: int,
        last_line_sha256: str | None = None,
    ) -> LogCursorRecord:
        now_iso = _utc_now_iso()
        new_id = f"cur_{uuid.uuid4().hex[:16]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO log_cursors (
                    cursor_id, scope_id, service, file_path, dev, inode,
                    byte_offset, last_line_sha256, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_id, service, file_path) DO UPDATE SET
                    dev = excluded.dev,
                    inode = excluded.inode,
                    byte_offset = excluded.byte_offset,
                    last_line_sha256 = excluded.last_line_sha256,
                    updated_at = excluded.updated_at
                """,
                (new_id, scope_id, service, file_path, dev, inode, byte_offset, last_line_sha256, now_iso),
            )
            row = conn.execute(
                """
                SELECT cursor_id, scope_id, service, file_path, dev, inode,
                       byte_offset, last_line_sha256, updated_at
                FROM log_cursors
                WHERE scope_id = ? AND service = ? AND file_path = ?
                """,
                (scope_id, service, file_path),
            ).fetchone()
        if row is None:
            raise LogCursorNotFoundError("cursor missing after upsert")
        return self._row_to_cursor(row)

    def find_cursor(
        self,
        *,
        scope_id: str,
        service: str,
        file_path: str,
    ) -> LogCursorRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT cursor_id, scope_id, service, file_path, dev, inode,
                       byte_offset, last_line_sha256, updated_at
                FROM log_cursors
                WHERE scope_id = ? AND service = ? AND file_path = ?
                """,
                (scope_id, service, file_path),
            ).fetchone()
        return self._row_to_cursor(row) if row is not None else None

    def get_cursor(self, cursor_id: str, *, scope_id: str) -> LogCursorRecord:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT cursor_id, scope_id, service, file_path, dev, inode,
                       byte_offset, last_line_sha256, updated_at
                FROM log_cursors
                WHERE cursor_id = ? AND scope_id = ?
                """,
                (cursor_id, scope_id),
            ).fetchone()
        if row is None:
            raise LogCursorNotFoundError(f"cursor {cursor_id!r} not found")
        return self._row_to_cursor(row)

    def delete_cursor(self, cursor_id: str, *, scope_id: str) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM log_cursors WHERE cursor_id = ? AND scope_id = ?",
                (cursor_id, scope_id),
            )
        if cur.rowcount == 0:
            raise LogCursorNotFoundError(f"cursor {cursor_id!r} not found")

    def record_archive_receipt(self, receipt: LogArchiveReceipt) -> LogArchiveReceipt:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO log_archive_receipts (
                    receipt_id, scope_id, service, object_key, inode,
                    start_offset, end_offset, line_count, compressed_bytes,
                    payload_sha256, verified_exists, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.scope_id,
                    receipt.service,
                    receipt.object_key,
                    receipt.inode,
                    receipt.start_offset,
                    receipt.end_offset,
                    receipt.line_count,
                    receipt.compressed_bytes,
                    receipt.payload_sha256,
                    1 if receipt.verified_exists else 0,
                    receipt.created_at,
                ),
            )
        return receipt

    def get_archive_receipt(self, receipt_id: str, *, scope_id: str) -> LogArchiveReceipt:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT receipt_id, scope_id, service, object_key, inode,
                       start_offset, end_offset, line_count, compressed_bytes,
                       payload_sha256, verified_exists, created_at
                FROM log_archive_receipts
                WHERE receipt_id = ? AND scope_id = ?
                """,
                (receipt_id, scope_id),
            ).fetchone()
        if row is None:
            raise LogCursorNotFoundError(f"archive receipt {receipt_id!r} not found")
        return self._row_to_receipt(row)

    def list_archive_receipts(self, *, scope_id: str) -> list[LogArchiveReceipt]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receipt_id, scope_id, service, object_key, inode,
                       start_offset, end_offset, line_count, compressed_bytes,
                       payload_sha256, verified_exists, created_at
                FROM log_archive_receipts
                WHERE scope_id = ?
                ORDER BY created_at ASC, receipt_id ASC
                """,
                (scope_id,),
            ).fetchall()
        return [self._row_to_receipt(r) for r in rows]

    def record_dead_letter(
        self,
        *,
        scope_id: str,
        service: str,
        sink_name: str,
        endpoint_url: str,
        records: list[dict[str, Any]],
        error_detail: str,
    ) -> DeadLetterBatch:
        scrubbed_records = [scrub_log_record(r) for r in records]
        records_json = json.dumps(scrubbed_records, sort_keys=True, separators=(",", ":"))
        batch = DeadLetterBatch(
            batch_id=f"dlq_{uuid.uuid4().hex[:16]}",
            scope_id=scope_id,
            service=service,
            sink_name=sink_name,
            endpoint_url=_scrub_string(endpoint_url),
            records_json=records_json,
            line_count=len(scrubbed_records),
            error_detail=_scrub_string(error_detail),
            attempts=1,
            status="pending",
            created_at=_utc_now_iso(),
            replayed_at=None,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO log_dead_letters (
                    batch_id, scope_id, service, sink_name, endpoint_url,
                    records_json, line_count, error_detail, attempts,
                    status, created_at, replayed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch.batch_id,
                    batch.scope_id,
                    batch.service,
                    batch.sink_name,
                    batch.endpoint_url,
                    batch.records_json,
                    batch.line_count,
                    batch.error_detail,
                    batch.attempts,
                    batch.status,
                    batch.created_at,
                    batch.replayed_at,
                ),
            )
        return batch

    def get_dead_letter(self, batch_id: str, *, scope_id: str) -> DeadLetterBatch:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT batch_id, scope_id, service, sink_name, endpoint_url,
                       records_json, line_count, error_detail, attempts,
                       status, created_at, replayed_at
                FROM log_dead_letters
                WHERE batch_id = ? AND scope_id = ?
                """,
                (batch_id, scope_id),
            ).fetchone()
        if row is None:
            raise LogCursorNotFoundError(f"dead-letter batch {batch_id!r} not found")
        return self._row_to_dlq(row)

    def delete_dead_letter(self, batch_id: str, *, scope_id: str) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM log_dead_letters WHERE batch_id = ? AND scope_id = ?",
                (batch_id, scope_id),
            )
        if cur.rowcount == 0:
            raise LogCursorNotFoundError(f"dead-letter batch {batch_id!r} not found")

    def list_dead_letters(
        self,
        *,
        scope_id: str,
        status: Literal["pending", "replayed"] | None = "pending",
    ) -> list[DeadLetterBatch]:
        with self._connect() as conn:
            if status is None:
                rows = conn.execute(
                    """
                    SELECT batch_id, scope_id, service, sink_name, endpoint_url,
                           records_json, line_count, error_detail, attempts,
                           status, created_at, replayed_at
                    FROM log_dead_letters
                    WHERE scope_id = ?
                    ORDER BY created_at ASC, batch_id ASC
                    """,
                    (scope_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT batch_id, scope_id, service, sink_name, endpoint_url,
                           records_json, line_count, error_detail, attempts,
                           status, created_at, replayed_at
                    FROM log_dead_letters
                    WHERE scope_id = ? AND status = ?
                    ORDER BY created_at ASC, batch_id ASC
                    """,
                    (scope_id, status),
                ).fetchall()
        return [self._row_to_dlq(r) for r in rows]

    def mark_dead_letter_replayed(self, batch_id: str, *, scope_id: str) -> DeadLetterBatch:
        replayed_at = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE log_dead_letters
                SET status = 'replayed', replayed_at = ?, attempts = attempts + 1
                WHERE batch_id = ? AND scope_id = ?
                """,
                (replayed_at, batch_id, scope_id),
            )
        if cur.rowcount == 0:
            raise LogCursorNotFoundError(f"dead-letter batch {batch_id!r} not found")
        return self.get_dead_letter(batch_id, scope_id=scope_id)

    def increment_dead_letter_attempt(
        self,
        batch_id: str,
        *,
        scope_id: str,
        error_detail: str,
    ) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE log_dead_letters
                SET attempts = attempts + 1, error_detail = ?
                WHERE batch_id = ? AND scope_id = ?
                """,
                (_scrub_string(error_detail), batch_id, scope_id),
            )
        if cur.rowcount == 0:
            raise LogCursorNotFoundError(f"dead-letter batch {batch_id!r} not found")

    def record_alert_drill(self, receipt: AlertDrillReceipt) -> AlertDrillReceipt:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO alert_drill_receipts (
                    drill_id, scope_id, alert_name, alertmanager_url, receiver,
                    fired_status_code, active_verified, resolved_status_code,
                    started_at, ended_at, hmac_sha256
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.drill_id,
                    receipt.scope_id,
                    receipt.alert_name,
                    receipt.alertmanager_url,
                    receipt.receiver,
                    receipt.fired_status_code,
                    1 if receipt.active_verified else 0,
                    receipt.resolved_status_code,
                    receipt.started_at,
                    receipt.ended_at,
                    receipt.hmac_sha256,
                ),
            )
        return receipt

    def get_alert_drill(self, drill_id: str, *, scope_id: str) -> AlertDrillReceipt:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT drill_id, scope_id, alert_name, alertmanager_url, receiver,
                       fired_status_code, active_verified, resolved_status_code,
                       started_at, ended_at, hmac_sha256
                FROM alert_drill_receipts
                WHERE drill_id = ? AND scope_id = ?
                """,
                (drill_id, scope_id),
            ).fetchone()
        if row is None:
            raise LogCursorNotFoundError(f"alert drill {drill_id!r} not found")
        return self._row_to_drill(row)


def _open_regular_file_nofollow(path: Path) -> tuple[int, os.stat_result]:
    if path.is_symlink():
        raise LogShippingError(f"refusing symlinked log path: {path}", status_code=422)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LogShippingError(f"cannot open log path {path}: {exc}", status_code=422) from exc
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise LogShippingError(f"cannot stat log path {path}: {exc}", status_code=422) from exc
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise LogShippingError(f"log path is not a regular file: {path}", status_code=422)
    return fd, st


def _read_fd_slice(fd: int, *, start_offset: int, max_bytes: int) -> bytes:
    os.lseek(fd, start_offset, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = max_bytes
    while remaining > 0:
        piece = os.read(fd, min(65536, remaining))
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _deliver_parsed_chunk(
    *,
    chunk: ParsedChunkResult,
    service: str,
    scope_id: str,
    inode: int,
    start_offset: int,
    store: LogShippingStore,
    s3_sink: S3LogArchiveSink | None,
    loki_sink: LokiHttpSink | None,
    loki_is_primary: bool,
    archive_keys: list[str],
    dead_letter_ids: list[str],
) -> bool:
    """Deliver a non-empty parsed chunk; returns True when primary sink succeeded."""
    if not chunk.records:
        return True

    if s3_sink is not None:
        receipt = s3_sink.write_batch(
            service=service,
            inode=inode,
            start_offset=start_offset,
            end_offset=start_offset + chunk.consumed_bytes,
            scrubbed_jsonl=chunk.scrubbed_jsonl,
            line_count=len(chunk.records),
            scope_id=scope_id,
        )
        store.record_archive_receipt(receipt)
        archive_keys.append(receipt.object_key)

    if loki_sink is not None:
        try:
            loki_sink.push_records(service=service, records=chunk.records)
        except LogShippingError as exc:
            dlq = store.record_dead_letter(
                scope_id=scope_id,
                service=service,
                sink_name="loki",
                endpoint_url=loki_sink.endpoint_url,
                records=chunk.records,
                error_detail=str(exc),
            )
            dead_letter_ids.append(dlq.batch_id)
            if loki_is_primary:
                return False

    return True


def ship_log_file(
    log_path: Path,
    *,
    service: str,
    store: LogShippingStore,
    scope_id: str = "default",
    s3_sink: S3LogArchiveSink | None = None,
    loki_sink: LokiHttpSink | None = None,
    primary_sink: Literal["auto", "s3", "loki", "both"] = "auto",
    max_chunk_bytes: int = 10 * 1024 * 1024,
) -> ShipLogResult:
    """Tail a container log file with zero-loss `.1` inode rotation drain and trailing-line holdback."""
    safe_service = _validate_service_name(service)
    if s3_sink is None and loki_sink is None:
        raise LogShippingError("at least one log sink (s3_sink or loki_sink) is required", status_code=422)
    if max_chunk_bytes <= 0:
        raise LogShippingError("max_chunk_bytes must be positive", status_code=422)

    loki_is_primary = primary_sink in {"loki", "both"} or (primary_sink == "auto" and s3_sink is None)
    file_key = str(log_path)
    prev = store.find_cursor(scope_id=scope_id, service=safe_service, file_path=file_key)

    archive_keys: list[str] = []
    dead_letter_ids: list[str] = []
    rotated_drained_lines = 0

    active_fd, active_st = _open_regular_file_nofollow(log_path)
    try:
        rotated = prev is not None and (
            prev.inode != active_st.st_ino or prev.dev != active_st.st_dev or active_st.st_size < prev.byte_offset
        )
        if rotated and prev is not None:
            rotated_candidate = Path(f"{log_path}.1")
            if rotated_candidate.exists() and not rotated_candidate.is_symlink():
                rot_fd, rot_st = _open_regular_file_nofollow(rotated_candidate)
                try:
                    if rot_st.st_ino == prev.inode and rot_st.st_dev == prev.dev and rot_st.st_size > prev.byte_offset:
                        rot_raw = _read_fd_slice(
                            rot_fd,
                            start_offset=prev.byte_offset,
                            max_bytes=max(max_chunk_bytes, rot_st.st_size - prev.byte_offset),
                        )
                        rot_chunk = parse_and_scrub_jsonl_chunk(rot_raw, service=safe_service)
                        rot_ok = _deliver_parsed_chunk(
                            chunk=rot_chunk,
                            service=safe_service,
                            scope_id=scope_id,
                            inode=rot_st.st_ino,
                            start_offset=prev.byte_offset,
                            store=store,
                            s3_sink=s3_sink,
                            loki_sink=loki_sink,
                            loki_is_primary=loki_is_primary,
                            archive_keys=archive_keys,
                            dead_letter_ids=dead_letter_ids,
                        )
                        if not rot_ok:
                            return ShipLogResult(
                                scope_id=scope_id,
                                service=safe_service,
                                cursor=prev,
                                rotated_drained_lines=0,
                                active_shipped_lines=0,
                                total_shipped_lines=0,
                                held_back_bytes=len(rot_chunk.remainder_bytes),
                                archive_keys=archive_keys,
                                dead_letter_batch_ids=dead_letter_ids,
                            )
                        rotated_drained_lines = len(rot_chunk.records)
                finally:
                    os.close(rot_fd)
            start_offset = 0
        elif prev is not None:
            start_offset = prev.byte_offset
        else:
            start_offset = 0

        active_raw = _read_fd_slice(active_fd, start_offset=start_offset, max_bytes=max_chunk_bytes)
    finally:
        os.close(active_fd)

    active_chunk = parse_and_scrub_jsonl_chunk(active_raw, service=safe_service)
    active_ok = _deliver_parsed_chunk(
        chunk=active_chunk,
        service=safe_service,
        scope_id=scope_id,
        inode=active_st.st_ino,
        start_offset=start_offset,
        store=store,
        s3_sink=s3_sink,
        loki_sink=loki_sink,
        loki_is_primary=loki_is_primary,
        archive_keys=archive_keys,
        dead_letter_ids=dead_letter_ids,
    )
    if not active_ok:
        return ShipLogResult(
            scope_id=scope_id,
            service=safe_service,
            cursor=prev,
            rotated_drained_lines=rotated_drained_lines,
            active_shipped_lines=0,
            total_shipped_lines=rotated_drained_lines,
            held_back_bytes=len(active_chunk.remainder_bytes),
            archive_keys=archive_keys,
            dead_letter_batch_ids=dead_letter_ids,
        )

    prior_sha = prev.last_line_sha256 if (prev is not None and not rotated) else None
    updated_cursor = store.upsert_cursor(
        scope_id=scope_id,
        service=safe_service,
        file_path=file_key,
        dev=active_st.st_dev,
        inode=active_st.st_ino,
        byte_offset=start_offset + active_chunk.consumed_bytes,
        last_line_sha256=active_chunk.last_line_sha256 or prior_sha,
    )
    active_shipped = len(active_chunk.records)
    return ShipLogResult(
        scope_id=scope_id,
        service=safe_service,
        cursor=updated_cursor,
        rotated_drained_lines=rotated_drained_lines,
        active_shipped_lines=active_shipped,
        total_shipped_lines=rotated_drained_lines + active_shipped,
        held_back_bytes=len(active_chunk.remainder_bytes),
        archive_keys=archive_keys,
        dead_letter_batch_ids=dead_letter_ids,
    )


def replay_dead_letters(
    store: LogShippingStore,
    *,
    loki_sink: LokiHttpSink,
    scope_id: str = "default",
) -> ReplayDeadLettersResult:
    """Replay pending dead-letter batches from SQLite WAL back into Loki."""
    pending = store.list_dead_letters(scope_id=scope_id, status="pending")
    replayed_batches = 0
    replayed_lines = 0
    for batch in pending:
        try:
            records = json.loads(batch.records_json)
            if not isinstance(records, list):
                raise LogShippingError("corrupt dead-letter payload", status_code=422)
            loki_sink.push_records(service=batch.service, records=records)
        except LogShippingError as exc:
            store.increment_dead_letter_attempt(
                batch.batch_id,
                scope_id=scope_id,
                error_detail=str(exc),
            )
        else:
            store.mark_dead_letter_replayed(batch.batch_id, scope_id=scope_id)
            replayed_batches += 1
            replayed_lines += batch.line_count

    remaining = len(store.list_dead_letters(scope_id=scope_id, status="pending"))
    return ReplayDeadLettersResult(
        scope_id=scope_id,
        attempted_batches=len(pending),
        replayed_batches=replayed_batches,
        remaining_pending_batches=remaining,
        replayed_lines=replayed_lines,
    )


def _panel(
    panel_id: int,
    title: str,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    expressions: list[tuple[str, str]],
    unit: str = "short",
) -> dict[str, Any]:
    return {
        "id": panel_id,
        "type": "timeseries",
        "title": title,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "datasource": {"type": "prometheus", "uid": "prometheus"},
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "targets": [{"refId": ref_id, "expr": expr, "range": True} for ref_id, expr in expressions],
    }


def build_production_dashboards() -> dict[str, dict[str, Any]]:
    """Build deterministic Grafana v39 production dashboards covering app and host alert metrics."""
    api_dashboard: dict[str, Any] = {
        "uid": "api-golden-signals",
        "title": "Video Studio - API Golden Signals & Edge Probes",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "timezone": "utc",
        "time": {"from": "now-6h", "to": "now"},
        "tags": ["video-studio", "production", "api"],
        "panels": [
            _panel(
                1,
                "HTTP Request Rate by Route & Status",
                x=0,
                y=0,
                w=12,
                h=8,
                expressions=[
                    ("A", "sum by (method, route, status) (rate(http_requests_total[5m]))"),
                ],
                unit="reqps",
            ),
            _panel(
                2,
                "HTTP 5xx Error Ratio",
                x=12,
                y=0,
                w=12,
                h=8,
                expressions=[
                    (
                        "A",
                        'sum(rate(http_requests_total{status=~"5.."}[5m])) '
                        "/ clamp_min(sum(rate(http_requests_total[5m])), 1e-9)",
                    ),
                ],
                unit="percentunit",
            ),
            _panel(
                3,
                "HTTP Request Latency p95 by Route",
                x=0,
                y=8,
                w=12,
                h=8,
                expressions=[
                    (
                        "A",
                        "histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[5m])))",
                    ),
                ],
                unit="s",
            ),
            _panel(
                4,
                "Blackbox Endpoint Probe & TLS Expiry Days",
                x=12,
                y=8,
                w=12,
                h=8,
                expressions=[
                    ("A", 'probe_success{job=~"blackbox|blackbox-redirect"}'),
                    ("B", '(probe_ssl_earliest_cert_expiry{job="blackbox"} - time()) / 86400'),
                ],
            ),
            _panel(
                5,
                "Prometheus Target Scrape Up Status",
                x=0,
                y=16,
                w=24,
                h=6,
                expressions=[("A", "up")],
            ),
        ],
    }

    worker_dashboard: dict[str, Any] = {
        "uid": "worker-and-queue",
        "title": "Video Studio - Worker Throughput, Containers & Heartbeats",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "timezone": "utc",
        "time": {"from": "now-6h", "to": "now"},
        "tags": ["video-studio", "production", "worker"],
        "panels": [
            _panel(
                1,
                "Jobs Finished Rate by Status",
                x=0,
                y=0,
                w=12,
                h=8,
                expressions=[("A", "sum by (status) (rate(jobs_finished_total[5m]))")],
                unit="ops",
            ),
            _panel(
                2,
                "Render Duration p95",
                x=12,
                y=0,
                w=12,
                h=8,
                expressions=[
                    (
                        "A",
                        "histogram_quantile(0.95, sum by (le) (rate(render_duration_seconds_bucket[5m])))",
                    ),
                ],
                unit="s",
            ),
            _panel(
                3,
                "Worker Loop Heartbeat Lag",
                x=0,
                y=8,
                w=12,
                h=8,
                expressions=[("A", "time() - worker_loop_last_run_timestamp_seconds")],
                unit="s",
            ),
            _panel(
                4,
                "Container Running & Healthcheck State",
                x=12,
                y=8,
                w=12,
                h=8,
                expressions=[
                    ("A", "vs_container_running"),
                    ("B", "vs_container_healthy"),
                ],
            ),
            _panel(
                5,
                "Container Restarts (15m) & Textfile Collector Lag",
                x=0,
                y=16,
                w=24,
                h=8,
                expressions=[
                    ("A", "increase(vs_container_restart_count[15m])"),
                    ("B", 'time() - node_textfile_mtime_seconds{file=~".*vs_containers.prom"}'),
                ],
            ),
        ],
    }

    host_dashboard: dict[str, Any] = {
        "uid": "host-and-storage",
        "title": "Video Studio - Host Capacity, Disk, Backups & Patching",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "timezone": "utc",
        "time": {"from": "now-6h", "to": "now"},
        "tags": ["video-studio", "production", "host"],
        "panels": [
            _panel(
                1,
                "Host Filesystem Free Space %",
                x=0,
                y=0,
                w=12,
                h=8,
                expressions=[
                    (
                        "A",
                        '(node_filesystem_avail_bytes{fstype!~"tmpfs|devtmpfs|overlay|squashfs|iso9660|vfat|fuse.*"} '
                        '/ node_filesystem_size_bytes{fstype!~"tmpfs|devtmpfs|overlay|squashfs|iso9660|vfat|fuse.*"}) '
                        "* 100",
                    ),
                ],
                unit="percent",
            ),
            _panel(
                2,
                "Host Memory Usage %",
                x=12,
                y=0,
                w=12,
                h=8,
                expressions=[
                    ("A", "(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100"),
                ],
                unit="percent",
            ),
            _panel(
                3,
                "Host CPU Busy %",
                x=0,
                y=8,
                w=12,
                h=8,
                expressions=[
                    ("A", '100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])))'),
                ],
                unit="percent",
            ),
            _panel(
                4,
                "Verified Database Backup Age & Reboot Required Flag",
                x=12,
                y=8,
                w=12,
                h=8,
                expressions=[
                    ("A", "(time() - vs_backup_last_success_timestamp_seconds) / 3600"),
                    ("B", "vs_reboot_required"),
                ],
            ),
        ],
    }

    return {
        api_dashboard["uid"]: api_dashboard,
        worker_dashboard["uid"]: worker_dashboard,
        host_dashboard["uid"]: host_dashboard,
    }


def _extract_promql_metrics(expr: str) -> set[str]:
    cleaned = _QUOTED_STRING_RE.sub("", expr)
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _LABEL_SELECTOR_RE.sub("", cleaned)
        cleaned = _RANGE_SELECTOR_RE.sub("", cleaned)
    cleaned = _MODIFIER_LIST_RE.sub("", cleaned)

    metrics: set[str] = set()
    for ident in _METRIC_IDENT_RE.findall(cleaned):
        if ident.lower() in _PROMQL_BUILTINS:
            continue
        metrics.add(ident)
    return metrics


def _check_balanced_promql_delimiters(expr: str) -> str | None:
    pairs = {")": "(", "]": "[", "}": "{"}
    openers = frozenset(pairs.values())
    stack: list[str] = []
    in_quote: str | None = None
    escaped = False

    for ch in expr:
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in {'"', "'"}:
            in_quote = ch
            continue
        if ch in openers:
            stack.append(ch)
        elif ch in pairs:
            if not stack or stack[-1] != pairs[ch]:
                return f"unbalanced closing delimiter {ch!r}"
            stack.pop()

    if in_quote is not None:
        return f"unclosed string quote {in_quote!r}"
    if stack:
        return f"unbalanced opening delimiter {stack[-1]!r}"
    return None


def extract_rules_yml_metrics(rules_yml_path: Path) -> set[str]:
    """Extract every Prometheus metric family referenced across `expr:` rules in `rules.yml`."""
    if not rules_yml_path.is_file():
        raise LogShippingError(f"rules.yml not found at {rules_yml_path}", status_code=422)

    lines = rules_yml_path.read_text(encoding="utf-8").splitlines()
    expressions: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        match = _EXPR_LINE_RE.match(line)
        if match is None:
            idx += 1
            continue

        base_indent = len(match.group(1))
        rhs = match.group(2).strip()
        idx += 1
        if rhs in {">-", ">", "|", "|-", ""}:
            block_parts: list[str] = []
            while idx < len(lines):
                sub = lines[idx]
                sub_stripped = sub.lstrip()
                if not sub_stripped:
                    idx += 1
                    continue
                sub_indent = len(sub) - len(sub_stripped)
                if sub_indent <= base_indent:
                    break
                if not sub_stripped.startswith("#"):
                    block_parts.append(sub_stripped)
                idx += 1
            expressions.append(" ".join(block_parts))
        else:
            if (rhs.startswith('"') and rhs.endswith('"')) or (rhs.startswith("'") and rhs.endswith("'")):
                rhs = rhs[1:-1]
            expressions.append(rhs)

    metrics: set[str] = set()
    for expr in expressions:
        metrics |= _extract_promql_metrics(expr)
    return metrics


def _normalize_dashboard_collection(
    dashboard_or_collection: dict[str, Any] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(dashboard_or_collection, list):
        return list(dashboard_or_collection)
    if isinstance(dashboard_or_collection, dict):
        if "panels" in dashboard_or_collection or "schemaVersion" in dashboard_or_collection:
            return [dashboard_or_collection]
        return [v for v in dashboard_or_collection.values() if isinstance(v, dict)]
    raise LogShippingError("dashboard_or_collection must be a dict or list of dicts", status_code=422)


def validate_grafana_dashboard(
    dashboard_or_collection: dict[str, Any] | list[dict[str, Any]],
    *,
    rules_yml_path: Path | None = None,
    raise_on_error: bool = False,
) -> DashboardValidationReport:
    """Validate Grafana v38+ schema, 24-col non-overlapping 2D panel grid, PromQL, and rules.yml coverage."""
    dashboards = _normalize_dashboard_collection(dashboard_or_collection)
    errors: list[str] = []
    uids: list[str] = []
    seen_uids: set[str] = set()
    referenced_metrics: set[str] = set()
    total_panels = 0

    if not dashboards:
        errors.append("no dashboards supplied for validation")

    for d_idx, dash in enumerate(dashboards):
        uid = str(dash.get("uid") or "").strip()
        label = uid or f"dashboard[{d_idx}]"
        if not uid:
            errors.append(f"{label}: missing non-empty uid")
        elif uid in seen_uids:
            errors.append(f"{label}: duplicate dashboard uid {uid!r}")
        else:
            seen_uids.add(uid)
            uids.append(uid)

        schema_version = dash.get("schemaVersion")
        if not isinstance(schema_version, int) or schema_version < 38:
            errors.append(f"{label}: schemaVersion must be >= 38 (got {schema_version!r})")

        panels = dash.get("panels")
        if not isinstance(panels, list) or not panels:
            errors.append(f"{label}: panels must be a non-empty list")
            continue

        seen_panel_ids: set[int] = set()
        boxes: list[tuple[int, int, int, int, int]] = []
        for p_idx, panel in enumerate(panels):
            total_panels += 1
            if not isinstance(panel, dict):
                errors.append(f"{label}: panel[{p_idx}] is not a dict")
                continue
            pid = panel.get("id")
            if not isinstance(pid, int):
                errors.append(f"{label}: panel[{p_idx}] missing integer id")
                pid = -1 - p_idx
            elif pid in seen_panel_ids:
                errors.append(f"{label}: duplicate panel id {pid}")
            else:
                seen_panel_ids.add(pid)

            grid = panel.get("gridPos")
            if not isinstance(grid, dict):
                errors.append(f"{label}: panel {pid} missing gridPos")
            else:
                gx = grid.get("x")
                gy = grid.get("y")
                gw = grid.get("w")
                gh = grid.get("h")
                if not all(isinstance(v, int) for v in (gx, gy, gw, gh)):
                    errors.append(f"{label}: panel {pid} gridPos coordinates must be integers")
                else:
                    assert isinstance(gx, int) and isinstance(gy, int)
                    assert isinstance(gw, int) and isinstance(gh, int)
                    if gx < 0 or gx >= 24 or gw <= 0 or gx + gw > 24 or gy < 0 or gh <= 0:
                        errors.append(
                            f"{label}: panel {pid} gridPos out of 24-column bounds (x={gx}, y={gy}, w={gw}, h={gh})"
                        )
                    else:
                        for other_id, ox, oy, ow, oh in boxes:
                            separated = gx + gw <= ox or ox + ow <= gx or gy + gh <= oy or oy + oh <= gy
                            if not separated:
                                errors.append(
                                    f"{label}: 2D panel gridPos overlap between panel {other_id} and panel {pid}"
                                )
                        boxes.append((pid, gx, gy, gw, gh))

            targets = panel.get("targets")
            if not isinstance(targets, list) or not targets:
                errors.append(f"{label}: panel {pid} has no PromQL targets")
                continue
            for t_idx, target in enumerate(targets):
                if not isinstance(target, dict):
                    errors.append(f"{label}: panel {pid} target[{t_idx}] is not a dict")
                    continue
                expr = target.get("expr")
                if not isinstance(expr, str) or not expr.strip():
                    errors.append(f"{label}: panel {pid} target[{t_idx}] has empty expr")
                    continue
                delim_err = _check_balanced_promql_delimiters(expr)
                if delim_err is not None:
                    errors.append(f"{label}: panel {pid} target[{t_idx}] PromQL {delim_err}: {expr!r}")
                else:
                    referenced_metrics |= _extract_promql_metrics(expr)

    rules_metrics: set[str] = set()
    missing_rules: list[str] = []
    if rules_yml_path is not None:
        rules_metrics = extract_rules_yml_metrics(rules_yml_path)
        missing_rules = sorted(rules_metrics - referenced_metrics)
        if missing_rules:
            errors.append(f"dashboards missing coverage for rules.yml metrics: {', '.join(missing_rules)}")

    report = DashboardValidationReport(
        valid=len(errors) == 0,
        dashboard_uids=uids,
        panel_count=total_panels,
        referenced_metrics=sorted(referenced_metrics),
        rules_yml_metrics=sorted(rules_metrics),
        missing_rules_metrics=missing_rules,
        errors=errors,
    )
    if raise_on_error and not report.valid:
        raise LogShippingError("; ".join(report.errors), status_code=422)
    return report


def _compute_drill_hmac(
    *,
    signing_secret: str | bytes,
    drill_id: str,
    scope_id: str,
    alert_name: str,
    alertmanager_url: str,
    receiver: str,
    fired_status_code: int,
    active_verified: bool,
    resolved_status_code: int,
    started_at: str,
    ended_at: str,
) -> str:
    key_bytes = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
    if not key_bytes:
        raise LogShippingError("signing_secret must not be empty", status_code=422)
    canonical = json.dumps(
        {
            "active_verified": active_verified,
            "alert_name": alert_name,
            "alertmanager_url": alertmanager_url,
            "drill_id": drill_id,
            "ended_at": ended_at,
            "fired_status_code": fired_status_code,
            "receiver": receiver,
            "resolved_status_code": resolved_status_code,
            "scope_id": scope_id,
            "started_at": started_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()


def verify_alert_drill_receipt(
    receipt: AlertDrillReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify the HMAC-SHA256 integrity signature of an AlertDrillReceipt."""
    expected = _compute_drill_hmac(
        signing_secret=signing_secret,
        drill_id=receipt.drill_id,
        scope_id=receipt.scope_id,
        alert_name=receipt.alert_name,
        alertmanager_url=receipt.alertmanager_url,
        receiver=receipt.receiver,
        fired_status_code=receipt.fired_status_code,
        active_verified=receipt.active_verified,
        resolved_status_code=receipt.resolved_status_code,
        started_at=receipt.started_at,
        ended_at=receipt.ended_at,
    )
    return hmac.compare_digest(receipt.hmac_sha256, expected)


def _alerts_endpoint(base_or_endpoint: str) -> str:
    trimmed = base_or_endpoint.rstrip("/")
    if trimmed.endswith("/api/v2/alerts"):
        return trimmed
    return f"{trimmed}/api/v2/alerts"


def run_alertmanager_drill(
    alertmanager_url: str,
    *,
    signing_secret: str | bytes,
    store: LogShippingStore | None = None,
    scope_id: str = "default",
    alert_name: str = "SyntheticPipelineDrill",
    receiver: str = "ops-webhook",
    timeout_s: float = 10.0,
    transport: httpx.BaseTransport | None = None,
    receiver_probe: Callable[[str], bool] | None = None,
    allow_loopback_for_test: bool = False,
) -> AlertDrillReceipt:
    """Execute an SSRF-guarded Alertmanager v2 fire -> active verify -> resolve drill."""
    validated_base = _validate_endpoint_url(
        alertmanager_url,
        allow_loopback_for_test=allow_loopback_for_test,
    )
    endpoint = _alerts_endpoint(validated_base)
    _validate_endpoint_url(endpoint, allow_loopback_for_test=allow_loopback_for_test)

    if isinstance(signing_secret, str) and not signing_secret:
        raise LogShippingError("signing_secret must not be empty", status_code=422)
    if isinstance(signing_secret, bytes) and not signing_secret:
        raise LogShippingError("signing_secret must not be empty", status_code=422)

    drill_id = f"drill_{uuid.uuid4().hex[:16]}"
    start_dt = datetime.now(UTC)
    end_dt = start_dt + timedelta(seconds=1)
    started_at = start_dt.isoformat().replace("+00:00", "Z")
    ended_at = end_dt.isoformat().replace("+00:00", "Z")

    labels = {
        "alertname": alert_name,
        "severity": "drill",
        "drill_id": drill_id,
        "service": "video-studio",
    }
    annotations = {"summary": f"Synthetic Alertmanager delivery drill {drill_id}"}

    try:
        with httpx.Client(
            timeout=timeout_s,
            transport=transport,
            follow_redirects=False,
        ) as client:
            fire_resp = client.post(
                endpoint,
                json=[{"labels": labels, "annotations": annotations, "startsAt": started_at}],
            )
            if not (200 <= fire_resp.status_code < 300):
                raise LogShippingError(
                    f"Alertmanager fire POST failed with HTTP {fire_resp.status_code}",
                    status_code=502,
                )

            get_resp = client.get(endpoint)
            if not (200 <= get_resp.status_code < 300):
                raise LogShippingError(
                    f"Alertmanager active query failed with HTTP {get_resp.status_code}",
                    status_code=502,
                )
            active_list = get_resp.json()
            api_active = False
            if isinstance(active_list, list):
                for item in active_list:
                    if not isinstance(item, dict):
                        continue
                    item_labels = item.get("labels")
                    status_obj = item.get("status")
                    state = status_obj.get("state") if isinstance(status_obj, dict) else "active"
                    if isinstance(item_labels, dict) and item_labels.get("drill_id") == drill_id and state == "active":
                        api_active = True
                        break

            webhook_ok = receiver_probe(drill_id) if receiver_probe is not None else True
            active_verified = api_active and webhook_ok
            if not active_verified:
                raise LogShippingError(
                    f"synthetic alert {drill_id} was not observed active in Alertmanager",
                    status_code=502,
                )

            resolve_resp = client.post(
                endpoint,
                json=[
                    {
                        "labels": labels,
                        "annotations": annotations,
                        "startsAt": started_at,
                        "endsAt": ended_at,
                    }
                ],
            )
            if not (200 <= resolve_resp.status_code < 300):
                raise LogShippingError(
                    f"Alertmanager resolve POST failed with HTTP {resolve_resp.status_code}",
                    status_code=502,
                )
    except httpx.HTTPError as exc:
        raise LogShippingError(f"Alertmanager drill transport error: {exc}", status_code=502) from exc

    sig = _compute_drill_hmac(
        signing_secret=signing_secret,
        drill_id=drill_id,
        scope_id=scope_id,
        alert_name=alert_name,
        alertmanager_url=endpoint,
        receiver=receiver,
        fired_status_code=fire_resp.status_code,
        active_verified=active_verified,
        resolved_status_code=resolve_resp.status_code,
        started_at=started_at,
        ended_at=ended_at,
    )
    receipt = AlertDrillReceipt(
        drill_id=drill_id,
        scope_id=scope_id,
        alert_name=alert_name,
        alertmanager_url=endpoint,
        receiver=receiver,
        fired_status_code=fire_resp.status_code,
        active_verified=active_verified,
        resolved_status_code=resolve_resp.status_code,
        started_at=started_at,
        ended_at=ended_at,
        hmac_sha256=sig,
    )
    if store is not None:
        store.record_alert_drill(receipt)
    return receipt
