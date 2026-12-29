"""Transactional outbound webhook outbox, SSRF-safe dispatcher, and dual-key HMAC rotation.

Implements:
1. SSRF & DNS-rebinding-safe target validation (``validate_webhook_target_url``)
   blocking loopback, RFC1918, cloud metadata link-local, CGNAT, multicast,
   IPv4-mapped IPv6, and NAT64 private IPv4 targets.
2. Zero-downtime dual-key HMAC-SHA256 payload signing & replay-safe verification
   (``sign_webhook_payload``, ``verify_webhook_signature``, ``WebhookReplayCache``).
3. SQLite WAL transactional outbox (``WebhookOutboxStore``) with encrypted-at-rest
   endpoint secrets, idempotent event enqueue, worker lease fencing, circuit
   suspension, and dead-letter operator replay.
4. Redirect-disabled ``httpx`` dispatcher (``dispatch_due_webhooks``) with capped
   4 KiB response reads, ``Retry-After`` backoff, and immediate non-retryable ``4xx``
   dead-lettering.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping, MutableSet, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_TOLERANCE_SECONDS = 300
DEFAULT_MAX_RESPONSE_BYTES = 4096
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_CIRCUIT_THRESHOLD = 5

_CGNAT_IPV4_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE_NET = ipaddress.ip_network("64:ff9b:1::/48")

_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_ENTITY_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_EVENT_TYPE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{1,95}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

AddressResolver = Callable[[str, int], Sequence[str]]


class WebhookOutboxError(Exception):
    """Base error for outbound webhook outbox failures."""

    status_code: int = 500

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class WebhookOutboxValidationError(WebhookOutboxError, ValueError):
    """Raised on SSRF, signature/replay, stale lease, or input validation errors (HTTP 422)."""

    status_code: int = 422


class WebhookOutboxNotFoundError(WebhookOutboxError, LookupError):
    """Raised when an endpoint or event is missing or outside caller tenant scope (HTTP 404)."""

    status_code: int = 404


EndpointStatus = Literal["active", "suspended"]
OutboxEventStatus = Literal["pending", "delivering", "delivered", "retrying", "dead_letter"]
DeliveryOutcomeKind = Literal["delivered", "retrying", "dead_letter"]


class ValidatedWebhookTarget(BaseModel):
    """SSRF-verified HTTPS webhook target URL and resolved global IP addresses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    hostname: str
    port: int = Field(gt=0, le=65535)
    resolved_ips: tuple[str, ...]


class WebhookEndpoint(BaseModel):
    """Sanitized zero-echo webhook endpoint metadata (SHA-256 secret fingerprints only)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    endpoint_id: str
    tenant_id: str
    url: str
    description: str = ""
    status: EndpointStatus
    circuit_threshold: int = Field(ge=1)
    consecutive_failures: int = Field(ge=0)
    primary_secret_sha256: str
    previous_secret_sha256: str = ""
    created_at: str
    updated_at: str


class WebhookOutboxEvent(BaseModel):
    """Transactional outbound webhook event state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str
    tenant_id: str
    endpoint_id: str
    event_type: str
    idempotency_key: str
    payload_json: str
    status: OutboxEventStatus
    attempt: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    next_attempt_at: str
    lease_token: str | None = None
    lease_expires_at: str | None = None
    last_http_status: int | None = None
    last_error: str = ""
    last_response_excerpt: str = ""
    created_at: str
    updated_at: str


class ClaimedWebhookEvent(BaseModel):
    """Fenced lease claim returned to a delivery worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str
    tenant_id: str
    endpoint_id: str
    event_type: str
    idempotency_key: str
    payload_json: str
    attempt: int = Field(ge=1)
    max_attempts: int = Field(ge=1)
    lease_token: str


class DispatchBatchSummary(BaseModel):
    """Aggregate result of one ``dispatch_due_webhooks`` worker pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claimed_count: int = Field(ge=0)
    delivered_count: int = Field(ge=0)
    retrying_count: int = Field(ge=0)
    dead_letter_count: int = Field(ge=0)


class WebhookReplayCache:
    """Bounded replay detector keyed by ``(event_id, timestamp)`` within skew window."""

    def __init__(self, *, max_entries: int = 8192) -> None:
        if max_entries < 16:
            raise WebhookOutboxValidationError("max_entries must be >= 16")
        self._max_entries = max_entries
        self._entries: dict[tuple[str, int], int] = {}

    def check_and_record(
        self,
        event_id: str,
        timestamp: int,
        *,
        now_ts: int,
        tolerance_s: int,
    ) -> None:
        cutoff = now_ts - max(1, tolerance_s)
        expired = [k for k, seen_ts in self._entries.items() if seen_ts < cutoff]
        for k in expired:
            self._entries.pop(k, None)

        key = (event_id, timestamp)
        if key in self._entries:
            raise WebhookOutboxValidationError("Replayed webhook signature detected for event_id and timestamp")
        if len(self._entries) >= self._max_entries:
            oldest_key = next(iter(self._entries))
            self._entries.pop(oldest_key, None)
        self._entries[key] = now_ts


def _default_socket_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    addrs: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            addrs.append(sockaddr[0])
    return addrs


def _assert_global_public_ip(raw_ip: str) -> str:
    cleaned = raw_ip.strip()
    if not cleaned or "%" in cleaned:
        raise WebhookOutboxValidationError("Link-local zone or empty IP address rejected")
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise WebhookOutboxValidationError(f"Invalid resolved IP literal '{cleaned}'") from exc

    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            _assert_global_public_ip(str(ip_obj.ipv4_mapped))
        if ip_obj.sixtofour is not None:
            _assert_global_public_ip(str(ip_obj.sixtofour))
        if ip_obj.teredo is not None:
            server_v4, client_v4 = ip_obj.teredo
            _assert_global_public_ip(str(server_v4))
            _assert_global_public_ip(str(client_v4))
        if ip_obj in _NAT64_WELL_KNOWN_NET or ip_obj in _NAT64_LOCAL_USE_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            _assert_global_public_ip(str(embedded_v4))
            raise WebhookOutboxValidationError("NAT64 synthesized IPv6 webhook target is forbidden")

    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_IPV4_NET:
        raise WebhookOutboxValidationError("CGNAT 100.64.0.0/10 webhook target is forbidden")

    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or not ip_obj.is_global
    ):
        raise WebhookOutboxValidationError(f"Non-public or reserved target IP '{ip_obj}' rejected by SSRF guard")

    return str(ip_obj)


def validate_webhook_target_url(
    url: str,
    *,
    resolver: AddressResolver | None = None,
    allowed_ports: Sequence[int] = (443,),
) -> ValidatedWebhookTarget:
    """Validate an outbound HTTPS webhook URL and verify all resolved A/AAAA records."""
    if not isinstance(url, str) or not url.strip():
        raise WebhookOutboxValidationError("Webhook URL must be a non-empty string")
    raw_url = url.strip()
    if any(ord(c) <= 32 or ord(c) == 127 for c in raw_url):
        raise WebhookOutboxValidationError("Webhook URL contains whitespace or control chars")

    try:
        parts = urlsplit(raw_url)
    except ValueError as exc:
        raise WebhookOutboxValidationError(f"Malformed webhook URL: {exc}") from exc

    if parts.scheme.lower() != "https":
        raise WebhookOutboxValidationError("Webhook target URL must use https://")
    if parts.username is not None or parts.password is not None:
        raise WebhookOutboxValidationError("Webhook target URL must not contain userinfo")

    raw_host = parts.hostname
    if not raw_host:
        raise WebhookOutboxValidationError("Webhook target URL is missing hostname")
    host = raw_host.strip().lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain", "metadata.google.internal"}:
        raise WebhookOutboxValidationError("Forbidden internal webhook hostname")
    if host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa")):
        raise WebhookOutboxValidationError("Forbidden local-domain webhook hostname")

    # Reject raw IP literals directly (even before DNS resolution):
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if is_ip_literal:
        raise WebhookOutboxValidationError("Webhook target URL must use a public DNS hostname")

    if "." not in host or any(not lbl or len(lbl) > 63 for lbl in host.split(".")):
        raise WebhookOutboxValidationError("Webhook hostname must be a valid public FQDN")

    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise WebhookOutboxValidationError("Invalid webhook URL port") from exc

    port = explicit_port if explicit_port is not None else 443
    allowed_port_set = {int(p) for p in allowed_ports}
    if port not in allowed_port_set:
        raise WebhookOutboxValidationError(
            f"Webhook port {port} is not in allowed HTTPS ports {sorted(allowed_port_set)}"
        )

    active_resolver = resolver if resolver is not None else _default_socket_resolver
    try:
        resolved_raw = list(active_resolver(host, port))
    except OSError as exc:
        raise WebhookOutboxValidationError(f"DNS resolution failed for webhook hostname '{host}'") from exc

    if not resolved_raw:
        raise WebhookOutboxValidationError(f"DNS resolution returned zero addresses for '{host}'")

    validated_ips: list[str] = []
    seen_ips: set[str] = set()
    for candidate_ip in resolved_raw:
        canonical_ip = _assert_global_public_ip(candidate_ip)
        if canonical_ip not in seen_ips:
            seen_ips.add(canonical_ip)
            validated_ips.append(canonical_ip)

    return ValidatedWebhookTarget(
        url=raw_url,
        hostname=host,
        port=port,
        resolved_ips=tuple(validated_ips),
    )


def _validate_secret_material(secret: str, label: str = "signing_secret") -> bytes:
    if not isinstance(secret, str) or len(secret.strip()) < 16:
        raise WebhookOutboxValidationError(f"{label} must be at least 16 non-whitespace characters")
    return secret.encode("utf-8")


def _coerce_body_bytes(payload_body: bytes | str) -> bytes:
    if isinstance(payload_body, bytes):
        return payload_body
    if isinstance(payload_body, str):
        return payload_body.encode("utf-8")
    raise WebhookOutboxValidationError("payload_body must be bytes or UTF-8 str")


def sign_webhook_payload(
    payload_body: bytes | str,
    *,
    primary_secret: str,
    timestamp: int | None = None,
    previous_secret: str | None = None,
) -> str:
    """Sign ``<unix_ts>.<body_bytes>`` with primary (and optional rotating previous) key."""
    primary_bytes = _validate_secret_material(primary_secret, "primary_secret")
    body_bytes = _coerce_body_bytes(payload_body)
    ts = int(time.time()) if timestamp is None else int(timestamp)
    if isinstance(timestamp, bool) or ts <= 0:
        raise WebhookOutboxValidationError("timestamp must be a positive Unix epoch integer")

    signing_input = f"{ts}.".encode("ascii") + body_bytes
    sig_primary = hmac.new(primary_bytes, signing_input, hashlib.sha256).hexdigest()

    parts = [f"t={ts}", f"v1={sig_primary}"]
    if previous_secret is not None and previous_secret.strip():
        prev_bytes = _validate_secret_material(previous_secret, "previous_secret")
        sig_prev = hmac.new(prev_bytes, signing_input, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig_primary, sig_prev):
            parts.append(f"v1={sig_prev}")

    return ",".join(parts)


def verify_webhook_signature(
    payload_body: bytes | str,
    signature_header: str,
    *,
    secrets: str | Sequence[str],
    now_ts: int | None = None,
    max_tolerance_s: int = DEFAULT_TOLERANCE_SECONDS,
    event_id: str | None = None,
    replay_cache: WebhookReplayCache | MutableSet[tuple[str, int]] | None = None,
) -> bool:
    """Verify ``t=...,v1=...`` webhook signature, timestamp tolerance, and replay state."""
    body_bytes = _coerce_body_bytes(payload_body)
    if not isinstance(signature_header, str) or not signature_header.strip():
        raise WebhookOutboxValidationError("Missing X-Webhook-Signature header")
    if max_tolerance_s < 0:
        raise WebhookOutboxValidationError("max_tolerance_s must be >= 0")

    secret_list = [secrets] if isinstance(secrets, str) else list(secrets)
    if not secret_list:
        raise WebhookOutboxValidationError("At least one verification secret is required")
    secret_bytes_list = [_validate_secret_material(s, "verification_secret") for s in secret_list]

    parsed_ts: int | None = None
    v1_digests: list[str] = []
    for raw_token in signature_header.split(","):
        token = raw_token.strip()
        if "=" not in token:
            raise WebhookOutboxValidationError("Malformed webhook signature token")
        key, val = token.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key == "t":
            if parsed_ts is not None:
                raise WebhookOutboxValidationError("Duplicate timestamp field in signature header")
            try:
                parsed_ts = int(val)
            except ValueError as exc:
                raise WebhookOutboxValidationError("Invalid signature timestamp") from exc
        elif key == "v1":
            low_digest = val.lower()
            if not _HEX64_RE.fullmatch(low_digest):
                raise WebhookOutboxValidationError("Invalid v1 hex digest in signature header")
            v1_digests.append(low_digest)

    if parsed_ts is None or parsed_ts <= 0 or not v1_digests:
        raise WebhookOutboxValidationError("Signature header missing required t or v1 fields")

    ref_ts = int(time.time()) if now_ts is None else int(now_ts)
    if abs(ref_ts - parsed_ts) > max_tolerance_s:
        raise WebhookOutboxValidationError("Webhook signature timestamp outside allowed tolerance window")

    signing_input = f"{parsed_ts}.".encode("ascii") + body_bytes
    matched = False
    for sec_bytes in secret_bytes_list:
        expected = hmac.new(sec_bytes, signing_input, hashlib.sha256).hexdigest()
        for provided in v1_digests:
            if hmac.compare_digest(expected, provided):
                matched = True

    if not matched:
        raise WebhookOutboxValidationError("Webhook HMAC-SHA256 signature verification failed")

    if replay_cache is not None and event_id is not None:
        clean_eid = event_id.strip()
        if not clean_eid:
            raise WebhookOutboxValidationError("event_id must not be empty when replay_cache is set")
        if isinstance(replay_cache, WebhookReplayCache):
            replay_cache.check_and_record(
                clean_eid,
                parsed_ts,
                now_ts=ref_ts,
                tolerance_s=max_tolerance_s,
            )
        else:
            replay_key = (clean_eid, parsed_ts)
            if replay_key in replay_cache:
                raise WebhookOutboxValidationError("Replayed webhook signature detected for event_id and timestamp")
            replay_cache.add(replay_key)

    return True


def _derive_subkey(master_bytes: bytes, purpose: bytes) -> bytes:
    return hmac.new(master_bytes, purpose, hashlib.sha256).digest()


def _keystream_xor(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    offset = 0
    while offset < len(data):
        block = hmac.new(
            enc_key,
            nonce + counter.to_bytes(8, "big"),
            hashlib.sha256,
        ).digest()
        take = min(len(block), len(data) - offset)
        for i in range(take):
            out[offset + i] = data[offset + i] ^ block[i]
        offset += take
        counter += 1
    return bytes(out)


def _encrypt_secret_at_rest(plaintext_secret: str, master_bytes: bytes) -> str:
    if not plaintext_secret:
        return ""
    enc_key = _derive_subkey(master_bytes, b"ff-webhook-outbox-enc-v1")
    mac_key = _derive_subkey(master_bytes, b"ff-webhook-outbox-mac-v1")
    nonce = secrets.token_bytes(16)
    ct = _keystream_xor(plaintext_secret.encode("utf-8"), enc_key, nonce)
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).hexdigest()
    return f"{nonce.hex()}:{ct.hex()}:{tag}"


def _decrypt_secret_at_rest(envelope: str, master_bytes: bytes) -> str:
    if not envelope:
        return ""
    parts = envelope.split(":")
    if len(parts) != 3:
        raise WebhookOutboxValidationError("Corrupted encrypted webhook secret envelope")
    try:
        nonce = bytes.fromhex(parts[0])
        ct = bytes.fromhex(parts[1])
    except ValueError as exc:
        raise WebhookOutboxValidationError("Invalid hex in encrypted webhook envelope") from exc
    if len(nonce) != 16:
        raise WebhookOutboxValidationError("Invalid nonce length in encrypted webhook envelope")

    enc_key = _derive_subkey(master_bytes, b"ff-webhook-outbox-enc-v1")
    mac_key = _derive_subkey(master_bytes, b"ff-webhook-outbox-mac-v1")
    expected_tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(parts[2], expected_tag):
        raise WebhookOutboxValidationError("Encrypted webhook secret failed MAC integrity check")

    pt = _keystream_xor(ct, enc_key, nonce)
    try:
        return pt.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebhookOutboxValidationError("Decrypted webhook secret is not valid UTF-8") from exc


def _validate_tenant_id(tenant_id: str) -> str:
    cleaned = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not _TENANT_ID_RE.fullmatch(cleaned):
        raise WebhookOutboxValidationError("Invalid tenant_id format")
    return cleaned


def _validate_entity_id(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not _ENTITY_ID_RE.fullmatch(cleaned):
        raise WebhookOutboxValidationError(f"Invalid {field_name} format")
    return cleaned


class WebhookOutboxStore:
    """SQLite WAL store for tenant-isolated endpoints, outbox leases, and DLQ replay."""

    def __init__(self, db_path: Path | str, *, master_key: str) -> None:
        self._master_bytes = _validate_secret_material(master_key, "master_key")
        raw_path = Path(db_path)
        self._validate_db_path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        self._validate_db_path(raw_path)
        self._db_path = raw_path
        self._init_schema()

    @staticmethod
    def _validate_db_path(path: Path) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise WebhookOutboxValidationError(f"Symlink SQLite path rejected: {path}")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_symlink():
                raise WebhookOutboxValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")
        if path.exists():
            if not path.is_file():
                raise WebhookOutboxValidationError(f"SQLite path is not a regular file: {path}")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                raise WebhookOutboxValidationError(f"SQLite path failed O_NOFOLLOW check: {path}") from exc
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._validate_db_path(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS webhook_endpoints (
                        endpoint_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        url TEXT NOT NULL,
                        description TEXT NOT NULL,
                        status TEXT NOT NULL,
                        circuit_threshold INTEGER NOT NULL,
                        consecutive_failures INTEGER NOT NULL,
                        primary_secret_enc TEXT NOT NULL,
                        primary_secret_sha256 TEXT NOT NULL,
                        previous_secret_enc TEXT NOT NULL,
                        previous_secret_sha256 TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS webhook_outbox_events (
                        event_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        endpoint_id TEXT NOT NULL REFERENCES webhook_endpoints(endpoint_id),
                        event_type TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempt INTEGER NOT NULL,
                        max_attempts INTEGER NOT NULL,
                        next_attempt_at TEXT NOT NULL,
                        lease_token TEXT,
                        lease_expires_at TEXT,
                        last_http_status INTEGER,
                        last_error TEXT NOT NULL,
                        last_response_excerpt TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(tenant_id, endpoint_id, idempotency_key)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_webhook_outbox_due
                        ON webhook_outbox_events (status, next_attempt_at)
                    """
                )
        finally:
            conn.close()

    def wal_mode(self) -> str:
        """Return active SQLite ``journal_mode`` (expected ``'wal'``)."""
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    @staticmethod
    def _row_to_endpoint(row: sqlite3.Row) -> WebhookEndpoint:
        return WebhookEndpoint(
            endpoint_id=str(row["endpoint_id"]),
            tenant_id=str(row["tenant_id"]),
            url=str(row["url"]),
            description=str(row["description"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            circuit_threshold=int(row["circuit_threshold"]),
            consecutive_failures=int(row["consecutive_failures"]),
            primary_secret_sha256=str(row["primary_secret_sha256"]),
            previous_secret_sha256=str(row["previous_secret_sha256"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> WebhookOutboxEvent:
        return WebhookOutboxEvent(
            event_id=str(row["event_id"]),
            tenant_id=str(row["tenant_id"]),
            endpoint_id=str(row["endpoint_id"]),
            event_type=str(row["event_type"]),
            idempotency_key=str(row["idempotency_key"]),
            payload_json=str(row["payload_json"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            attempt=int(row["attempt"]),
            max_attempts=int(row["max_attempts"]),
            next_attempt_at=str(row["next_attempt_at"]),
            lease_token=str(row["lease_token"]) if row["lease_token"] is not None else None,
            lease_expires_at=(str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None),
            last_http_status=(int(row["last_http_status"]) if row["last_http_status"] is not None else None),
            last_error=str(row["last_error"]),
            last_response_excerpt=str(row["last_response_excerpt"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def register_endpoint(
        self,
        *,
        tenant_id: str,
        url: str,
        signing_secret: str,
        description: str = "",
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        resolver: AddressResolver | None = None,
        endpoint_id: str | None = None,
    ) -> WebhookEndpoint:
        """Validate SSRF safety of ``url`` and persist encrypted signing secret."""
        norm_tenant = _validate_tenant_id(tenant_id)
        _validate_secret_material(signing_secret, "signing_secret")
        if circuit_threshold < 1 or circuit_threshold > 100:
            raise WebhookOutboxValidationError("circuit_threshold must be in 1..100")
        verified_target = validate_webhook_target_url(url, resolver=resolver)

        resolved_id = (
            _validate_entity_id(endpoint_id, "endpoint_id") if endpoint_id is not None else f"whep-{uuid.uuid4().hex}"
        )
        now_iso = datetime.now(UTC).isoformat()
        enc_primary = _encrypt_secret_at_rest(signing_secret, self._master_bytes)
        sha_primary = hashlib.sha256(signing_secret.encode("utf-8")).hexdigest()

        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO webhook_endpoints (
                        endpoint_id,
                        tenant_id,
                        url,
                        description,
                        status,
                        circuit_threshold,
                        consecutive_failures,
                        primary_secret_enc,
                        primary_secret_sha256,
                        previous_secret_enc,
                        previous_secret_sha256,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, 'active', ?, 0, ?, ?, '', '', ?, ?)
                    """,
                    (
                        resolved_id,
                        norm_tenant,
                        verified_target.url,
                        description.strip(),
                        circuit_threshold,
                        enc_primary,
                        sha_primary,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM webhook_endpoints WHERE endpoint_id = ?",
                    (resolved_id,),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise WebhookOutboxValidationError(f"Endpoint '{resolved_id}' already exists") from exc
        finally:
            conn.close()

        if row is None:
            raise WebhookOutboxError("Failed to read registered endpoint")
        return self._row_to_endpoint(row)

    def get_endpoint(self, endpoint_id: str, *, tenant_id: str) -> WebhookEndpoint:
        """Load zero-echo endpoint metadata scoped to ``tenant_id`` (404 on cross-tenant)."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ep = _validate_entity_id(endpoint_id, "endpoint_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM webhook_endpoints WHERE endpoint_id = ? AND tenant_id = ?",
                (norm_ep, norm_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")
        return self._row_to_endpoint(row)

    def rotate_endpoint_secret(
        self,
        endpoint_id: str,
        *,
        tenant_id: str,
        new_secret: str,
        retain_previous: bool = True,
    ) -> WebhookEndpoint:
        """Rotate signing secret while optionally retaining previous secret for dual-signing."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ep = _validate_entity_id(endpoint_id, "endpoint_id")
        _validate_secret_material(new_secret, "new_secret")
        enc_new = _encrypt_secret_at_rest(new_secret, self._master_bytes)
        sha_new = hashlib.sha256(new_secret.encode("utf-8")).hexdigest()
        now_iso = datetime.now(UTC).isoformat()

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM webhook_endpoints WHERE endpoint_id = ? AND tenant_id = ?",
                    (norm_ep, norm_tenant),
                ).fetchone()
                if row is None:
                    raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")
                prev_enc = str(row["primary_secret_enc"]) if retain_previous else ""
                prev_sha = str(row["primary_secret_sha256"]) if retain_previous else ""
                conn.execute(
                    """
                    UPDATE webhook_endpoints
                    SET primary_secret_enc = ?,
                        primary_secret_sha256 = ?,
                        previous_secret_enc = ?,
                        previous_secret_sha256 = ?,
                        updated_at = ?
                    WHERE endpoint_id = ? AND tenant_id = ?
                    """,
                    (enc_new, sha_new, prev_enc, prev_sha, now_iso, norm_ep, norm_tenant),
                )
                updated = conn.execute(
                    "SELECT * FROM webhook_endpoints WHERE endpoint_id = ?",
                    (norm_ep,),
                ).fetchone()
        finally:
            conn.close()

        if updated is None:
            raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")
        return self._row_to_endpoint(updated)

    def reactivate_endpoint(self, endpoint_id: str, *, tenant_id: str) -> WebhookEndpoint:
        """Reset circuit-breaker suspension and consecutive failure count for ``endpoint_id``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ep = _validate_entity_id(endpoint_id, "endpoint_id")
        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE webhook_endpoints
                    SET status = 'active', consecutive_failures = 0, updated_at = ?
                    WHERE endpoint_id = ? AND tenant_id = ?
                    """,
                    (now_iso, norm_ep, norm_tenant),
                )
                if cur.rowcount == 0:
                    raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")
                row = conn.execute(
                    "SELECT * FROM webhook_endpoints WHERE endpoint_id = ?",
                    (norm_ep,),
                ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")
        return self._row_to_endpoint(row)

    def _load_endpoint_for_signing(
        self,
        endpoint_id: str,
        *,
        tenant_id: str,
    ) -> tuple[WebhookEndpoint, str, str | None]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM webhook_endpoints WHERE endpoint_id = ? AND tenant_id = ?",
                (endpoint_id, tenant_id),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise WebhookOutboxNotFoundError(f"Webhook endpoint '{endpoint_id}' not found")
        ep = self._row_to_endpoint(row)
        primary = _decrypt_secret_at_rest(str(row["primary_secret_enc"]), self._master_bytes)
        prev_raw = str(row["previous_secret_enc"])
        previous = _decrypt_secret_at_rest(prev_raw, self._master_bytes) if prev_raw else None
        return ep, primary, previous

    def enqueue_webhook_event(
        self,
        *,
        tenant_id: str,
        endpoint_id: str,
        event_type: str,
        idempotency_key: str,
        payload: Mapping[str, Any],
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        available_at: datetime | None = None,
        event_id: str | None = None,
    ) -> WebhookOutboxEvent:
        """Idempotently enqueue an outbound webhook event scoped to ``tenant_id``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ep = _validate_entity_id(endpoint_id, "endpoint_id")
        clean_type = event_type.strip() if isinstance(event_type, str) else ""
        if not _EVENT_TYPE_RE.fullmatch(clean_type):
            raise WebhookOutboxValidationError("Invalid event_type format")
        norm_idem = _validate_entity_id(idempotency_key, "idempotency_key")
        if not isinstance(payload, Mapping):
            raise WebhookOutboxValidationError("payload must be a JSON-serializable mapping")
        if max_attempts < 1 or max_attempts > 25:
            raise WebhookOutboxValidationError("max_attempts must be between 1 and 25")

        try:
            payload_json = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))
        except TypeError as exc:
            raise WebhookOutboxValidationError(f"Non-serializable webhook payload: {exc}") from exc

        sched_dt = (available_at or datetime.now(UTC)).astimezone(UTC)
        now_iso = datetime.now(UTC).isoformat()
        resolved_ev_id = (
            _validate_entity_id(event_id, "event_id") if event_id is not None else f"whev-{uuid.uuid4().hex}"
        )

        conn = self._connect()
        try:
            with conn:
                ep_row = conn.execute(
                    "SELECT endpoint_id FROM webhook_endpoints WHERE endpoint_id = ? AND tenant_id = ?",
                    (norm_ep, norm_tenant),
                ).fetchone()
                if ep_row is None:
                    raise WebhookOutboxNotFoundError(f"Webhook endpoint '{norm_ep}' not found")

                existing = conn.execute(
                    """
                    SELECT * FROM webhook_outbox_events
                    WHERE tenant_id = ? AND endpoint_id = ? AND idempotency_key = ?
                    """,
                    (norm_tenant, norm_ep, norm_idem),
                ).fetchone()
                if existing is not None:
                    return self._row_to_event(existing)

                conn.execute(
                    """
                    INSERT INTO webhook_outbox_events (
                        event_id,
                        tenant_id,
                        endpoint_id,
                        event_type,
                        idempotency_key,
                        payload_json,
                        status,
                        attempt,
                        max_attempts,
                        next_attempt_at,
                        lease_token,
                        lease_expires_at,
                        last_http_status,
                        last_error,
                        last_response_excerpt,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, NULL, '', '', ?, ?)
                    """,
                    (
                        resolved_ev_id,
                        norm_tenant,
                        norm_ep,
                        clean_type,
                        norm_idem,
                        payload_json,
                        max_attempts,
                        sched_dt.isoformat(),
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM webhook_outbox_events WHERE event_id = ?",
                    (resolved_ev_id,),
                ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise WebhookOutboxError("Failed to read enqueued webhook event")
        return self._row_to_event(row)

    def get_event(self, event_id: str, *, tenant_id: str) -> WebhookOutboxEvent:
        """Load an outbox event scoped strictly to ``tenant_id`` (404 on unknown/cross-tenant)."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ev = _validate_entity_id(event_id, "event_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM webhook_outbox_events WHERE event_id = ? AND tenant_id = ?",
                (norm_ev, norm_tenant),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise WebhookOutboxNotFoundError(f"Webhook event '{norm_ev}' not found")
        return self._row_to_event(row)

    def claim_due_events(
        self,
        *,
        now_utc: datetime | None = None,
        limit: int = 20,
        lease_seconds: int = 60,
        tenant_id: str | None = None,
    ) -> list[ClaimedWebhookEvent]:
        """Atomically claim due events on active endpoints and issue fenced lease tokens."""
        if limit < 1 or limit > 200:
            raise WebhookOutboxValidationError("limit must be between 1 and 200")
        if lease_seconds < 1 or lease_seconds > 3600:
            raise WebhookOutboxValidationError("lease_seconds must be between 1 and 3600")

        ref_now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref_now.isoformat()
        exp_iso = (ref_now + timedelta(seconds=lease_seconds)).isoformat()
        norm_tenant = _validate_tenant_id(tenant_id) if tenant_id is not None else None

        claimed: list[ClaimedWebhookEvent] = []
        conn = self._connect()
        try:
            with conn:
                if norm_tenant is None:
                    rows = conn.execute(
                        """
                        SELECT e.*
                        FROM webhook_outbox_events e
                        JOIN webhook_endpoints ep ON ep.endpoint_id = e.endpoint_id
                        WHERE ep.status = 'active'
                          AND e.attempt < e.max_attempts
                          AND (
                              (e.status IN ('pending', 'retrying') AND e.next_attempt_at <= ?)
                              OR (
                                  e.status = 'delivering'
                                  AND e.lease_expires_at IS NOT NULL
                                  AND e.lease_expires_at <= ?
                              )
                          )
                        ORDER BY e.next_attempt_at ASC, e.created_at ASC
                        LIMIT ?
                        """,
                        (now_iso, now_iso, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT e.*
                        FROM webhook_outbox_events e
                        JOIN webhook_endpoints ep ON ep.endpoint_id = e.endpoint_id
                        WHERE e.tenant_id = ?
                          AND ep.status = 'active'
                          AND e.attempt < e.max_attempts
                          AND (
                              (e.status IN ('pending', 'retrying') AND e.next_attempt_at <= ?)
                              OR (
                                  e.status = 'delivering'
                                  AND e.lease_expires_at IS NOT NULL
                                  AND e.lease_expires_at <= ?
                              )
                          )
                        ORDER BY e.next_attempt_at ASC, e.created_at ASC
                        LIMIT ?
                        """,
                        (norm_tenant, now_iso, now_iso, limit),
                    ).fetchall()

                for row in rows:
                    ev_id = str(row["event_id"])
                    prev_attempt = int(row["attempt"])
                    new_attempt = prev_attempt + 1
                    token = f"lease-{uuid.uuid4().hex}"
                    cur = conn.execute(
                        """
                        UPDATE webhook_outbox_events
                        SET status = 'delivering',
                            attempt = ?,
                            lease_token = ?,
                            lease_expires_at = ?,
                            updated_at = ?
                        WHERE event_id = ? AND attempt = ?
                        """,
                        (new_attempt, token, exp_iso, now_iso, ev_id, prev_attempt),
                    )
                    if cur.rowcount == 1:
                        claimed.append(
                            ClaimedWebhookEvent(
                                event_id=ev_id,
                                tenant_id=str(row["tenant_id"]),
                                endpoint_id=str(row["endpoint_id"]),
                                event_type=str(row["event_type"]),
                                idempotency_key=str(row["idempotency_key"]),
                                payload_json=str(row["payload_json"]),
                                attempt=new_attempt,
                                max_attempts=int(row["max_attempts"]),
                                lease_token=token,
                            )
                        )
        finally:
            conn.close()

        return claimed

    def record_delivery_outcome(
        self,
        *,
        event_id: str,
        attempt: int,
        lease_token: str,
        outcome: DeliveryOutcomeKind,
        http_status: int | None = None,
        next_attempt_at: datetime | None = None,
        error_message: str = "",
        response_excerpt: str = "",
        now_utc: datetime | None = None,
    ) -> WebhookOutboxEvent:
        """Commit fenced delivery outcome; reject stale worker leases with HTTP 422."""
        norm_ev = _validate_entity_id(event_id, "event_id")
        if not lease_token or not isinstance(lease_token, str):
            raise WebhookOutboxValidationError("Missing lease_token")
        if outcome not in {"delivered", "retrying", "dead_letter"}:
            raise WebhookOutboxValidationError(f"Unsupported delivery outcome '{outcome}'")

        ref_now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref_now.isoformat()
        next_iso = next_attempt_at.astimezone(UTC).isoformat() if next_attempt_at is not None else now_iso
        capped_excerpt = response_excerpt[:DEFAULT_MAX_RESPONSE_BYTES]
        capped_error = error_message[:512]

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM webhook_outbox_events WHERE event_id = ?",
                    (norm_ev,),
                ).fetchone()
                if row is None:
                    raise WebhookOutboxNotFoundError(f"Webhook event '{norm_ev}' not found")

                cur_status = str(row["status"])
                cur_attempt = int(row["attempt"])
                cur_token = row["lease_token"]
                if (
                    cur_status != "delivering"
                    or cur_attempt != attempt
                    or cur_token is None
                    or not hmac.compare_digest(str(cur_token), lease_token)
                ):
                    raise WebhookOutboxValidationError(
                        f"Stale worker lease rejected for event '{norm_ev}' "
                        f"(expected attempt={cur_attempt}, got attempt={attempt})"
                    )

                ep_id = str(row["endpoint_id"])
                conn.execute(
                    """
                    UPDATE webhook_outbox_events
                    SET status = ?,
                        next_attempt_at = ?,
                        lease_token = NULL,
                        lease_expires_at = NULL,
                        last_http_status = ?,
                        last_error = ?,
                        last_response_excerpt = ?,
                        updated_at = ?
                    WHERE event_id = ? AND attempt = ? AND lease_token = ?
                    """,
                    (
                        outcome,
                        next_iso,
                        http_status,
                        capped_error,
                        capped_excerpt,
                        now_iso,
                        norm_ev,
                        attempt,
                        lease_token,
                    ),
                )

                if outcome == "delivered":
                    conn.execute(
                        """
                        UPDATE webhook_endpoints
                        SET consecutive_failures = 0, updated_at = ?
                        WHERE endpoint_id = ?
                        """,
                        (now_iso, ep_id),
                    )
                else:
                    ep_row = conn.execute(
                        "SELECT consecutive_failures, circuit_threshold FROM webhook_endpoints WHERE endpoint_id = ?",
                        (ep_id,),
                    ).fetchone()
                    if ep_row is not None:
                        new_fails = int(ep_row["consecutive_failures"]) + 1
                        threshold = int(ep_row["circuit_threshold"])
                        new_ep_status = "suspended" if new_fails >= threshold else "active"
                        conn.execute(
                            """
                            UPDATE webhook_endpoints
                            SET consecutive_failures = ?, status = ?, updated_at = ?
                            WHERE endpoint_id = ?
                            """,
                            (new_fails, new_ep_status, now_iso, ep_id),
                        )

                updated = conn.execute(
                    "SELECT * FROM webhook_outbox_events WHERE event_id = ?",
                    (norm_ev,),
                ).fetchone()
        finally:
            conn.close()

        if updated is None:
            raise WebhookOutboxNotFoundError(f"Webhook event '{norm_ev}' not found")
        return self._row_to_event(updated)

    def replay_dead_letter_event(
        self,
        *,
        tenant_id: str,
        event_id: str,
        now_utc: datetime | None = None,
        reactivate_suspended_endpoint: bool = True,
    ) -> WebhookOutboxEvent:
        """Reset a dead-lettered webhook event back to ``pending`` for manual replay."""
        norm_tenant = _validate_tenant_id(tenant_id)
        norm_ev = _validate_entity_id(event_id, "event_id")
        ref_now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref_now.isoformat()

        conn = self._connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT * FROM webhook_outbox_events WHERE event_id = ? AND tenant_id = ?",
                    (norm_ev, norm_tenant),
                ).fetchone()
                if row is None:
                    raise WebhookOutboxNotFoundError(f"Webhook event '{norm_ev}' not found")
                if str(row["status"]) != "dead_letter":
                    raise WebhookOutboxValidationError(
                        f"Only dead_letter events can be replayed (got '{row['status']}')"
                    )
                ep_id = str(row["endpoint_id"])
                conn.execute(
                    """
                    UPDATE webhook_outbox_events
                    SET status = 'pending',
                        attempt = 0,
                        next_attempt_at = ?,
                        lease_token = NULL,
                        lease_expires_at = NULL,
                        last_error = '',
                        updated_at = ?
                    WHERE event_id = ? AND tenant_id = ?
                    """,
                    (now_iso, now_iso, norm_ev, norm_tenant),
                )
                if reactivate_suspended_endpoint:
                    conn.execute(
                        """
                        UPDATE webhook_endpoints
                        SET status = 'active', consecutive_failures = 0, updated_at = ?
                        WHERE endpoint_id = ? AND tenant_id = ?
                        """,
                        (now_iso, ep_id, norm_tenant),
                    )
                updated = conn.execute(
                    "SELECT * FROM webhook_outbox_events WHERE event_id = ?",
                    (norm_ev,),
                ).fetchone()
        finally:
            conn.close()

        if updated is None:
            raise WebhookOutboxNotFoundError(f"Webhook event '{norm_ev}' not found")
        return self._row_to_event(updated)


def _parse_retry_after_seconds(raw_header: str | None, *, max_backoff_s: float) -> float | None:
    if not raw_header:
        return None
    cleaned = raw_header.strip()
    if not cleaned.isdigit():
        return None
    val = float(int(cleaned))
    return min(max_backoff_s, max(1.0, val))


def _read_capped_response_text(resp: httpx.Response, max_bytes: int) -> str:
    collected = bytearray()
    for chunk in resp.iter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - len(collected)
        if remaining <= 0:
            break
        collected.extend(chunk[:remaining])
        if len(collected) >= max_bytes:
            break
    return bytes(collected).decode("utf-8", errors="replace")


def dispatch_due_webhooks(
    store: WebhookOutboxStore,
    *,
    transport: httpx.BaseTransport | None = None,
    resolver: AddressResolver | None = None,
    now_utc: datetime | None = None,
    limit: int = 20,
    timeout_s: float = 10.0,
    base_backoff_s: float = 5.0,
    max_backoff_s: float = 300.0,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
) -> DispatchBatchSummary:
    """Claim and dispatch due webhooks via ``httpx.Client(follow_redirects=False)``."""
    ref_now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    claimed_list = store.claim_due_events(now_utc=ref_now, limit=limit)
    if not claimed_list:
        return DispatchBatchSummary(
            claimed_count=0,
            delivered_count=0,
            retrying_count=0,
            dead_letter_count=0,
        )

    delivered_count = 0
    retrying_count = 0
    dead_letter_count = 0
    capped_bytes = max(64, min(max_response_bytes, DEFAULT_MAX_RESPONSE_BYTES))

    with httpx.Client(
        transport=transport,
        follow_redirects=False,
        timeout=timeout_s,
    ) as client:
        for item in claimed_list:
            ep, primary_secret, prev_secret = store._load_endpoint_for_signing(
                item.endpoint_id,
                tenant_id=item.tenant_id,
            )

            # Re-verify SSRF / DNS-rebinding safety immediately before outbound connect:
            try:
                validate_webhook_target_url(ep.url, resolver=resolver)
            except WebhookOutboxValidationError as exc:
                store.record_delivery_outcome(
                    event_id=item.event_id,
                    attempt=item.attempt,
                    lease_token=item.lease_token,
                    outcome="dead_letter",
                    http_status=None,
                    error_message=f"Dispatch SSRF guard blocked target: {exc}",
                    now_utc=ref_now,
                )
                dead_letter_count += 1
                continue

            body_bytes = item.payload_json.encode("utf-8")
            sig_header = sign_webhook_payload(
                body_bytes,
                primary_secret=primary_secret,
                previous_secret=prev_secret,
                timestamp=int(ref_now.timestamp()),
            )
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "FilmFusion-Webhooks/1.0",
                "X-Webhook-Id": item.event_id,
                "X-Webhook-Event": item.event_type,
                "X-Webhook-Signature": sig_header,
                "Idempotency-Key": item.idempotency_key,
            }

            try:
                with client.stream("POST", ep.url, content=body_bytes, headers=headers) as resp:
                    status_code = resp.status_code
                    retry_after_hdr = resp.headers.get("Retry-After")
                    excerpt = _read_capped_response_text(resp, capped_bytes)
            except httpx.TransportError as exc:
                if item.attempt >= item.max_attempts:
                    store.record_delivery_outcome(
                        event_id=item.event_id,
                        attempt=item.attempt,
                        lease_token=item.lease_token,
                        outcome="dead_letter",
                        http_status=None,
                        error_message=f"TransportError exhausted retries: {type(exc).__name__}",
                        now_utc=ref_now,
                    )
                    dead_letter_count += 1
                else:
                    delay_s = min(max_backoff_s, base_backoff_s * (2 ** (item.attempt - 1)))
                    store.record_delivery_outcome(
                        event_id=item.event_id,
                        attempt=item.attempt,
                        lease_token=item.lease_token,
                        outcome="retrying",
                        http_status=None,
                        next_attempt_at=ref_now + timedelta(seconds=delay_s),
                        error_message=f"TransportError: {type(exc).__name__}",
                        now_utc=ref_now,
                    )
                    retrying_count += 1
                continue

            if 200 <= status_code < 300:
                store.record_delivery_outcome(
                    event_id=item.event_id,
                    attempt=item.attempt,
                    lease_token=item.lease_token,
                    outcome="delivered",
                    http_status=status_code,
                    response_excerpt=excerpt,
                    now_utc=ref_now,
                )
                delivered_count += 1
            elif 300 <= status_code < 400:
                store.record_delivery_outcome(
                    event_id=item.event_id,
                    attempt=item.attempt,
                    lease_token=item.lease_token,
                    outcome="dead_letter",
                    http_status=status_code,
                    error_message=f"HTTP {status_code} redirect forbidden by SSRF policy",
                    response_excerpt=excerpt,
                    now_utc=ref_now,
                )
                dead_letter_count += 1
            elif status_code in {408, 429} or 500 <= status_code < 600:
                if item.attempt >= item.max_attempts:
                    store.record_delivery_outcome(
                        event_id=item.event_id,
                        attempt=item.attempt,
                        lease_token=item.lease_token,
                        outcome="dead_letter",
                        http_status=status_code,
                        error_message=f"HTTP {status_code} exhausted max_attempts={item.max_attempts}",
                        response_excerpt=excerpt,
                        now_utc=ref_now,
                    )
                    dead_letter_count += 1
                else:
                    ra_delay = (
                        _parse_retry_after_seconds(retry_after_hdr, max_backoff_s=max_backoff_s)
                        if status_code == 429
                        else None
                    )
                    delay_s = (
                        ra_delay
                        if ra_delay is not None
                        else min(max_backoff_s, base_backoff_s * (2 ** (item.attempt - 1)))
                    )
                    store.record_delivery_outcome(
                        event_id=item.event_id,
                        attempt=item.attempt,
                        lease_token=item.lease_token,
                        outcome="retrying",
                        http_status=status_code,
                        next_attempt_at=ref_now + timedelta(seconds=delay_s),
                        error_message=f"Retryable HTTP {status_code}",
                        response_excerpt=excerpt,
                        now_utc=ref_now,
                    )
                    retrying_count += 1
            else:
                # Non-retryable 4xx (400, 401, 403, 404, 410, 422, etc.) -> immediate dead_letter
                store.record_delivery_outcome(
                    event_id=item.event_id,
                    attempt=item.attempt,
                    lease_token=item.lease_token,
                    outcome="dead_letter",
                    http_status=status_code,
                    error_message=f"Non-retryable HTTP {status_code}",
                    response_excerpt=excerpt,
                    now_utc=ref_now,
                )
                dead_letter_count += 1

    return DispatchBatchSummary(
        claimed_count=len(claimed_list),
        delivered_count=delivered_count,
        retrying_count=retrying_count,
        dead_letter_count=dead_letter_count,
    )


__all__ = [
    "AddressResolver",
    "ClaimedWebhookEvent",
    "DEFAULT_CIRCUIT_THRESHOLD",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_TOLERANCE_SECONDS",
    "DispatchBatchSummary",
    "ValidatedWebhookTarget",
    "WebhookEndpoint",
    "WebhookOutboxError",
    "WebhookOutboxEvent",
    "WebhookOutboxNotFoundError",
    "WebhookOutboxStore",
    "WebhookOutboxValidationError",
    "WebhookReplayCache",
    "dispatch_due_webhooks",
    "sign_webhook_payload",
    "validate_webhook_target_url",
    "verify_webhook_signature",
]
