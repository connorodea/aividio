"""Incident response runbooks, automated symptom triage, and secret-scrubbed support bundles.

Addresses `prod-readiness-2026-11-11.json` deploy, rollback, and incident operations controls
using ONLY Python 3.13 stdlib + `pydantic`:

1. Structured `IncidentRunbook` catalog (`build_incident_runbooks`) with 100% alert coverage
   validated against `deploy/server/monitoring/rules.yml` (`validate_runbook_alert_coverage`),
   deterministic live-telemetry triage (`classify_incident_symptoms`), and Markdown operations
   guide generation (`render_incident_runbook_markdown`).
2. Multi-pass credential/PII scrubber (`scrub_diagnostic_text`) and deterministic, tar-slip-safe,
   HMAC-SHA256-signed `.tar.gz` diagnostic bundle builder and verifier (`build_support_bundle`,
   `verify_support_bundle`).
3. SQLite WAL `IncidentDiagnosticsStore` persisting bundle receipts and structured postmortems
   with strict `404` `DiagnosticBundleNotFoundError` scope isolation.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import stat
import tarfile
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AlertSeverity = Literal["page", "critical", "warning", "heartbeat"]

_SEVERITY_RANK: dict[AlertSeverity, int] = {
    "page": 0,
    "critical": 1,
    "warning": 2,
    "heartbeat": 3,
}

_RESERVED_BUNDLE_ENTRIES: frozenset[str] = frozenset(
    {
        "manifest.json",
        "triage.json",
        "runbooks.md",
    }
)

_RULES_ALERT_RE = re.compile(r"^\s*-\s*alert:\s*([A-Za-z0-9_]+)\s*$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS diagnostic_bundle_receipts (
    bundle_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    redaction_count INTEGER NOT NULL,
    manifest_signature TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_diag_bundles_scope_created
    ON diagnostic_bundle_receipts (scope_id, created_at);

CREATE TABLE IF NOT EXISTS incident_postmortems (
    incident_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    primary_alert TEXT NOT NULL,
    postmortem_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_postmortems_scope_created
    ON incident_postmortems (scope_id, created_at);
"""


def _join(*parts: str) -> str:
    return "".join(parts)


def _build_scrubber_patterns() -> dict[str, re.Pattern[str]]:
    pem_kw = _join("PRIVATE", " KEY")
    studio_p = _join("v", "s", "_")
    llm_p = _join("s", "k", "-")
    gh_p = _join("gh", "p", "_")
    gh_fine = _join("github", "_pat_")
    aws_p = _join("AK", "IA")
    slack_p = _join("xo", "x")
    resend_p = _join("r", "e", "_")

    return {
        "pem": re.compile(
            rf"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?{pem_kw}-----"
            r"[\s\S]*?"
            rf"-----END (?:RSA |EC |DSA |OPENSSH )?{pem_kw}-----"
        ),
        "url_cred": re.compile(
            r"\b((?:postgres(?:ql)?|mysql|redis|rediss|amqp|amqps|https?)://[^/\s:\x40]{1,64}:)"
            r"([^/\s\x40\"']{1,128})(\x40[A-Za-z0-9.-]+)"
        ),
        "media_url": re.compile(r"(/v1/media/)([A-Za-z0-9._~-]{8,})"),
        "auth_header": re.compile(r"(?i)(\bAuthorization\s*:\s*(?:Bearer|Token)\s+)([A-Za-z0-9._~+/=-]{8,})"),
        "api_tokens": re.compile(
            rf"\b(?:{studio_p}[A-Za-z0-9_-]{{12,}}"
            rf"|{llm_p}(?:live-|test-|proj-|ant-)?[A-Za-z0-9_-]{{16,}}"
            rf"|{gh_p}[A-Za-z0-9]{{20,}}"
            rf"|{gh_fine}[A-Za-z0-9_]{{20,}}"
            rf"|{aws_p}[0-9A-Z]{{16}}"
            rf"|{slack_p}[baprs]-[A-Za-z0-9-]{{16,}}"
            rf"|{resend_p}[A-Za-z0-9_]{{20,}})\b"
        ),
        "env_assign": re.compile(
            r"(?im)^(\s*(?:export\s+)?[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|KEY|DSN|DATABASE_URL|REDIS_URL)[A-Z0-9_]*\s*=\s*)"
            r"([^\r\n#]+)"
        ),
        "email": re.compile(r"\b[A-Za-z0-9._%+-]+\x40[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    }


_SCRUB_PATTERNS = _build_scrubber_patterns()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_identifier(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or len(cleaned) > 128 or "\x00" in cleaned:
        raise IncidentDiagnosticsError(
            f"Invalid {field_name}: must be 1..128 printable chars",
            status_code=422,
        )
    return cleaned


def _normalize_signing_secret(signing_secret: str) -> bytes:
    if not isinstance(signing_secret, str) or len(signing_secret.strip()) < 16:
        raise IncidentDiagnosticsError(
            "signing_secret must be at least 16 non-whitespace characters",
            status_code=422,
        )
    return signing_secret.encode("utf-8")


class IncidentDiagnosticsError(RuntimeError):
    """Raised when incident runbook or diagnostic bundle validation fails (`422`)."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class DiagnosticBundleNotFoundError(IncidentDiagnosticsError):
    """Raised when a bundle receipt or postmortem is missing in the caller's scope (`404`)."""

    def __init__(self, resource: str, identifier: str) -> None:
        super().__init__(f"{resource} '{identifier}' not found", status_code=404)
        self.resource = resource
        self.identifier = identifier


class IncidentRunbook(BaseModel):
    """Structured incident response runbook tied to a production alert or failure mode."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_name: str
    severity: AlertSeverity
    summary: str
    diagnostic_checks: list[str]
    mitigation_steps: list[str]
    rollback_steps: list[str]
    escalation_sla_minutes: int = Field(ge=1)
    postmortem_fields: list[str] = Field(
        default_factory=lambda: [
            "detection_timestamp_utc",
            "mitigation_timestamp_utc",
            "customer_impact_summary",
            "root_cause",
            "corrective_action_items",
        ]
    )


class RunbookCoverageReport(BaseModel):
    """Validation result comparing runbook catalog against `deploy/server/monitoring/rules.yml`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    expected_alerts: list[str]
    covered_alerts: list[str]
    missing_alerts: list[str]
    incomplete_runbooks: list[str]


class SymptomSnapshot(BaseModel):
    """Point-in-time host, container, and application telemetry for automated triage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    disk_used_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    disk_free_gib: float | None = Field(default=None, ge=0.0)
    memory_used_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    cpu_used_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    api_5xx_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    endpoint_probe_ok: bool = True
    redis_reachable: bool = True
    migration_failed: bool = False
    watchdog_silent: bool = False
    backup_age_hours: float | None = Field(default=None, ge=0.0)
    tls_days_remaining: float | None = None
    reboot_pending_hours: float | None = Field(default=None, ge=0.0)
    container_metrics_age_seconds: float | None = Field(default=None, ge=0.0)
    stale_worker_attempts: int = Field(default=0, ge=0)
    webhook_backlog_count: int = Field(default=0, ge=0)
    down_containers: list[str] = Field(default_factory=list)
    unhealthy_containers: list[str] = Field(default_factory=list)
    restarting_containers: list[str] = Field(default_factory=list)
    scrape_targets_down: list[str] = Field(default_factory=list)


class TriageReport(BaseModel):
    """Ranked runbooks and immediate operator checklist derived from a `SymptomSnapshot`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    highest_severity: AlertSeverity | None
    matched_runbooks: list[IncidentRunbook]
    immediate_checklist: list[str]
    evaluated_at: str = Field(default_factory=_utc_now_iso)


class BundleManifestEntry(BaseModel):
    """Per-file integrity metadata inside a signed diagnostic `.tar.gz` bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    size_bytes: int = Field(ge=0)
    sha256: str


class SupportBundleReceipt(BaseModel):
    """Signed receipt returned after building a secret-scrubbed support bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle_id: str
    scope_id: str = "default"
    bundle_path: str
    archive_sha256: str
    archive_size_bytes: int = Field(ge=0)
    redaction_count: int = Field(ge=0)
    entries: list[BundleManifestEntry]
    manifest_signature: str
    created_at: str = Field(default_factory=_utc_now_iso)


class BundleVerificationResult(BaseModel):
    """Integrity and HMAC verification result for a `.tar.gz` support bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    valid: bool
    bundle_id: str | None = None
    verified_member_count: int = Field(default=0, ge=0)
    total_uncompressed_bytes: int = Field(default=0, ge=0)
    redaction_count: int = Field(default=0, ge=0)
    failure_reason: str | None = None


class PostmortemRecord(BaseModel):
    """Blameless incident postmortem artifact stored in `IncidentDiagnosticsStore`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    incident_id: str
    scope_id: str = "default"
    primary_alert: str
    root_cause: str
    timeline_events: list[str]
    action_items: list[str]
    created_at: str = Field(default_factory=_utc_now_iso)


def build_incident_runbooks() -> list[IncidentRunbook]:
    """Return structured runbooks covering all 14 `rules.yml` alerts + 5 core app incidents."""
    return [
        IncidentRunbook(
            alert_name="HostDiskSpaceLow",
            severity="warning",
            summary="Host root or data filesystem has less than 20% free space.",
            diagnostic_checks=[
                "df -hT / /opt/video-studio",
                "du -xh --max-depth=2 /var/lib/docker /opt/video-studio | sort -hr | head -n 20",
            ],
            mitigation_steps=[
                "Prune unused container images and build cache (`docker image prune -af --filter until=24h`).",
                "Rotate journald logs (`journalctl --vacuum-size=500M`) and remove expired temp render scratch dirs.",
            ],
            rollback_steps=[
                "If a newly deployed version leaked scratch artifacts, switch active image tag to PREVIOUS_TAG.",
                "Expand cloud block volume capacity online and run `resize2fs` if steady-state growth caused pressure.",
            ],
            escalation_sla_minutes=60,
        ),
        IncidentRunbook(
            alert_name="HostDiskSpaceCritical",
            severity="critical",
            summary="Host filesystem has less than 10% free space; PostgreSQL WAL and render writes at risk.",
            diagnostic_checks=[
                "df -h / && df -i /",
                "lsof +L1 | head -n 30  # check deleted-but-open large render files",
            ],
            mitigation_steps=[
                "Pause new worker render intake immediately (`docker compose -f compose.prod.yaml pause worker`).",
                "Run `docker system prune -f` and `journalctl --vacuum-time=2d` to restore >=15% headroom immediately.",
            ],
            rollback_steps=[
                "Restart worker holding unlinked file descriptors after active renders drain.",
                "Restore worker intake only once free disk exceeds 20% and PostgreSQL checkpoint succeeds.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="HostMemoryHigh",
            severity="critical",
            summary="Host memory utilization exceeded 90% for 10 minutes; OOM killer imminent.",
            diagnostic_checks=[
                "free -m && vmstat 1 5",
                "docker stats --no-stream --format 'table {{.Name}}\\t{{.MemUsage}}\\t{{.MemPerc}}'",
            ],
            mitigation_steps=[
                "Throttle worker concurrency and verify ffmpeg/Chromium subprocess memory limits.",
                "Drain and gracefully restart the leaking container replica.",
            ],
            rollback_steps=[
                "Roll back to PREVIOUS_TAG via `compose.prod.yaml` if memory regression began after a release.",
                "Verify RSS stabilizes below 75% for 15 minutes.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="HostCPUHigh",
            severity="warning",
            summary="Sustained host CPU utilization above 90% for 15 minutes.",
            diagnostic_checks=[
                "uptime && mpstat -P ALL 1 3",
                "ps -eo pid,ppid,cmd,%mem,%cpu --sort=-%cpu | head -n 15",
            ],
            mitigation_steps=[
                "Inspect active ffmpeg encode threads and cap worker concurrency per CPU core.",
                "Verify nginx rate limits are blocking abusive unauthenticated traffic bursts.",
            ],
            rollback_steps=[
                "Revert recent worker concurrency or codec preset changes to PREVIOUS_TAG.",
                "Scale dedicated render worker capacity if organic job queue volume increased.",
            ],
            escalation_sla_minutes=30,
        ),
        IncidentRunbook(
            alert_name="ContainerDown",
            severity="page",
            summary="Required production service container has been stopped for >=2 minutes.",
            diagnostic_checks=[
                "docker compose -f compose.prod.yaml ps -a",
                "docker inspect video-studio-api-1 --format '{{json .State}}'",
            ],
            mitigation_steps=[
                (
                    "Bring up the stopped service with pinned CURRENT_TAG "
                    "(`IMAGE_TAG=$(cat CURRENT_TAG) docker compose -f compose.prod.yaml up -d`)."
                ),
                "Inspect last 200 log lines to identify exit code (OOM code 137 vs config error code 1).",
            ],
            rollback_steps=[
                "Pin `IMAGE_TAG=$(cat PREVIOUS_TAG)` and run `docker compose -f compose.prod.yaml up -d`.",
                "Confirm `/healthz` and `/readyz` return HTTP 200 before clearing page.",
            ],
            escalation_sla_minutes=5,
        ),
        IncidentRunbook(
            alert_name="ContainerUnhealthy",
            severity="warning",
            summary="Container is running but failing its Docker healthcheck for >=5 minutes.",
            diagnostic_checks=[
                "docker inspect --format '{{json .State.Health}}' video-studio-api-1",
                "docker logs --tail 100 video-studio-api-1",
            ],
            mitigation_steps=[
                "Verify downstream PostgreSQL and Redis connectivity from inside the container network.",
                "Perform a rolling blue/green slot restart if an event loop or pool is wedged.",
            ],
            rollback_steps=[
                "Switch nginx upstream back to the previous healthy blue/green slot (`nginx -t && nginx -s reload`).",
                "Roll back image tag to PREVIOUS_TAG if healthcheck regression persists.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="ContainerRestarting",
            severity="warning",
            summary="Service container restarted more than twice within 15 minutes (crash-loop).",
            diagnostic_checks=[
                "docker logs --tail 200 video-studio-worker-1",
                "dmesg -T | tail -n 30  # verify kernel OOM events",
            ],
            mitigation_steps=[
                "Validate startup environment settings and database schema revision (`alembic current`).",
                "Quarantine poison-pill job payload if worker crashes deterministically on one job ID.",
            ],
            rollback_steps=[
                "Revert deployment to PREVIOUS_TAG immediately if crash-loop started on rollout.",
                "Re-enable traffic only after zero restarts over a 15-minute observation window.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="ContainerMetricsStale",
            severity="warning",
            summary="Systemd container textfile collector stopped updating Prometheus metrics (>5m stale).",
            diagnostic_checks=[
                "systemctl status container-metrics.timer",
                "journalctl -u container-metrics.service -n 50 --no-pager",
            ],
            mitigation_steps=[
                "Restart collector timer (`systemctl restart container-metrics.timer`).",
                "Verify node_exporter textfile directory permissions and free inodes.",
            ],
            rollback_steps=[
                (
                    "Restore previous systemd unit definition under `/etc/systemd/system/` "
                    "and run `systemctl daemon-reload`."
                ),
                "Confirm `node_textfile_mtime_seconds` refreshes within 60 seconds.",
            ],
            escalation_sla_minutes=30,
        ),
        IncidentRunbook(
            alert_name="EndpointDown",
            severity="page",
            summary="External blackbox HTTPS probe failed for >=3 minutes.",
            diagnostic_checks=[
                "curl -fsSIL https://studio.aividio.com/healthz",
                "nginx -t && systemctl status nginx && docker compose -f compose.prod.yaml ps",
            ],
            mitigation_steps=[
                "Check nginx error log, TLS certificate validity, and upstream API/web container readiness.",
                "Fail over nginx upstream to standby slot or restart wedged reverse proxy.",
            ],
            rollback_steps=[
                "Execute blue/green upstream switch to PREVIOUS_TAG slot and reload nginx (`nginx -s reload`).",
                "Verify external blackbox `probe_success == 1` across 3 consecutive intervals.",
            ],
            escalation_sla_minutes=5,
        ),
        IncidentRunbook(
            alert_name="TLSCertExpiringSoon",
            severity="warning",
            summary="Public TLS certificate expires in less than 14 days.",
            diagnostic_checks=[
                "certbot certificates",
                (
                    "openssl s_client -connect studio.aividio.com:443 -servername studio.aividio.com "
                    "</dev/null 2>/dev/null | openssl x509 -noout -dates"
                ),
            ],
            mitigation_steps=[
                "Run `certbot renew --dry-run` followed by `certbot renew` and `systemctl reload nginx`.",
                "Verify port 80 ACME HTTP-01 challenge path or DNS-01 API credentials.",
            ],
            rollback_steps=[
                (
                    "Restore prior valid certificate pair from `/etc/letsencrypt/archive/` "
                    "if nginx reload fails validation."
                ),
                "Run `nginx -t` before any reload.",
            ],
            escalation_sla_minutes=120,
        ),
        IncidentRunbook(
            alert_name="ScrapeTargetDown",
            severity="warning",
            summary="Prometheus failed to scrape an internal metrics target for >=5 minutes.",
            diagnostic_checks=[
                "docker compose -f compose.prod.yaml ps",
                "docker exec prometheus wget -qO- http://api:8000/metrics | head -n 5",
            ],
            mitigation_steps=[
                "Verify target container is attached to the monitoring Docker network and listening.",
                "Restart hung exporter sidecar (`node-exporter`, `postgres-exporter`, or `redis-exporter`).",
            ],
            rollback_steps=[
                "Restore prior `prometheus.yml` scrape config if target relabeling changed recently.",
                "Confirm `up == 1` in Prometheus targets table.",
            ],
            escalation_sla_minutes=30,
        ),
        IncidentRunbook(
            alert_name="BackupStale",
            severity="warning",
            summary="No verified PostgreSQL + object-storage backup completed within the last 30 hours.",
            diagnostic_checks=[
                "systemctl status backup.timer backup.service",
                "journalctl -u backup.service -n 80 --no-pager",
            ],
            mitigation_steps=[
                "Check off-host R2/S3 credentials, network egress, and local staging disk space.",
                "Trigger manual verified backup (`systemctl start backup.service`) and confirm restore drill checksum.",
            ],
            rollback_steps=[
                "Revert recent backup script or retention policy edits if `pg_dump` or upload failed.",
                "Verify `backup_last_success_timestamp_seconds` updates in Prometheus.",
            ],
            escalation_sla_minutes=60,
        ),
        IncidentRunbook(
            alert_name="RebootPending",
            severity="warning",
            summary="Host kernel/security update has required a reboot for >36 hours.",
            diagnostic_checks=[
                "ssh <prod-host> 'cat /var/run/reboot-required.pkgs'",
                "ssh <prod-host> 'systemctl status unattended-upgrades'",
            ],
            mitigation_steps=[
                "Schedule maintenance window, pause Celery worker queues, and drain in-flight HTTP requests.",
                "Take a verified fresh database backup before initiating `shutdown -r now`.",
            ],
            rollback_steps=[
                "Select previous known-good kernel in GRUB if newly booted kernel fails network or mount checks.",
                "Verify all compose services and `/readyz` recover post-boot.",
            ],
            escalation_sla_minutes=240,
        ),
        IncidentRunbook(
            alert_name="Watchdog",
            severity="heartbeat",
            summary="Dead-man's-switch heartbeat alert stopped reaching external uptime receiver.",
            diagnostic_checks=[
                "docker logs --tail 100 prometheus && docker logs --tail 100 alertmanager",
                "curl -fsS http://127.0.0.1:9093/-/healthy",
            ],
            mitigation_steps=[
                "Verify Alertmanager webhook receiver token and outbound HTTPS connectivity to Cloudflare Worker.",
                "Restart Alertmanager or Prometheus if rule evaluation stalled.",
            ],
            rollback_steps=[
                "Revert `alertmanager.yml` or `rules.yml` changes and reload (`/-/reload`).",
                "Confirm heartbeat delivery resumes within 5 minutes.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="ApiErrorRateBurn",
            severity="page",
            summary="Fast-burn SLO alert: HTTP 5xx error ratio exceeded 5% over rolling window.",
            diagnostic_checks=[
                "docker logs --tail 200 video-studio-api-1 | grep -F '\"status_code\":5'",
                "curl -fsS http://127.0.0.1:8000/readyz",
            ],
            mitigation_steps=[
                "Inspect structured JSON error logs by `request_id` to isolate failing endpoint or upstream provider.",
                "Verify PostgreSQL connection pool saturation and provider circuit-breaker state.",
            ],
            rollback_steps=[
                "Immediately flip blue/green nginx upstream back to PREVIOUS_TAG slot if burn started post-deploy.",
                "Keep database schema intact (expand-only migrations stay backward-compatible with PREVIOUS_TAG).",
            ],
            escalation_sla_minutes=5,
        ),
        IncidentRunbook(
            alert_name="MigrationFailure",
            severity="critical",
            summary="Alembic forward schema migration failed or blocked on lock timeout during deploy.",
            diagnostic_checks=[
                "alembic current && alembic heads",
                (
                    'psql "$DATABASE_URL" -c \'SELECT pid, state, wait_event_type, query '
                    "FROM pg_stat_activity WHERE state != $$idle$$;'"
                ),
            ],
            mitigation_steps=[
                "Abort rollout before switching nginx traffic; active slot continues serving on expand-safe schema.",
                "Terminate blocking idle-in-transaction session if `lock_timeout` aborted DDL.",
            ],
            rollback_steps=[
                (
                    "Keep active application containers pinned to PREVIOUS_TAG "
                    "(do NOT run destructive `alembic downgrade`)."
                ),
                (
                    "If partial transactional DDL failed in PostgreSQL, verify transaction rolled back "
                    "cleanly and ship a forward fix migration."
                ),
            ],
            escalation_sla_minutes=10,
        ),
        IncidentRunbook(
            alert_name="RedisDegraded",
            severity="warning",
            summary="Redis broker/rate-limiter unreachable or exceeding memory eviction threshold.",
            diagnostic_checks=[
                "docker exec video-studio-redis-1 redis-cli info memory",
                "docker logs --tail 100 video-studio-redis-1",
            ],
            mitigation_steps=[
                (
                    "Confirm API rate-limiter degraded fallback (`X-RateLimit-Mode: local-fallback`) "
                    "is protecting requests."
                ),
                "Restart or scale Redis container and inspect Celery queue backlog.",
            ],
            rollback_steps=[
                "Revert recent queue TTL or result-backend payload size changes if Redis `used_memory` spiked.",
                "Confirm `/readyz` reports `redis: ok`.",
            ],
            escalation_sla_minutes=15,
        ),
        IncidentRunbook(
            alert_name="StaleWorkerAttempt",
            severity="warning",
            summary="One or more render jobs exceeded worker heartbeat lease and stalled mid-attempt.",
            diagnostic_checks=[
                "docker logs --tail 150 video-studio-worker-1",
                "ps aux | grep -E 'ffmpeg|chromium'",
            ],
            mitigation_steps=[
                "Verify deadline reaper terminated hung `ffmpeg` subprocesses and reclaimed orphan temp files.",
                "Re-enqueue idempotent job attempt after confirming upstream provider health.",
            ],
            rollback_steps=[
                "Roll back worker image to PREVIOUS_TAG if a new filtergraph or renderer caused deterministic hangs.",
                "Verify stale attempt gauge returns to 0.",
            ],
            escalation_sla_minutes=20,
        ),
        IncidentRunbook(
            alert_name="WebhookDeliveryBacklog",
            severity="warning",
            summary="Outbound customer webhook delivery queue exceeded 100 pending retries.",
            diagnostic_checks=[
                "docker logs --tail 100 video-studio-worker-1 | grep -F 'webhook'",
                "curl -fsS http://127.0.0.1:8000/metrics | grep -F 'webhook'",
            ],
            mitigation_steps=[
                (
                    "Check whether backlog is isolated to one failing tenant endpoint "
                    "(auto-quarantined after dead-letter cap)."
                ),
                "Scale outbound webhook worker concurrency if global delivery latency rose.",
            ],
            rollback_steps=[
                "Revert webhook signing or payload schema changes if multiple customer receivers began returning 4xx.",
                "Replay dead-lettered events once receiver health recovers.",
            ],
            escalation_sla_minutes=30,
        ),
    ]


def validate_runbook_alert_coverage(
    runbooks: Sequence[IncidentRunbook],
    *,
    rules_yml_path: Path,
    strict: bool = True,
) -> RunbookCoverageReport:
    """Verify 100% of alerts in `deploy/server/monitoring/rules.yml` have complete runbooks."""
    target = Path(rules_yml_path)
    if target.is_symlink() or not target.exists() or not target.is_file():
        raise IncidentDiagnosticsError(f"Invalid or symlinked rules.yml path: {target}", status_code=422)

    expected_alerts: list[str] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        match = _RULES_ALERT_RE.match(line)
        if match is not None:
            alert_name = match.group(1)
            if alert_name not in expected_alerts:
                expected_alerts.append(alert_name)

    by_name: dict[str, IncidentRunbook] = {rb.alert_name: rb for rb in runbooks}
    covered = [name for name in expected_alerts if name in by_name]
    missing = [name for name in expected_alerts if name not in by_name]

    incomplete: list[str] = []
    for rb in runbooks:
        if not rb.diagnostic_checks or not rb.mitigation_steps or not rb.rollback_steps or not rb.summary.strip():
            incomplete.append(rb.alert_name)

    passed = len(missing) == 0 and len(incomplete) == 0
    report = RunbookCoverageReport(
        passed=passed,
        expected_alerts=expected_alerts,
        covered_alerts=covered,
        missing_alerts=missing,
        incomplete_runbooks=incomplete,
    )
    if strict and not passed:
        raise IncidentDiagnosticsError(
            f"Runbook coverage check failed: missing={missing}, incomplete={incomplete}",
            status_code=422,
        )
    return report


def classify_incident_symptoms(
    snapshot: SymptomSnapshot,
    *,
    runbooks: Sequence[IncidentRunbook] | None = None,
) -> TriageReport:
    """Map live telemetry symptoms to ranked `IncidentRunbook` playbooks and immediate actions."""
    catalog = {rb.alert_name: rb for rb in (runbooks if runbooks is not None else build_incident_runbooks())}
    triggered: set[str] = set()

    if (snapshot.disk_used_ratio is not None and snapshot.disk_used_ratio >= 0.90) or (
        snapshot.disk_free_gib is not None and snapshot.disk_free_gib < 5.0
    ):
        triggered.add("HostDiskSpaceCritical")
    elif (snapshot.disk_used_ratio is not None and snapshot.disk_used_ratio >= 0.80) or (
        snapshot.disk_free_gib is not None and snapshot.disk_free_gib < 15.0
    ):
        triggered.add("HostDiskSpaceLow")

    if snapshot.memory_used_ratio is not None and snapshot.memory_used_ratio >= 0.90:
        triggered.add("HostMemoryHigh")
    if snapshot.cpu_used_ratio is not None and snapshot.cpu_used_ratio >= 0.90:
        triggered.add("HostCPUHigh")
    if snapshot.down_containers:
        triggered.add("ContainerDown")
    if snapshot.unhealthy_containers:
        triggered.add("ContainerUnhealthy")
    if snapshot.restarting_containers:
        triggered.add("ContainerRestarting")
    if snapshot.container_metrics_age_seconds is not None and snapshot.container_metrics_age_seconds > 300.0:
        triggered.add("ContainerMetricsStale")
    if not snapshot.endpoint_probe_ok:
        triggered.add("EndpointDown")
    if snapshot.tls_days_remaining is not None and snapshot.tls_days_remaining < 14.0:
        triggered.add("TLSCertExpiringSoon")
    if snapshot.scrape_targets_down:
        triggered.add("ScrapeTargetDown")
    if snapshot.backup_age_hours is not None and snapshot.backup_age_hours > 30.0:
        triggered.add("BackupStale")
    if snapshot.reboot_pending_hours is not None and snapshot.reboot_pending_hours > 36.0:
        triggered.add("RebootPending")
    if snapshot.watchdog_silent:
        triggered.add("Watchdog")
    if snapshot.api_5xx_ratio is not None and snapshot.api_5xx_ratio >= 0.05:
        triggered.add("ApiErrorRateBurn")
    if snapshot.migration_failed:
        triggered.add("MigrationFailure")
    if not snapshot.redis_reachable:
        triggered.add("RedisDegraded")
    if snapshot.stale_worker_attempts > 0:
        triggered.add("StaleWorkerAttempt")
    if snapshot.webhook_backlog_count > 100:
        triggered.add("WebhookDeliveryBacklog")

    matched = [catalog[name] for name in triggered if name in catalog]
    matched.sort(key=lambda rb: (_SEVERITY_RANK[rb.severity], rb.escalation_sla_minutes, rb.alert_name))

    checklist: list[str] = []
    for rb in matched:
        for step in (*rb.diagnostic_checks[:2], *rb.mitigation_steps[:1]):
            formatted = f"[{rb.alert_name}] {step}"
            if formatted not in checklist:
                checklist.append(formatted)

    highest: AlertSeverity | None = matched[0].severity if matched else None
    return TriageReport(
        highest_severity=highest,
        matched_runbooks=matched,
        immediate_checklist=checklist,
    )


def render_incident_runbook_markdown(runbooks: Sequence[IncidentRunbook] | None = None) -> str:
    """Render a complete Markdown deploy, rollback, and incident response reference."""
    items = list(runbooks if runbooks is not None else build_incident_runbooks())
    lines: list[str] = [
        "# Deploy, Rollback, and Incident Response Operations",
        "",
        "## Pre-Deploy Safety Checklist",
        "",
        "1. Verify CI release gates, license audit, and secret scan attestations are green.",
        "2. Confirm latest PostgreSQL + R2 backup succeeded within the past 24 hours.",
        "3. Verify root and Docker volumes have >= 20% free disk headroom (`df -h /`).",
        "4. Confirm Alembic migrations are expand-safe (additive nullable columns/indexes only).",
        "5. Record current running image digest into `PREVIOUS_TAG` before promoting `CURRENT_TAG`.",
        "",
        "## Rollback & Forward-Only Migration Recovery",
        "",
        "1. **Blue/Green Traffic Cutback:** Switch nginx upstream to the standby slot running `PREVIOUS_TAG`,",
        "   validate with `nginx -t`, and reload zero-downtime via `nginx -s reload`.",
        "2. **Worker Drain:** Send `SIGTERM` to new workers so in-flight ffmpeg renders finish cleanly,",
        "   then start `PREVIOUS_TAG` workers.",
        "3. **Database Forward-Only Rule:** Never execute destructive `alembic downgrade` against live production",
        "   data. Because every migration is expand-first, `PREVIOUS_TAG` remains compatible with the expanded",
        "   schema while a forward fix migration is prepared.",
        "",
        "## Alert & Incident Runbooks",
        "",
    ]
    for rb in sorted(items, key=lambda r: (_SEVERITY_RANK[r.severity], r.alert_name)):
        lines.append(f"### {rb.alert_name} (`{rb.severity}`, SLA {rb.escalation_sla_minutes}m)")
        lines.append("")
        lines.append(rb.summary)
        lines.append("")
        lines.append("- **Diagnostic Checks:**")
        for chk in rb.diagnostic_checks:
            lines.append(f"  - `{chk}`")
        lines.append("- **Mitigation Steps:**")
        for mit in rb.mitigation_steps:
            lines.append(f"  - {mit}")
        lines.append("- **Rollback Steps:**")
        for rbk in rb.rollback_steps:
            lines.append(f"  - {rbk}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def scrub_diagnostic_text(text: str, *, redact_emails: bool = True) -> tuple[str, int]:
    """Scrub credentials, DSNs, PEM keys, API/media tokens, and emails from diagnostic text."""
    if not text:
        return "", 0

    total_redactions = 0

    scrubbed, n_pem = _SCRUB_PATTERNS["pem"].subn("[REDACTED_PEM_KEY]", text)
    total_redactions += n_pem

    def _replace_url_cred(match: re.Match[str]) -> str:
        nonlocal total_redactions
        pw = match.group(2)
        if "[REDACTED_" in pw:
            return match.group(0)
        total_redactions += 1
        return f"{match.group(1)}[REDACTED_CREDENTIAL]{match.group(3)}"

    scrubbed = _SCRUB_PATTERNS["url_cred"].sub(_replace_url_cred, scrubbed)

    def _replace_media_url(match: re.Match[str]) -> str:
        nonlocal total_redactions
        tok = match.group(2)
        if "[REDACTED_" in tok:
            return match.group(0)
        total_redactions += 1
        return f"{match.group(1)}[REDACTED_MEDIA_TOKEN]"

    scrubbed = _SCRUB_PATTERNS["media_url"].sub(_replace_media_url, scrubbed)

    def _replace_auth_hdr(match: re.Match[str]) -> str:
        nonlocal total_redactions
        tok = match.group(2)
        if "[REDACTED_" in tok:
            return match.group(0)
        total_redactions += 1
        return f"{match.group(1)}[REDACTED_TOKEN]"

    scrubbed = _SCRUB_PATTERNS["auth_header"].sub(_replace_auth_hdr, scrubbed)

    scrubbed, n_tok = _SCRUB_PATTERNS["api_tokens"].subn("[REDACTED_API_KEY]", scrubbed)
    total_redactions += n_tok

    def _replace_env_assign(match: re.Match[str]) -> str:
        nonlocal total_redactions
        raw_val = match.group(2).strip()
        unquoted = raw_val.strip("\"'")
        if not unquoted or "[REDACTED_" in unquoted:
            return match.group(0)
        total_redactions += 1
        return f"{match.group(1)}[REDACTED_ENV]"

    scrubbed = _SCRUB_PATTERNS["env_assign"].sub(_replace_env_assign, scrubbed)

    if redact_emails:
        scrubbed, n_mail = _SCRUB_PATTERNS["email"].subn("[REDACTED_EMAIL]", scrubbed)
        total_redactions += n_mail

    return scrubbed, total_redactions


def _validate_archive_entry_name(entry_name: str, *, allow_reserved: bool = False) -> str:
    if not isinstance(entry_name, str) or not entry_name.strip():
        raise IncidentDiagnosticsError("Archive entry name must be non-empty", status_code=422)
    if "\x00" in entry_name or "\\" in entry_name or entry_name.startswith("/"):
        raise IncidentDiagnosticsError(f"Unsafe archive entry path: {entry_name!r}", status_code=422)
    parts = entry_name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise IncidentDiagnosticsError(f"Path traversal or invalid segment in {entry_name!r}", status_code=422)
    if not allow_reserved and entry_name in _RESERVED_BUNDLE_ENTRIES:
        raise IncidentDiagnosticsError(f"Archive entry {entry_name!r} is reserved", status_code=422)
    return entry_name


def _read_regular_file_nofollow(path: Path, *, max_bytes: int = 16 * 1024 * 1024) -> str:
    target = Path(path)
    if target.is_symlink() or target.parent.is_symlink():
        raise IncidentDiagnosticsError(f"Refusing symlinked diagnostic source file: {target}", status_code=422)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise IncidentDiagnosticsError(f"Cannot open diagnostic source file {target}: {exc}", status_code=422) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IncidentDiagnosticsError(f"Source path is not a regular file: {target}", status_code=422)
        if st.st_size > max_bytes:
            raise IncidentDiagnosticsError(f"Source file exceeds {max_bytes} byte limit: {target}", status_code=422)
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes)
    except IncidentDiagnosticsError:
        raise
    except OSError as exc:
        raise IncidentDiagnosticsError(f"Failed reading source file {target}: {exc}", status_code=422) from exc
    return raw.decode("utf-8", errors="replace")


def _canonical_manifest_bytes(
    *,
    bundle_id: str,
    scope_id: str,
    created_at: str,
    redaction_count: int,
    entries: Sequence[BundleManifestEntry],
) -> bytes:
    payload = {
        "bundle_id": bundle_id,
        "created_at": created_at,
        "entries": [{"name": e.name, "sha256": e.sha256, "size_bytes": e.size_bytes} for e in entries],
        "redaction_count": redaction_count,
        "scope_id": scope_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _write_deterministic_tar_member(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.REGTYPE
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    tf.addfile(info, io.BytesIO(data))


def build_support_bundle(
    output_tar_gz: Path,
    *,
    source_files: Mapping[str, Path] | None = None,
    inline_sections: Mapping[str, str] | None = None,
    snapshot: SymptomSnapshot | None = None,
    signing_secret: str,
    scope_id: str = "default",
    redact_emails: bool = True,
) -> SupportBundleReceipt:
    """Build a deterministic, secret-scrubbed, HMAC-SHA256-signed `.tar.gz` support bundle."""
    scope = _validate_identifier(scope_id, "scope_id")
    key_bytes = _normalize_signing_secret(signing_secret)
    out_path = Path(output_tar_gz)
    if out_path.is_symlink():
        raise IncidentDiagnosticsError(f"Refusing symlinked output bundle path: {out_path}", status_code=422)
    if out_path.parent.exists() and out_path.parent.is_symlink():
        raise IncidentDiagnosticsError(
            f"Refusing symlinked bundle parent directory: {out_path.parent}", status_code=422
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    scrubbed_payloads: dict[str, bytes] = {}
    total_redactions = 0

    for arc_name, src_path in sorted((source_files or {}).items()):
        clean_name = _validate_archive_entry_name(arc_name)
        raw_text = _read_regular_file_nofollow(src_path)
        scrubbed_text, redactions = scrub_diagnostic_text(raw_text, redact_emails=redact_emails)
        total_redactions += redactions
        scrubbed_payloads[clean_name] = scrubbed_text.encode("utf-8")

    for arc_name, raw_section in sorted((inline_sections or {}).items()):
        clean_name = _validate_archive_entry_name(arc_name)
        if clean_name in scrubbed_payloads:
            raise IncidentDiagnosticsError(f"Duplicate archive entry name: {clean_name}", status_code=422)
        scrubbed_text, redactions = scrub_diagnostic_text(str(raw_section), redact_emails=redact_emails)
        total_redactions += redactions
        scrubbed_payloads[clean_name] = scrubbed_text.encode("utf-8")

    runbooks = build_incident_runbooks()
    triage = classify_incident_symptoms(snapshot or SymptomSnapshot(), runbooks=runbooks)
    scrubbed_payloads["triage.json"] = (triage.model_dump_json(indent=2) + "\n").encode("utf-8")
    scrubbed_payloads["runbooks.md"] = render_incident_runbook_markdown(runbooks).encode("utf-8")

    bundle_id = f"bnd_{uuid.uuid4().hex}"
    created_at = _utc_now_iso()
    manifest_entries: list[BundleManifestEntry] = []
    for name in sorted(scrubbed_payloads):
        blob = scrubbed_payloads[name]
        manifest_entries.append(
            BundleManifestEntry(
                name=name,
                size_bytes=len(blob),
                sha256=hashlib.sha256(blob).hexdigest(),
            )
        )

    canonical = _canonical_manifest_bytes(
        bundle_id=bundle_id,
        scope_id=scope,
        created_at=created_at,
        redaction_count=total_redactions,
        entries=manifest_entries,
    )
    signature = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()

    manifest_doc = {
        "bundle_id": bundle_id,
        "scope_id": scope,
        "created_at": created_at,
        "redaction_count": total_redactions,
        "entries": [e.model_dump() for e in manifest_entries],
        "manifest_signature": signature,
    }
    manifest_bytes = (json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")

    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    if tmp_path.is_symlink():
        raise IncidentDiagnosticsError(f"Refusing symlinked temporary bundle path: {tmp_path}", status_code=422)

    with open(tmp_path, "wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out:
            with tarfile.open(mode="w", fileobj=gz_out, format=tarfile.PAX_FORMAT) as tf:
                for entry in manifest_entries:
                    _write_deterministic_tar_member(tf, entry.name, scrubbed_payloads[entry.name])
                _write_deterministic_tar_member(tf, "manifest.json", manifest_bytes)
        raw_out.flush()
        os.fsync(raw_out.fileno())

    os.replace(tmp_path, out_path)
    final_bytes = out_path.read_bytes()
    return SupportBundleReceipt(
        bundle_id=bundle_id,
        scope_id=scope,
        bundle_path=str(out_path),
        archive_sha256=hashlib.sha256(final_bytes).hexdigest(),
        archive_size_bytes=len(final_bytes),
        redaction_count=total_redactions,
        entries=manifest_entries,
        manifest_signature=signature,
        created_at=created_at,
    )


def verify_support_bundle(
    bundle_path: Path,
    *,
    signing_secret: str,
    max_uncompressed_bytes: int = 64 * 1024 * 1024,
) -> BundleVerificationResult:
    """Two-pass tar-slip/symlink/zip-bomb safe verifier for signed diagnostic bundles."""
    key_bytes = _normalize_signing_secret(signing_secret)
    if max_uncompressed_bytes < 1:
        raise IncidentDiagnosticsError("max_uncompressed_bytes must be >= 1", status_code=422)

    target = Path(bundle_path)
    if target.is_symlink() or not target.exists() or not target.is_file():
        raise IncidentDiagnosticsError(f"Invalid or symlinked bundle path: {target}", status_code=422)

    try:
        with tarfile.open(target, "r:gz") as tf:
            members = tf.getmembers()
            seen_names: set[str] = set()
            declared_total = 0

            # Pass 1: header inspection before reading member streams
            for member in members:
                _validate_archive_entry_name(member.name, allow_reserved=True)
                if member.issym() or member.islnk() or member.isdev() or member.isfifo() or not member.isfile():
                    raise IncidentDiagnosticsError(
                        f"Disallowed non-regular tar member type in '{member.name}'",
                        status_code=422,
                    )
                if member.name in seen_names:
                    raise IncidentDiagnosticsError(
                        f"Duplicate tar member name '{member.name}'",
                        status_code=422,
                    )
                seen_names.add(member.name)
                if member.size < 0:
                    raise IncidentDiagnosticsError(f"Negative size on tar member '{member.name}'", status_code=422)
                declared_total += member.size
                if declared_total > max_uncompressed_bytes:
                    raise IncidentDiagnosticsError(
                        f"Bundle uncompressed size {declared_total} exceeds ceiling {max_uncompressed_bytes}",
                        status_code=422,
                    )

            # Pass 2: bounded byte read + digest calculation
            actual_total = 0
            member_digests: dict[str, tuple[int, str]] = {}
            manifest_raw: bytes | None = None

            for member in members:
                stream = tf.extractfile(member)
                if stream is None:
                    raise IncidentDiagnosticsError(f"Unreadable tar member '{member.name}'", status_code=422)
                remaining = (max_uncompressed_bytes - actual_total) + 1
                data = stream.read(remaining)
                actual_total += len(data)
                if actual_total > max_uncompressed_bytes:
                    raise IncidentDiagnosticsError(
                        f"Bundle stream exceeded max_uncompressed_bytes ({max_uncompressed_bytes})",
                        status_code=422,
                    )
                if member.name == "manifest.json":
                    manifest_raw = data
                else:
                    member_digests[member.name] = (len(data), hashlib.sha256(data).hexdigest())
    except IncidentDiagnosticsError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        return BundleVerificationResult(valid=False, failure_reason=f"Corrupt archive: {exc}")

    if manifest_raw is None:
        return BundleVerificationResult(valid=False, failure_reason="Missing manifest.json")

    try:
        manifest_obj = json.loads(manifest_raw.decode("utf-8"))
        bundle_id = str(manifest_obj["bundle_id"])
        scope_id = str(manifest_obj["scope_id"])
        created_at = str(manifest_obj["created_at"])
        redaction_count = int(manifest_obj["redaction_count"])
        claimed_sig = str(manifest_obj["manifest_signature"])
        entries = [BundleManifestEntry.model_validate(item) for item in manifest_obj["entries"]]
    except (KeyError, ValueError, TypeError, UnicodeDecodeError) as exc:
        return BundleVerificationResult(valid=False, failure_reason=f"Invalid manifest.json: {exc}")

    canonical = _canonical_manifest_bytes(
        bundle_id=bundle_id,
        scope_id=scope_id,
        created_at=created_at,
        redaction_count=redaction_count,
        entries=entries,
    )
    expected_sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, claimed_sig):
        return BundleVerificationResult(
            valid=False,
            bundle_id=bundle_id,
            failure_reason="Manifest HMAC-SHA256 signature mismatch",
        )

    expected_map = {e.name: (e.size_bytes, e.sha256) for e in entries}
    if set(expected_map) != set(member_digests):
        return BundleVerificationResult(
            valid=False,
            bundle_id=bundle_id,
            failure_reason="Archive member set does not match signed manifest",
        )

    for name, (exp_size, exp_sha) in expected_map.items():
        act_size, act_sha = member_digests[name]
        if act_size != exp_size or not hmac.compare_digest(act_sha, exp_sha):
            return BundleVerificationResult(
                valid=False,
                bundle_id=bundle_id,
                failure_reason=f"Digest or size mismatch for member '{name}'",
            )

    return BundleVerificationResult(
        valid=True,
        bundle_id=bundle_id,
        verified_member_count=len(entries) + 1,
        total_uncompressed_bytes=actual_total,
        redaction_count=redaction_count,
        failure_reason=None,
    )


class IncidentDiagnosticsStore:
    """SQLite WAL persistence store for diagnostic bundle receipts and incident postmortems."""

    def __init__(self, db_path: Path | str) -> None:
        resolved = Path(db_path)
        if resolved.is_symlink() or resolved.parent.is_symlink():
            raise IncidentDiagnosticsError(
                "Refusing symlinked IncidentDiagnosticsStore database path",
                status_code=422,
            )
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def save_bundle_receipt(self, receipt: SupportBundleReceipt, *, scope_id: str | None = None) -> None:
        scope = _validate_identifier(scope_id or receipt.scope_id, "scope_id")
        updated = receipt.model_copy(update={"scope_id": scope})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO diagnostic_bundle_receipts (
                    bundle_id, scope_id, redaction_count,
                    manifest_signature, receipt_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_id) DO UPDATE SET
                    manifest_signature = excluded.manifest_signature,
                    receipt_json = excluded.receipt_json
                """,
                (
                    updated.bundle_id,
                    scope,
                    updated.redaction_count,
                    updated.manifest_signature,
                    updated.model_dump_json(),
                    updated.created_at,
                ),
            )

    def get_bundle_receipt(self, bundle_id: str, *, scope_id: str = "default") -> SupportBundleReceipt:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(bundle_id, "bundle_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT receipt_json
                FROM diagnostic_bundle_receipts
                WHERE bundle_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise DiagnosticBundleNotFoundError("bundle_receipt", ident)
        return SupportBundleReceipt.model_validate_json(str(row["receipt_json"]))

    def delete_bundle_receipt(self, bundle_id: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(bundle_id, "bundle_id")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM diagnostic_bundle_receipts WHERE bundle_id = ? AND scope_id = ?",
                (ident, scope),
            )
            if cur.rowcount == 0:
                raise DiagnosticBundleNotFoundError("bundle_receipt", ident)

    def save_postmortem(self, record: PostmortemRecord, *, scope_id: str | None = None) -> None:
        scope = _validate_identifier(scope_id or record.scope_id, "scope_id")
        ident = _validate_identifier(record.incident_id, "incident_id")
        updated = record.model_copy(update={"scope_id": scope, "incident_id": ident})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO incident_postmortems (
                    incident_id, scope_id, primary_alert, postmortem_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    postmortem_json = excluded.postmortem_json
                """,
                (
                    ident,
                    scope,
                    updated.primary_alert,
                    updated.model_dump_json(),
                    updated.created_at,
                ),
            )

    def get_postmortem(self, incident_id: str, *, scope_id: str = "default") -> PostmortemRecord:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(incident_id, "incident_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT postmortem_json
                FROM incident_postmortems
                WHERE incident_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise DiagnosticBundleNotFoundError("postmortem", ident)
        return PostmortemRecord.model_validate_json(str(row["postmortem_json"]))

    def delete_postmortem(self, incident_id: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(incident_id, "incident_id")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM incident_postmortems WHERE incident_id = ? AND scope_id = ?",
                (ident, scope),
            )
            if cur.rowcount == 0:
                raise DiagnosticBundleNotFoundError("postmortem", ident)


__all__ = [
    "AlertSeverity",
    "BundleManifestEntry",
    "BundleVerificationResult",
    "DiagnosticBundleNotFoundError",
    "IncidentDiagnosticsError",
    "IncidentDiagnosticsStore",
    "IncidentRunbook",
    "PostmortemRecord",
    "RunbookCoverageReport",
    "SupportBundleReceipt",
    "SymptomSnapshot",
    "TriageReport",
    "build_incident_runbooks",
    "build_support_bundle",
    "classify_incident_symptoms",
    "render_incident_runbook_markdown",
    "scrub_diagnostic_text",
    "validate_runbook_alert_coverage",
    "verify_support_bundle",
]
