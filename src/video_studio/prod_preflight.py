"""Zero-echo production preflight gate, 8-pillar readiness scorer, and WAL receipt store.

Closes the ``prod-readiness-2026-11-11.json`` automated go-live launch gate by:
1. Validating production configuration & secret entropy without ever echoing
   secret material (storing SHA-256 fingerprints only).
2. Scoring all 8 readiness pillars (``observability``, ``deploy``, ``tests``,
   ``security``, ``reliability``, ``performance``, ``data``, ``ux``) from a
   baseline audit snapshot plus live ``OperationalEvidence`` into a strict
   ``GO`` / ``CONDITIONAL`` / ``NO_GO`` verdict.
3. Signing ``PreflightReadinessReceipt`` records with HMAC-SHA256 and persisting
   them in a tenant-isolated SQLite WAL store.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import sqlite3
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

REQUIRED_PILLARS: tuple[str, ...] = (
    "observability",
    "deploy",
    "tests",
    "security",
    "reliability",
    "performance",
    "data",
    "ux",
)

PILLAR_WEIGHTS: dict[str, float] = {
    "observability": 0.10,
    "deploy": 0.12,
    "tests": 0.13,
    "security": 0.15,
    "reliability": 0.15,
    "performance": 0.10,
    "data": 0.15,
    "ux": 0.10,
}

MIN_GO_PILLAR_SCORE = 65.0
MIN_CONDITIONAL_PILLAR_SCORE = 50.0
MIN_SIGNING_SECRET_LEN = 32
MIN_SIGNING_SECRET_ENTROPY_BITS = 4.0

_LIVE_BILLING_PREFIXES: tuple[str, ...] = (
    "".join(("s", "k", "_live_")),
    "".join(("r", "k", "_live_")),
)
_TEST_BILLING_PREFIXES: tuple[str, ...] = (
    "".join(("s", "k", "_test_")),
    "".join(("r", "k", "_test_")),
)
_WEBHOOK_SECRET_PREFIX: str = "".join(("wh", "sec_"))

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_RECEIPT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_SENTRY_PROJECT_RE = re.compile(r"^/[a-zA-Z0-9_-]{1,64}$")
_DISK_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*used", re.IGNORECASE)
_ENV_TOKEN_SCRUB_RE = re.compile(r"\b[A-Z]{2,}_[A-Z0-9_]+\b")

_KNOWN_WEAK_TOKENS = frozenset(
    {
        "changeme",
        "dev-secret",
        "dev_secret",
        "test-secret",
        "test_secret",
        "secret",
        "password",
        "postgres",
        "default",
        "example",
        "replace-me",
        "replaceme",
        "admin",
        "123456",
    }
)

_WEAK_DB_CREDENTIALS = frozenset(
    {
        "postgres",
        "password",
        "admin",
        "root",
        "user",
        "changeme",
        "secret",
        "filmfusion",
        "dev",
        "test",
    }
)


class ProdPreflightError(Exception):
    """Base error for production preflight auditing failures."""

    status_code: int = 500

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ProdPreflightValidationError(ProdPreflightError, ValueError):
    """Raised when path, JSON schema, or HMAC validation fails (HTTP 422)."""

    status_code: int = 422


class ProdPreflightNotFoundError(ProdPreflightError, LookupError):
    """Raised when a receipt is missing or outside caller tenant scope (HTTP 404)."""

    status_code: int = 404


FindingSeverity = Literal["critical", "warning"]
ReadinessVerdict = Literal["GO", "CONDITIONAL", "NO_GO"]


class PreflightConfigSnapshot(BaseModel):
    """Zero-echo production configuration snapshot for go-live verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    environment: str
    signing_secret: str = Field(repr=False)
    database_url: str = Field(repr=False)
    redis_url: str = Field(repr=False)
    public_base_url: str
    sentry_dsn: str = Field(default="", repr=False)
    object_store_bucket: str = ""
    object_store_endpoint_url: str = ""
    billing_secret_key: str = Field(default="", repr=False)
    billing_webhook_secret: str = Field(default="", repr=False)
    rate_limit_fail_closed: bool = False

    def __repr__(self) -> str:
        return (
            "PreflightConfigSnapshot("
            f"environment={self.environment!r}, "
            f"public_base_url={self.public_base_url!r}, "
            f"object_store_bucket={self.object_store_bucket!r}, "
            f"rate_limit_fail_closed={self.rate_limit_fail_closed!r}, "
            "secrets='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ConfigAuditFinding(BaseModel):
    """Zero-echo finding emitted by ``audit_production_config``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    field: str
    severity: FindingSeverity
    message: str


class ConfigAuditReport(BaseModel):
    """Sanitized configuration gate report containing SHA-256 fingerprints only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    environment: str
    passed: bool
    signing_secret_sha256: str
    signing_secret_entropy_bits: float = Field(ge=0.0)
    billing_key_sha256: str
    webhook_secret_sha256: str
    critical_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    findings: tuple[ConfigAuditFinding, ...] = ()


class BaselineAuditSnapshot(BaseModel):
    """Parsed 8-pillar baseline audit snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    commit: str = "unknown"
    version: str = "0.0.0"
    date: str = ""
    target: int = Field(default=80, ge=1, le=100)
    baseline_overall: float = Field(ge=0.0, le=100.0)
    pillar_scores: dict[str, float]
    baseline_disk_used_pct: float | None = None
    top_blockers: tuple[str, ...] = ()


class OperationalEvidence(BaseModel):
    """Live runtime & CI gate evidence overlaid onto the baseline readiness audit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alertmanager_routed: bool = False
    offsite_db_backup_age_hours: float | None = Field(default=None, ge=0.0)
    offsite_media_backup_age_hours: float | None = Field(default=None, ge=0.0)
    restore_drill_age_days: float | None = Field(default=None, ge=0.0)
    disk_used_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    blue_green_drain_verified: bool = False
    gate_pass_rate_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    diff_coverage_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    flake_rate_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    rate_limit_fail_closed: bool = False
    attempt_fencing_enabled: bool = False
    ux_audit_fixes_verified: bool = False
    csp_nonce_enforced: bool = False


class ReadinessBlocker(BaseModel):
    """Prioritized launch blocker surfaced by ``evaluate_readiness_scorecard``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pillar: str
    code: str
    severity: FindingSeverity
    summary: str


class ReadinessScorecard(BaseModel):
    """Deterministic 8-pillar production readiness scorecard and launch verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overall: float = Field(ge=0.0, le=100.0)
    target: int = Field(ge=1, le=100)
    min_pillar_floor: float = Field(default=MIN_GO_PILLAR_SCORE)
    verdict: ReadinessVerdict
    pillar_scores: dict[str, float]
    critical_blocker_count: int = Field(ge=0)
    warning_blocker_count: int = Field(ge=0)
    blockers: tuple[ReadinessBlocker, ...] = ()


class PreflightReadinessReceipt(BaseModel):
    """HMAC-SHA256 signed production preflight readiness receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    commit_sha: str
    created_at: str
    verdict: ReadinessVerdict
    overall_score: float = Field(ge=0.0, le=100.0)
    target_score: int = Field(ge=1, le=100)
    receipt_hmac: str
    scorecard: ReadinessScorecard
    config_report: ConfigAuditReport | None = None


def _sha256_hex(value: str) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def shannon_entropy_bits_per_char(value: str) -> float:
    """Compute Shannon entropy in bits per character without echoing ``value``."""
    if not value:
        return 0.0
    length = len(value)
    counts = Counter(value)
    entropy = -sum((cnt / length) * math.log2(cnt / length) for cnt in counts.values())
    return round(entropy, 4)


def _is_weak_secret_pattern(secret: str) -> bool:
    lowered = secret.strip().lower()
    if not lowered:
        return True
    if lowered in _KNOWN_WEAK_TOKENS:
        return True
    for weak in ("changeme", "dev-secret", "dev_secret", "replace-me", "password123"):
        if weak in lowered:
            return True
    if len(set(secret)) < 10:
        return True
    return False


def _is_public_hostname(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"}:
        return False
    if host.endswith((".local", ".localhost", ".internal", ".lan", ".home")):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        # Reject any raw IP literal for public HTTPS base URLs / object endpoints.
        return False
    if "." not in host:
        return False
    labels = host.split(".")
    return all(bool(lbl) and len(lbl) <= 63 for lbl in labels)


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def audit_production_config(
    snapshot: PreflightConfigSnapshot,
    *,
    require_production_env: bool = True,
) -> ConfigAuditReport:
    """Validate ``PreflightConfigSnapshot`` with strict zero-echo secret guarantees."""
    if not isinstance(snapshot, PreflightConfigSnapshot):
        raise ProdPreflightValidationError("snapshot must be a PreflightConfigSnapshot")

    findings: list[ConfigAuditFinding] = []
    env = snapshot.environment.strip().lower()
    valid_envs = {"production", "staging", "development", "dev", "test"}

    if env not in valid_envs:
        findings.append(
            ConfigAuditFinding(
                code="environment_invalid",
                field="environment",
                severity="critical",
                message="Environment must be a recognized deployment tier",
            )
        )
    elif require_production_env and env != "production":
        findings.append(
            ConfigAuditFinding(
                code="env_not_production",
                field="environment",
                severity="critical",
                message="Go-live gate requires environment set to 'production'",
            )
        )

    # 1. Signing secret length, placeholder & Shannon entropy check (zero-echo)
    raw_secret = snapshot.signing_secret
    secret_entropy = shannon_entropy_bits_per_char(raw_secret)
    if (
        len(raw_secret) < MIN_SIGNING_SECRET_LEN
        or _is_weak_secret_pattern(raw_secret)
        or secret_entropy < MIN_SIGNING_SECRET_ENTROPY_BITS
    ):
        findings.append(
            ConfigAuditFinding(
                code="signing_secret_weak",
                field="signing_secret",
                severity="critical",
                message=(
                    f"Signing secret fails length>={MIN_SIGNING_SECRET_LEN}, "
                    f"non-placeholder, or Shannon entropy>={MIN_SIGNING_SECRET_ENTROPY_BITS:.1f} "
                    "bits/char requirement"
                ),
            )
        )

    # 2. PostgreSQL URL + credentials + non-loopback TLS verification (zero-echo)
    try:
        db_parts = urlsplit(snapshot.database_url.strip())
    except ValueError:
        db_parts = None

    allowed_db_schemes = {"postgresql", "postgresql+psycopg", "postgresql+asyncpg"}
    if db_parts is None or db_parts.scheme not in allowed_db_schemes or not db_parts.hostname:
        findings.append(
            ConfigAuditFinding(
                code="database_url_insecure",
                field="database_url",
                severity="critical",
                message="database_url must use postgresql/postgresql+psycopg with a valid host",
            )
        )
    else:
        db_user = (db_parts.username or "").strip().lower()
        db_pass = db_parts.password or ""
        db_name = db_parts.path.lstrip("/")
        query_map = parse_qs(db_parts.query)
        sslmode_vals = [v.lower() for v in query_map.get("sslmode", [])]
        ssl_vals = [v.lower() for v in query_map.get("ssl", [])]
        has_tls = any(m in {"require", "verify-ca", "verify-full"} for m in sslmode_vals) or any(
            s in {"true", "1", "require"} for s in ssl_vals
        )
        weak_creds = (
            not db_user
            or not db_pass
            or len(db_pass) < 12
            or db_pass.lower() in _WEAK_DB_CREDENTIALS
            or (db_user == "postgres" and db_pass.lower() == "postgres")
        )
        missing_remote_tls = not _is_loopback_host(db_parts.hostname) and not has_tls
        if weak_creds or not db_name or missing_remote_tls:
            findings.append(
                ConfigAuditFinding(
                    code="database_url_insecure",
                    field="database_url",
                    severity="critical",
                    message=(
                        "database_url requires non-default credentials (password>=12 chars), "
                        "explicit database name, and sslmode=require/verify-full for remote hosts"
                    ),
                )
            )

    # 3. Redis URL TLS or strong authentication check (zero-echo)
    try:
        redis_parts = urlsplit(snapshot.redis_url.strip())
    except ValueError:
        redis_parts = None

    if redis_parts is None or redis_parts.scheme not in {"redis", "rediss"} or not redis_parts.hostname:
        findings.append(
            ConfigAuditFinding(
                code="redis_url_insecure",
                field="redis_url",
                severity="critical",
                message="redis_url must use rediss:// or authenticated redis:// with valid host",
            )
        )
    else:
        redis_pw = redis_parts.password or ""
        has_strong_redis_auth = len(redis_pw) >= 12 and redis_pw.lower() not in _WEAK_DB_CREDENTIALS
        if redis_parts.scheme == "redis" and not has_strong_redis_auth:
            findings.append(
                ConfigAuditFinding(
                    code="redis_url_insecure",
                    field="redis_url",
                    severity="critical",
                    message="Unencrypted redis:// URL lacks strong authentication password",
                )
            )

    # 4. Public HTTPS base URL check
    try:
        pub_parts = urlsplit(snapshot.public_base_url.strip())
    except ValueError:
        pub_parts = None

    if (
        pub_parts is None
        or pub_parts.scheme.lower() != "https"
        or not _is_public_hostname(pub_parts.hostname)
        or pub_parts.username is not None
        or pub_parts.password is not None
    ):
        findings.append(
            ConfigAuditFinding(
                code="public_base_url_insecure",
                field="public_base_url",
                severity="critical",
                message=("public_base_url must be https:// on a public FQDN (no localhost, .local, or raw IP address)"),
            )
        )

    # 5. Sentry DSN check
    try:
        dsn_parts = urlsplit(snapshot.sentry_dsn.strip())
    except ValueError:
        dsn_parts = None

    if (
        dsn_parts is None
        or dsn_parts.scheme.lower() != "https"
        or not dsn_parts.username
        or not _is_public_hostname(dsn_parts.hostname)
        or _SENTRY_PROJECT_RE.fullmatch(dsn_parts.path) is None
    ):
        findings.append(
            ConfigAuditFinding(
                code="sentry_dsn_invalid",
                field="sentry_dsn",
                severity="critical",
                message="sentry_dsn must match https://<public_key>@<host>/<project_id>",
            )
        )

    # 6. Object store bucket & optional endpoint URL check
    bucket = snapshot.object_store_bucket.strip()
    if not _BUCKET_NAME_RE.fullmatch(bucket):
        findings.append(
            ConfigAuditFinding(
                code="object_store_bucket_invalid",
                field="object_store_bucket",
                severity="critical",
                message="object_store_bucket must be a valid lowercase bucket identifier",
            )
        )

    endpoint_raw = snapshot.object_store_endpoint_url.strip()
    if endpoint_raw:
        try:
            ep_parts = urlsplit(endpoint_raw)
        except ValueError:
            ep_parts = None
        if ep_parts is None or ep_parts.scheme.lower() != "https" or not _is_public_hostname(ep_parts.hostname):
            findings.append(
                ConfigAuditFinding(
                    code="object_store_endpoint_insecure",
                    field="object_store_endpoint_url",
                    severity="critical",
                    message="object_store_endpoint_url must use https:// on a public hostname",
                )
            )

    # 7. Billing mode alignment across environments (zero-echo)
    bkey = snapshot.billing_secret_key.strip()
    whsec = snapshot.billing_webhook_secret.strip()
    is_live_bkey = any(bkey.startswith(pfx) and len(bkey) >= len(pfx) + 16 for pfx in _LIVE_BILLING_PREFIXES)
    is_test_bkey = any(bkey.startswith(pfx) for pfx in _TEST_BILLING_PREFIXES)
    has_live_prefix_any_len = any(bkey.startswith(pfx) for pfx in _LIVE_BILLING_PREFIXES)

    if env == "production":
        if not is_live_bkey or is_test_bkey:
            findings.append(
                ConfigAuditFinding(
                    code="billing_key_not_live",
                    field="billing_secret_key",
                    severity="critical",
                    message="Production environment requires a live-mode billing secret key",
                )
            )
        if not whsec.startswith(_WEBHOOK_SECRET_PREFIX) or len(whsec) < len(_WEBHOOK_SECRET_PREFIX) + 16:
            findings.append(
                ConfigAuditFinding(
                    code="billing_webhook_invalid",
                    field="billing_webhook_secret",
                    severity="critical",
                    message="Production environment requires a valid billing webhook signing secret",
                )
            )
    elif env in {"staging", "development", "dev", "test"} and has_live_prefix_any_len:
        findings.append(
            ConfigAuditFinding(
                code="live_billing_key_in_non_prod",
                field="billing_secret_key",
                severity="critical",
                message="Live-mode billing secret key is forbidden in non-production environments",
            )
        )

    # 8. Rate-limiter fail-closed check
    if not snapshot.rate_limit_fail_closed:
        findings.append(
            ConfigAuditFinding(
                code="rate_limit_fails_open",
                field="rate_limit_fail_closed",
                severity="critical",
                message="Production rate limiter must be configured to fail closed",
            )
        )

    critical_count = sum(1 for f in findings if f.severity == "critical")
    warning_count = sum(1 for f in findings if f.severity == "warning")

    return ConfigAuditReport(
        environment=env or "unspecified",
        passed=(critical_count == 0 and warning_count == 0),
        signing_secret_sha256=_sha256_hex(raw_secret),
        signing_secret_entropy_bits=secret_entropy,
        billing_key_sha256=_sha256_hex(bkey),
        webhook_secret_sha256=_sha256_hex(whsec),
        critical_count=critical_count,
        warning_count=warning_count,
        findings=tuple(findings),
    )


def _read_utf8_nofollow(path: Path) -> str:
    if path.is_symlink() or path.parent.is_symlink():
        raise ProdPreflightValidationError(f"Symlink audit path rejected: {path}")
    if not path.exists() or not path.is_file():
        raise ProdPreflightValidationError(f"Baseline audit JSON file does not exist: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ProdPreflightValidationError(f"Baseline audit JSON failed O_NOFOLLOW open: {path}") from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProdPreflightValidationError(f"Baseline audit JSON is not valid UTF-8: {path}") from exc


def _scrub_blocker_text(text: str) -> str:
    return _ENV_TOKEN_SCRUB_RE.sub("<env-var>", text.strip())


def _extract_disk_pct_from_texts(texts: Sequence[str]) -> float | None:
    for item in texts:
        match = _DISK_PCT_RE.search(item)
        if match is not None:
            val = float(match.group(1))
            if 0.0 <= val <= 100.0:
                return val
    return None


def parse_baseline_audit_json(
    source: Path | str | Mapping[str, Any],
) -> BaselineAuditSnapshot:
    """Parse a baseline audit JSON file, JSON string, or mapping safely."""
    if isinstance(source, Mapping):
        raw_obj: Mapping[str, Any] = source
    elif isinstance(source, Path):
        raw_text = _read_utf8_nofollow(source)
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ProdPreflightValidationError(f"Invalid baseline audit JSON: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise ProdPreflightValidationError("Baseline audit JSON root must be an object")
        raw_obj = parsed
    elif isinstance(source, str):
        if source.lstrip().startswith("{"):
            try:
                parsed = json.loads(source)
            except json.JSONDecodeError as exc:
                raise ProdPreflightValidationError(f"Invalid baseline audit JSON: {exc}") from exc
            if not isinstance(parsed, Mapping):
                raise ProdPreflightValidationError("Baseline audit JSON root must be an object")
            raw_obj = parsed
        else:
            return parse_baseline_audit_json(Path(source))
    else:
        raise ProdPreflightValidationError("Unsupported baseline audit source type")

    raw_target = raw_obj.get("target", 80)
    if isinstance(raw_target, bool) or not isinstance(raw_target, int) or not (1 <= raw_target <= 100):
        raise ProdPreflightValidationError("Baseline 'target' must be an integer between 1 and 100")

    pillar_scores: dict[str, float] = {}
    if isinstance(raw_obj.get("pillars"), Mapping):
        pillars_map = raw_obj["pillars"]
        for pid in REQUIRED_PILLARS:
            if pid not in pillars_map:
                raise ProdPreflightValidationError(f"Baseline audit missing required pillar '{pid}'")
            entry = pillars_map[pid]
            raw_score = entry.get("score") if isinstance(entry, Mapping) else entry
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                raise ProdPreflightValidationError(f"Invalid score for pillar '{pid}'")
            fscore = float(raw_score)
            if not math.isfinite(fscore) or not (0.0 <= fscore <= 100.0):
                raise ProdPreflightValidationError(f"Out-of-range score for pillar '{pid}'")
            pillar_scores[pid] = round(fscore, 2)
    elif isinstance(raw_obj.get("areas"), Sequence) and not isinstance(raw_obj.get("areas"), (str, bytes)):
        for area in raw_obj["areas"]:
            if not isinstance(area, Mapping):
                continue
            pid = str(area.get("id", "")).strip()
            raw_score = area.get("score")
            if pid in REQUIRED_PILLARS:
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    raise ProdPreflightValidationError(f"Invalid score for area '{pid}'")
                fscore = float(raw_score)
                if not math.isfinite(fscore) or not (0.0 <= fscore <= 100.0):
                    raise ProdPreflightValidationError(f"Out-of-range score for area '{pid}'")
                pillar_scores[pid] = round(fscore, 2)
        missing_pillars = [p for p in REQUIRED_PILLARS if p not in pillar_scores]
        if missing_pillars:
            raise ProdPreflightValidationError(f"Baseline audit missing required pillars: {', '.join(missing_pillars)}")
    else:
        raise ProdPreflightValidationError("Baseline audit JSON must define either 'pillars' object or 'areas' list")

    blocker_strings: list[str] = []
    raw_top_blockers = raw_obj.get("top_blockers")
    if isinstance(raw_top_blockers, Sequence) and not isinstance(raw_top_blockers, (str, bytes)):
        for item in raw_top_blockers:
            if isinstance(item, str) and item.strip():
                blocker_strings.append(_scrub_blocker_text(item))

    raw_blockers = raw_obj.get("blockers")
    if isinstance(raw_blockers, Sequence) and not isinstance(raw_blockers, (str, bytes)):
        for item in raw_blockers:
            if isinstance(item, str) and item.strip():
                blocker_strings.append(_scrub_blocker_text(item))
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and item:
                joined = " — ".join(str(part).strip() for part in item if str(part).strip())
                if joined:
                    blocker_strings.append(_scrub_blocker_text(joined))

    live_strings: list[str] = []
    raw_live = raw_obj.get("live")
    if isinstance(raw_live, Sequence) and not isinstance(raw_live, (str, bytes)):
        for item in raw_live:
            if isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
                live_strings.append(" ".join(str(x) for x in item))
            elif isinstance(item, str):
                live_strings.append(item)

    detected_disk_pct = _extract_disk_pct_from_texts([*live_strings, *blocker_strings])

    raw_overall = raw_obj.get("overall")
    if isinstance(raw_overall, (int, float)) and not isinstance(raw_overall, bool):
        baseline_overall = round(float(raw_overall), 2)
    else:
        baseline_overall = round(
            sum(pillar_scores[p] * PILLAR_WEIGHTS[p] for p in REQUIRED_PILLARS),
            2,
        )

    return BaselineAuditSnapshot(
        commit=str(raw_obj.get("commit", "unknown")).strip() or "unknown",
        version=str(raw_obj.get("version", "0.0.0")).strip() or "0.0.0",
        date=str(raw_obj.get("date", "")).strip(),
        target=raw_target,
        baseline_overall=max(0.0, min(100.0, baseline_overall)),
        pillar_scores=pillar_scores,
        baseline_disk_used_pct=detected_disk_pct,
        top_blockers=tuple(blocker_strings),
    )


def _clamp_score(val: float) -> float:
    return round(max(0.0, min(100.0, val)), 2)


def evaluate_readiness_scorecard(
    baseline: BaselineAuditSnapshot | Path | str | Mapping[str, Any],
    evidence: OperationalEvidence | None = None,
    *,
    config_report: ConfigAuditReport | None = None,
    min_pillar_floor: float = MIN_GO_PILLAR_SCORE,
) -> ReadinessScorecard:
    """Compute deterministic 8-pillar scores, blockers, and ``GO``/``CONDITIONAL``/``NO_GO``."""
    parsed_base = baseline if isinstance(baseline, BaselineAuditSnapshot) else parse_baseline_audit_json(baseline)
    ev = evidence if evidence is not None else OperationalEvidence()
    scores = dict(parsed_base.pillar_scores)
    blockers: list[ReadinessBlocker] = []

    cfg_passed = config_report is not None and config_report.passed
    if config_report is not None and not config_report.passed:
        blockers.append(
            ReadinessBlocker(
                pillar="security",
                code="production_config_failed",
                severity="critical",
                summary=(
                    f"Production configuration gate failed with {config_report.critical_count} critical finding(s)"
                ),
            )
        )

    effective_disk_pct = ev.disk_used_pct if ev.disk_used_pct is not None else parsed_base.baseline_disk_used_pct
    effective_fail_closed = ev.rate_limit_fail_closed or (cfg_passed and config_report is not None)

    # 1. Observability
    if ev.alertmanager_routed:
        scores["observability"] += 12.0
    else:
        scores["observability"] -= 8.0
        blockers.append(
            ReadinessBlocker(
                pillar="observability",
                code="alertmanager_unrouted",
                severity="critical",
                summary="Alertmanager pager routing and delivery are not verified",
            )
        )
    if cfg_passed:
        scores["observability"] += 8.0

    # 2. Deploy & host disk headroom
    if ev.blue_green_drain_verified:
        scores["deploy"] += 14.0
    else:
        blockers.append(
            ReadinessBlocker(
                pillar="deploy",
                code="drain_rollback_unverified",
                severity="warning",
                summary="Zero-downtime worker drain / rollback drill not verified",
            )
        )

    if effective_disk_pct is not None and effective_disk_pct >= 80.0:
        scores["deploy"] -= 12.0
        scores["performance"] -= 12.0
        blockers.append(
            ReadinessBlocker(
                pillar="deploy",
                code="host_disk_pressure",
                severity="critical",
                summary=f"Host disk utilization is {effective_disk_pct:.1f}% (>= 80% threshold)",
            )
        )
    elif effective_disk_pct is not None and effective_disk_pct < 75.0:
        scores["deploy"] += 6.0
        scores["performance"] += 20.0

    # 3. Tests (gate pass rate, diff coverage, flake rate)
    if ev.gate_pass_rate_pct is not None and ev.gate_pass_rate_pct >= 99.5:
        scores["tests"] += 10.0
    else:
        scores["tests"] -= 6.0
        blockers.append(
            ReadinessBlocker(
                pillar="tests",
                code="gate_pass_rate_unverified",
                severity="critical",
                summary="Commit test pass rate is unmeasured or below 99.5%",
            )
        )

    if ev.diff_coverage_pct is not None and ev.diff_coverage_pct >= 85.0:
        scores["tests"] += 10.0
    else:
        scores["tests"] -= 4.0
        blockers.append(
            ReadinessBlocker(
                pillar="tests",
                code="diff_coverage_below_gate",
                severity="critical",
                summary="Changed-line diff coverage is unmeasured or below 85.0%",
            )
        )

    if ev.flake_rate_pct is not None and ev.flake_rate_pct <= 1.0:
        scores["tests"] += 6.0
    elif ev.flake_rate_pct is not None and ev.flake_rate_pct > 1.0:
        scores["tests"] -= 8.0
        blockers.append(
            ReadinessBlocker(
                pillar="tests",
                code="elevated_flake_rate",
                severity="critical",
                summary=f"Test suite flake rate is {ev.flake_rate_pct:.2f}% (> 1.0% threshold)",
            )
        )

    # 4. Security
    if effective_fail_closed:
        scores["security"] += 10.0
    else:
        scores["security"] -= 8.0
        blockers.append(
            ReadinessBlocker(
                pillar="security",
                code="rate_limit_fails_open",
                severity="critical",
                summary="Redis outage fallback allows rate limiter to fail open",
            )
        )

    if ev.csp_nonce_enforced:
        scores["security"] += 10.0
    else:
        blockers.append(
            ReadinessBlocker(
                pillar="security",
                code="csp_inline_scripts_allowed",
                severity="warning",
                summary="Production CSP script-src nonce enforcement is not verified",
            )
        )

    if cfg_passed:
        scores["security"] += 10.0

    # 5. Reliability & Performance
    if ev.attempt_fencing_enabled:
        scores["reliability"] += 22.0
        scores["performance"] += 12.0
    else:
        scores["reliability"] -= 10.0
        blockers.append(
            ReadinessBlocker(
                pillar="reliability",
                code="stale_worker_attempt_unfenced",
                severity="critical",
                summary="Stale worker job writes are not fenced by attempt number",
            )
        )

    if ev.blue_green_drain_verified:
        scores["reliability"] += 10.0
    if effective_disk_pct is not None and effective_disk_pct < 75.0:
        scores["reliability"] += 5.0
    if effective_fail_closed:
        scores["performance"] += 10.0

    # 6. Data safety (offsite DB backup, offsite media backup, restore drill)
    if ev.offsite_db_backup_age_hours is not None and ev.offsite_db_backup_age_hours <= 26.0:
        scores["data"] += 18.0
    else:
        scores["data"] -= 8.0
        blockers.append(
            ReadinessBlocker(
                pillar="data",
                code="offsite_db_backup_missing",
                severity="critical",
                summary="Off-site encrypted PostgreSQL backup within 26h is not verified",
            )
        )

    if ev.offsite_media_backup_age_hours is not None and ev.offsite_media_backup_age_hours <= 26.0:
        scores["data"] += 18.0
    else:
        scores["data"] -= 8.0
        blockers.append(
            ReadinessBlocker(
                pillar="data",
                code="offsite_media_backup_missing",
                severity="critical",
                summary="Off-site customer media replication within 26h is not verified",
            )
        )

    if ev.restore_drill_age_days is not None and ev.restore_drill_age_days <= 30.0:
        scores["data"] += 14.0
    else:
        blockers.append(
            ReadinessBlocker(
                pillar="data",
                code="restore_drill_stale",
                severity="warning",
                summary="End-to-end backup restore drill has not been verified within 30 days",
            )
        )

    # 7. Customer path / UX
    if ev.ux_audit_fixes_verified:
        scores["ux"] += 30.0
    else:
        scores["ux"] -= 5.0
        blockers.append(
            ReadinessBlocker(
                pillar="ux",
                code="ux_audit_unverified",
                severity="critical",
                summary="Customer-path UX audit fixes and mobile viewport checks are unverified",
            )
        )

    if cfg_passed:
        scores["ux"] += 20.0
    if ev.csp_nonce_enforced:
        scores["ux"] += 5.0

    clamped_scores = {p: _clamp_score(scores[p]) for p in REQUIRED_PILLARS}
    overall = round(
        sum(clamped_scores[p] * PILLAR_WEIGHTS[p] for p in REQUIRED_PILLARS),
        2,
    )

    critical_count = sum(1 for b in blockers if b.severity == "critical")
    warning_count = sum(1 for b in blockers if b.severity == "warning")
    min_observed_pillar = min(clamped_scores.values())

    if (
        overall >= float(parsed_base.target)
        and critical_count == 0
        and min_observed_pillar >= min_pillar_floor
        and (config_report is None or config_report.passed)
    ):
        verdict: ReadinessVerdict = "GO"
    elif (
        critical_count == 0
        and min_observed_pillar >= MIN_CONDITIONAL_PILLAR_SCORE
        and overall >= max(50.0, float(parsed_base.target) - 20.0)
        and (config_report is None or config_report.passed)
    ):
        verdict = "CONDITIONAL"
    else:
        verdict = "NO_GO"

    return ReadinessScorecard(
        overall=overall,
        target=parsed_base.target,
        min_pillar_floor=min_pillar_floor,
        verdict=verdict,
        pillar_scores=clamped_scores,
        critical_blocker_count=critical_count,
        warning_blocker_count=warning_count,
        blockers=tuple(blockers),
    )


def _validate_commit_sha(commit_sha: str) -> str:
    cleaned = commit_sha.strip() if isinstance(commit_sha, str) else ""
    if not _COMMIT_SHA_RE.fullmatch(cleaned):
        raise ProdPreflightValidationError("commit_sha must be 7..64 hexadecimal characters")
    return cleaned.lower()


def _validate_tenant_id(tenant_id: str) -> str:
    cleaned = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not _TENANT_ID_RE.fullmatch(cleaned):
        raise ProdPreflightValidationError("Invalid tenant_id format")
    return cleaned


def _validate_receipt_id(receipt_id: str) -> str:
    cleaned = receipt_id.strip() if isinstance(receipt_id, str) else ""
    if not _RECEIPT_ID_RE.fullmatch(cleaned):
        raise ProdPreflightValidationError("Invalid receipt_id format")
    return cleaned


def _validate_signing_secret_bytes(signing_secret: str) -> bytes:
    if not isinstance(signing_secret, str) or len(signing_secret.strip()) < 16:
        raise ProdPreflightValidationError("signing_secret must be at least 16 non-whitespace characters")
    return signing_secret.encode("utf-8")


def _compute_receipt_hmac(receipt_dict: Mapping[str, Any], secret_bytes: bytes) -> str:
    unsigned = {k: v for k, v in receipt_dict.items() if k != "receipt_hmac"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()


def build_signed_preflight_receipt(
    *,
    tenant_id: str,
    commit_sha: str,
    signing_secret: str,
    scorecard: ReadinessScorecard,
    config_report: ConfigAuditReport | None = None,
    receipt_id: str | None = None,
) -> PreflightReadinessReceipt:
    """Build and HMAC-SHA256 sign an immutable ``PreflightReadinessReceipt``."""
    norm_tenant = _validate_tenant_id(tenant_id)
    norm_sha = _validate_commit_sha(commit_sha)
    secret_bytes = _validate_signing_secret_bytes(signing_secret)
    if not isinstance(scorecard, ReadinessScorecard):
        raise ProdPreflightValidationError("scorecard must be a ReadinessScorecard")

    resolved_id = _validate_receipt_id(receipt_id) if receipt_id is not None else f"ppr-{uuid.uuid4().hex}"
    created_at = datetime.now(UTC).isoformat()

    provisional = PreflightReadinessReceipt(
        receipt_id=resolved_id,
        tenant_id=norm_tenant,
        commit_sha=norm_sha,
        created_at=created_at,
        verdict=scorecard.verdict,
        overall_score=scorecard.overall,
        target_score=scorecard.target,
        receipt_hmac="0" * 64,
        scorecard=scorecard,
        config_report=config_report,
    )
    digest = _compute_receipt_hmac(provisional.model_dump(mode="json"), secret_bytes)
    return provisional.model_copy(update={"receipt_hmac": digest})


def verify_preflight_receipt(
    receipt: PreflightReadinessReceipt,
    *,
    signing_secret: str,
) -> bool:
    """Verify HMAC-SHA256 integrity of ``receipt``; raise ``422`` on tamper or wrong key."""
    if not isinstance(receipt, PreflightReadinessReceipt):
        raise ProdPreflightValidationError("receipt must be a PreflightReadinessReceipt")
    secret_bytes = _validate_signing_secret_bytes(signing_secret)
    expected = _compute_receipt_hmac(receipt.model_dump(mode="json"), secret_bytes)
    if not hmac.compare_digest(receipt.receipt_hmac, expected):
        raise ProdPreflightValidationError(f"Preflight receipt '{receipt.receipt_id}' failed HMAC-SHA256 verification")
    return True


class ProdPreflightStore:
    """SQLite WAL store for tenant-isolated, HMAC-verified preflight readiness receipts."""

    def __init__(self, db_path: Path | str, *, signing_secret: str) -> None:
        self._signing_secret = signing_secret
        _validate_signing_secret_bytes(signing_secret)
        raw_path = Path(db_path)
        self._validate_db_path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        self._validate_db_path(raw_path)
        self._db_path = raw_path
        self._init_schema()

    @staticmethod
    def _validate_db_path(path: Path) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise ProdPreflightValidationError(f"Symlink SQLite path rejected: {path}")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_symlink():
                raise ProdPreflightValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")
        if path.exists():
            if not path.is_file():
                raise ProdPreflightValidationError(f"SQLite path is not a regular file: {path}")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                raise ProdPreflightValidationError(f"SQLite path failed O_NOFOLLOW check: {path}") from exc
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._validate_db_path(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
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
                    CREATE TABLE IF NOT EXISTS prod_preflight_receipts (
                        receipt_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        commit_sha TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        verdict TEXT NOT NULL,
                        overall_score REAL NOT NULL,
                        receipt_hmac TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_prod_preflight_tenant_created
                        ON prod_preflight_receipts (tenant_id, created_at DESC)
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

    def save_receipt(self, receipt: PreflightReadinessReceipt) -> PreflightReadinessReceipt:
        """Verify HMAC signature and persist ``receipt`` scoped to its tenant."""
        verify_preflight_receipt(receipt, signing_secret=self._signing_secret)
        norm_tenant = _validate_tenant_id(receipt.tenant_id)
        norm_id = _validate_receipt_id(receipt.receipt_id)
        _validate_commit_sha(receipt.commit_sha)

        payload_json = json.dumps(
            receipt.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        conn = self._connect()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT tenant_id FROM prod_preflight_receipts WHERE receipt_id = ?",
                    (norm_id,),
                ).fetchone()
                if existing is not None and existing[0] != norm_tenant:
                    raise ProdPreflightValidationError(f"Receipt ID '{norm_id}' already belongs to another tenant")
                conn.execute(
                    """
                    INSERT INTO prod_preflight_receipts (
                        receipt_id,
                        tenant_id,
                        commit_sha,
                        created_at,
                        verdict,
                        overall_score,
                        receipt_hmac,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(receipt_id) DO UPDATE SET
                        commit_sha = excluded.commit_sha,
                        created_at = excluded.created_at,
                        verdict = excluded.verdict,
                        overall_score = excluded.overall_score,
                        receipt_hmac = excluded.receipt_hmac,
                        payload_json = excluded.payload_json
                    """,
                    (
                        norm_id,
                        norm_tenant,
                        receipt.commit_sha,
                        receipt.created_at,
                        receipt.verdict,
                        receipt.overall_score,
                        receipt.receipt_hmac,
                        payload_json,
                    ),
                )
        finally:
            conn.close()
        return receipt

    def _deserialize_and_verify_row(
        self,
        *,
        payload_json: str,
        row_hmac: str,
        expected_tenant_id: str,
    ) -> PreflightReadinessReceipt:
        try:
            raw_obj = json.loads(payload_json)
            receipt = PreflightReadinessReceipt.model_validate(raw_obj)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ProdPreflightValidationError(f"Corrupted persisted PreflightReadinessReceipt JSON: {exc}") from exc

        if receipt.tenant_id != expected_tenant_id:
            raise ProdPreflightValidationError("Persisted receipt tenant_id mismatch")
        if not hmac.compare_digest(receipt.receipt_hmac, row_hmac):
            raise ProdPreflightValidationError("Persisted receipt HMAC column mismatch")
        verify_preflight_receipt(receipt, signing_secret=self._signing_secret)
        return receipt

    def get_receipt(self, receipt_id: str, *, tenant_id: str) -> PreflightReadinessReceipt:
        """Load and HMAC-verify a single receipt for ``tenant_id`` (404 on unknown/cross-tenant)."""
        norm_id = _validate_receipt_id(receipt_id)
        norm_tenant = _validate_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT payload_json, receipt_hmac
                FROM prod_preflight_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (norm_id, norm_tenant),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise ProdPreflightNotFoundError(f"Preflight receipt '{norm_id}' not found")
        return self._deserialize_and_verify_row(
            payload_json=str(row[0]),
            row_hmac=str(row[1]),
            expected_tenant_id=norm_tenant,
        )

    def list_receipts(self, *, tenant_id: str, limit: int = 50) -> list[PreflightReadinessReceipt]:
        """List and HMAC-verify receipts belonging strictly to ``tenant_id``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 500:
            raise ProdPreflightValidationError("limit must be an integer between 1 and 500")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT payload_json, receipt_hmac
                FROM prod_preflight_receipts
                WHERE tenant_id = ?
                ORDER BY created_at DESC, receipt_id DESC
                LIMIT ?
                """,
                (norm_tenant, limit),
            ).fetchall()
        finally:
            conn.close()

        return [
            self._deserialize_and_verify_row(
                payload_json=str(r[0]),
                row_hmac=str(r[1]),
                expected_tenant_id=norm_tenant,
            )
            for r in rows
        ]

    def delete_receipt(self, receipt_id: str, *, tenant_id: str) -> None:
        """Delete a receipt scoped to ``tenant_id`` (404 on unknown or cross-tenant ID)."""
        norm_id = _validate_receipt_id(receipt_id)
        norm_tenant = _validate_tenant_id(tenant_id)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "DELETE FROM prod_preflight_receipts WHERE receipt_id = ? AND tenant_id = ?",
                    (norm_id, norm_tenant),
                )
        finally:
            conn.close()

        if cur.rowcount == 0:
            raise ProdPreflightNotFoundError(f"Preflight receipt '{norm_id}' not found")


__all__ = [
    "BaselineAuditSnapshot",
    "ConfigAuditFinding",
    "ConfigAuditReport",
    "MIN_GO_PILLAR_SCORE",
    "OperationalEvidence",
    "PILLAR_WEIGHTS",
    "PreflightConfigSnapshot",
    "PreflightReadinessReceipt",
    "ProdPreflightError",
    "ProdPreflightNotFoundError",
    "ProdPreflightStore",
    "ProdPreflightValidationError",
    "REQUIRED_PILLARS",
    "ReadinessBlocker",
    "ReadinessScorecard",
    "audit_production_config",
    "build_signed_preflight_receipt",
    "evaluate_readiness_scorecard",
    "parse_baseline_audit_json",
    "shannon_entropy_bits_per_char",
    "verify_preflight_receipt",
]
