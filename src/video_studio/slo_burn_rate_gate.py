"""Google SRE multi-window multi-burn-rate SLO evaluator, Wilson guard, and rollout freeze gate.

Implements Lane A99 deliverables using Python 3.13 stdlib and Pydantic only:
1. ``evaluate_slo_burn_rate``: Evaluates critical FilmFusion tier-0 SLOs (``api_availability`` 99.9%,
   ``render_job_completion`` 99.0%, ``tts_p95_latency`` 99.5%, ``webhook_delivery`` 99.5%) across
   coupled Google SRE dual windows:
   - ``PAGE_FAST_BURN``: 1h AND 5m >= 14.4x burn (2% of 30d budget in 1h)
   - ``PAGE_SLOW_BURN``: 6h AND 30m >= 6.0x burn (5% of 30d budget in 6h)
   - ``TICKET_SUSTAINED_BURN``: 24h AND 2h >= 3.0x burn (10% of 30d budget in 24h) or 30d remaining < 10%
   - ``HEALTHY`` / ``INSUFFICIENT_VOLUME_OBSERVE`` otherwise.
2. ``compute_wilson_bad_rate_lower_bound``: Exact binomial Wilson score lower confidence bound
   (``z=1.96``) preventing low-traffic night-time false pages.
3. ``evaluate_release_gate_decision``: Blocks non-emergency deploys, canary ramps, and A/B experiments
   (``DEPLOY_FROZEN``) during tier-0 burn or exhausted budget while always permitting ``rollback`` /
   ``incident_hotfix`` or a validated time-boxed ``BreakGlassOverride`` (``ttl_seconds <= 3600``).
4. ``SloBurnRateStore`` & ``SloGateReceipt``: SQLite WAL persistence with idempotent minute-bucket
   upserts, ``409`` conflict detection, ``404`` cross-tenant isolation, ``O_NOFOLLOW``/symlink ``422``
   guards, secret-redacted representations, and HMAC-SHA256 tamper verification.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

_REDACTED_MARKER = "[REDACTED]"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

COMPLIANCE_WINDOW_30D_MINUTES: int = 30 * 24 * 60  # 43,200 minutes
MAX_BREAK_GLASS_TTL_S: int = 3600

SloEvaluationVerdict = Literal[
    "PAGE_FAST_BURN",
    "PAGE_SLOW_BURN",
    "TICKET_SUSTAINED_BURN",
    "INSUFFICIENT_VOLUME_OBSERVE",
    "HEALTHY",
]
ChangeKind = Literal[
    "feature_deploy",
    "canary_ramp",
    "ab_experiment",
    "config_tuning",
    "rollback",
    "incident_hotfix",
]
ReleaseGateVerdict = Literal[
    "DEPLOY_ALLOWED",
    "DEPLOY_ALLOWED_EMERGENCY_BYPASS",
    "DEPLOY_ALLOWED_BREAK_GLASS",
    "DEPLOY_FROZEN",
]

_DUAL_WINDOW_SPECS: tuple[
    tuple[Literal["fast_page_1h_5m", "slow_page_6h_30m", "sustained_ticket_24h_2h"], int, int, float],
    ...,
] = (
    ("fast_page_1h_5m", 60, 5, 14.4),
    ("slow_page_6h_30m", 360, 30, 6.0),
    ("sustained_ticket_24h_2h", 1440, 120, 3.0),
)

_SQL_CREATE_BUCKETS = """
CREATE TABLE IF NOT EXISTS sli_minute_buckets (
    tenant_id TEXT NOT NULL,
    slo_id TEXT NOT NULL,
    minute_epoch INTEGER NOT NULL,
    good_events INTEGER NOT NULL,
    bad_events INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, slo_id, minute_epoch)
)
"""

_SQL_CREATE_BREAK_GLASS = """
CREATE TABLE IF NOT EXISTS break_glass_audit_log (
    override_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    gate_eval_id TEXT NOT NULL,
    operator_id TEXT NOT NULL,
    incident_ticket_id TEXT NOT NULL,
    justification TEXT NOT NULL,
    issued_at_utc TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL,
    recorded_at_utc TEXT NOT NULL
)
"""

_SQL_CREATE_GATE_EVALS = """
CREATE TABLE IF NOT EXISTS slo_gate_evaluations (
    gate_eval_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    change_id TEXT NOT NULL,
    change_kind TEXT NOT NULL,
    gate_verdict TEXT NOT NULL,
    allowed INTEGER NOT NULL,
    blocking_slo_ids_json TEXT NOT NULL,
    applied_override_id TEXT,
    evaluations_json TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    evaluated_at_utc TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    hmac_sha256 TEXT NOT NULL,
    UNIQUE (tenant_id, idempotency_key)
)
"""

_SQL_SELECT_BUCKET = """
SELECT good_events, bad_events
FROM sli_minute_buckets
WHERE tenant_id = ? AND slo_id = ? AND minute_epoch = ?
"""

_SQL_INSERT_BUCKET = """
INSERT INTO sli_minute_buckets (tenant_id, slo_id, minute_epoch, good_events, bad_events)
VALUES (?, ?, ?, ?, ?)
"""

_SQL_SELECT_SERIES = """
SELECT minute_epoch, good_events, bad_events
FROM sli_minute_buckets
WHERE tenant_id = ? AND slo_id = ? AND minute_epoch <= ? AND minute_epoch > ?
ORDER BY minute_epoch ASC
"""

_SQL_SELECT_GATE_BY_IDEM = """
SELECT gate_eval_id, request_sha256
FROM slo_gate_evaluations
WHERE tenant_id = ? AND idempotency_key = ?
"""

_SQL_SELECT_EXISTING_GATE_ID = """
SELECT tenant_id
FROM slo_gate_evaluations
WHERE gate_eval_id = ?
"""

_SQL_INSERT_BREAK_GLASS = """
INSERT OR REPLACE INTO break_glass_audit_log (
    override_id,
    tenant_id,
    gate_eval_id,
    operator_id,
    incident_ticket_id,
    justification,
    issued_at_utc,
    ttl_seconds,
    recorded_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_INSERT_GATE_EVAL = """
INSERT INTO slo_gate_evaluations (
    gate_eval_id,
    tenant_id,
    idempotency_key,
    request_sha256,
    change_id,
    change_kind,
    gate_verdict,
    allowed,
    blocking_slo_ids_json,
    applied_override_id,
    evaluations_json,
    decision_json,
    evaluated_at_utc,
    payload_sha256,
    hmac_sha256
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SQL_SELECT_GATE_EVAL = """
SELECT
    gate_eval_id,
    tenant_id,
    change_id,
    change_kind,
    gate_verdict,
    allowed,
    blocking_slo_ids_json,
    applied_override_id,
    evaluations_json,
    decision_json,
    evaluated_at_utc,
    payload_sha256,
    hmac_sha256
FROM slo_gate_evaluations
WHERE tenant_id = ? AND gate_eval_id = ?
"""


class SloGateError(Exception):
    """Base error for SLO burn-rate evaluation and release freeze governance."""

    status_code: int = 400
    code: str = "slo_gate_error"

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class SloValidationError(SloGateError):
    """Raised on invalid SLO parameters, unordered buckets, tampered receipts, or unsafe paths (422)."""

    status_code: int = 422
    code: str = "slo_validation_error"


class SloBreakGlassForbiddenError(SloGateError):
    """Raised when an operator break-glass override is expired or not yet active (403)."""

    status_code: int = 403
    code: str = "slo_break_glass_forbidden"


class SloTelemetryConflictError(SloGateError):
    """Raised on conflicting bucket telemetry or mismatched idempotency replay (409)."""

    status_code: int = 409
    code: str = "slo_telemetry_conflict"


class SloTenantNotFoundError(SloGateError):
    """Raised when a gate evaluation does not exist for the requesting tenant (404)."""

    status_code: int = 404
    code: str = "slo_tenant_not_found"


class SloDefinition(BaseModel):
    """Service Level Objective definition and statistical volume guard parameters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slo_id: str
    display_name: str
    target_ratio: float
    tier: Literal["tier_0", "tier_1"] = "tier_0"
    compliance_window_minutes: int = COMPLIANCE_WINDOW_30D_MINUTES
    min_events_short_window: int = 20
    min_events_long_window: int = 100
    wilson_z: float = 1.96

    @model_validator(mode="after")
    def _validate_slo(self) -> SloDefinition:
        if not _SAFE_ID_RE.match(self.slo_id.strip()) or not self.display_name.strip():
            raise SloValidationError("Invalid slo_id or blank display_name.")
        if not math.isfinite(self.target_ratio) or not (0.5 < self.target_ratio < 1.0):
            raise SloValidationError("SLO target_ratio must be finite and strictly inside (0.5, 1.0).")
        if self.compliance_window_minutes < 1440:
            raise SloValidationError("compliance_window_minutes must be >= 1440 (24h).")
        if self.min_events_short_window < 1 or self.min_events_long_window < 1:
            raise SloValidationError("min_events_short_window and min_events_long_window must be >= 1.")
        if not math.isfinite(self.wilson_z) or self.wilson_z <= 0.0:
            raise SloValidationError("wilson_z must be finite and > 0.0.")
        return self

    @property
    def error_budget_fraction(self) -> float:
        return 1.0 - self.target_ratio


DEFAULT_FILMFUSION_SLOS: dict[str, SloDefinition] = {
    "api_availability": SloDefinition(
        slo_id="api_availability",
        display_name="FilmFusion Control-Plane API Availability",
        target_ratio=0.999,
        tier="tier_0",
    ),
    "render_job_completion": SloDefinition(
        slo_id="render_job_completion",
        display_name="Render Pipeline Job Completion Success",
        target_ratio=0.990,
        tier="tier_0",
    ),
    "tts_p95_latency": SloDefinition(
        slo_id="tts_p95_latency",
        display_name="TTS Synthesis p95 Latency Compliance",
        target_ratio=0.995,
        tier="tier_0",
    ),
    "webhook_delivery": SloDefinition(
        slo_id="webhook_delivery",
        display_name="Signed Webhook Delivery Success",
        target_ratio=0.995,
        tier="tier_0",
    ),
}


class MinuteSliBucket(BaseModel):
    """One-minute SLI event bucket accepting (good_events, bad_events) or (total_events, bad_events)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    minute_epoch: int
    good_events: int = 0
    bad_events: int = 0
    total_events: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_totals(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        raw = dict(data)
        bad = raw.get("bad_events", 0)
        tot = raw.get("total_events")
        good = raw.get("good_events")
        if isinstance(bad, float) and not math.isfinite(bad):
            raise SloValidationError("bad_events must be finite.")
        if isinstance(tot, float) and not math.isfinite(tot):
            raise SloValidationError("total_events must be finite.")
        if isinstance(good, float) and not math.isfinite(good):
            raise SloValidationError("good_events must be finite.")
        if tot is not None and good is None:
            if int(bad) > int(tot) or int(tot) < 0 or int(bad) < 0:
                raise SloValidationError("Invalid bucket counts: bad_events cannot exceed total_events.")
            raw["good_events"] = int(tot) - int(bad)
            raw["total_events"] = int(tot)
        elif good is not None:
            if int(good) < 0 or int(bad) < 0:
                raise SloValidationError("good_events and bad_events must be >= 0.")
            computed_tot = int(good) + int(bad)
            if tot is not None and int(tot) != computed_tot:
                raise SloValidationError("total_events must equal good_events + bad_events.")
            raw["total_events"] = computed_tot
        return raw

    @model_validator(mode="after")
    def _validate_bucket(self) -> MinuteSliBucket:
        if self.minute_epoch < 0:
            raise SloValidationError("minute_epoch must be >= 0.")
        if self.good_events < 0 or self.bad_events < 0:
            raise SloValidationError("Event counts must be >= 0.")
        expected_total = self.good_events + self.bad_events
        if self.total_events is not None and self.total_events != expected_total:
            raise SloValidationError("total_events must equal good_events + bad_events.")
        return self

    @property
    def count_total(self) -> int:
        return self.good_events + self.bad_events


class DualWindowMetrics(BaseModel):
    """Diagnostic burn-rate metrics across one coupled Google SRE (long, short) window pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier_name: Literal["fast_page_1h_5m", "slow_page_6h_30m", "sustained_ticket_24h_2h"]
    long_window_minutes: int
    short_window_minutes: int
    burn_threshold: float
    long_total_events: int
    long_bad_events: int
    long_raw_burn_rate: float
    long_wilson_burn_rate: float
    short_total_events: int
    short_bad_events: int
    short_raw_burn_rate: float
    short_wilson_burn_rate: float
    raw_breached: bool
    statistically_confirmed: bool


class SloBurnEvaluation(BaseModel):
    """Multi-window multi-burn-rate evaluation result for a single SLO."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slo_id: str
    target_ratio: float
    tier: Literal["tier_0", "tier_1"]
    evaluated_at_minute: int
    verdict: SloEvaluationVerdict
    remaining_budget_pct: float
    window_30d_total_events: int
    window_30d_bad_events: int
    windows: tuple[DualWindowMetrics, ...]


class BreakGlassOverride(BaseModel):
    """Time-boxed audited operator emergency override for frozen deployment gates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    override_id: str
    operator_id: str
    incident_ticket_id: str
    justification: str
    issued_at_utc: datetime
    ttl_seconds: int

    @model_validator(mode="after")
    def _validate_override(self) -> BreakGlassOverride:
        if not self.override_id.strip() or not self.operator_id.strip() or not self.incident_ticket_id.strip():
            raise SloValidationError("override_id, operator_id, and incident_ticket_id must be non-empty.")
        if len(self.justification.strip()) < 10:
            raise SloValidationError("Break-glass justification must be at least 10 non-whitespace characters.")
        if self.ttl_seconds < 1 or self.ttl_seconds > MAX_BREAK_GLASS_TTL_S:
            raise SloValidationError(f"Break-glass ttl_seconds must be between 1 and {MAX_BREAK_GLASS_TTL_S}s.")
        return self


class ReleaseGateDecision(BaseModel):
    """Release, canary, or A/B experiment admission decision against current SLO burn verdicts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    change_id: str
    change_kind: ChangeKind
    verdict: ReleaseGateVerdict
    allowed: bool
    blocking_slo_ids: tuple[str, ...]
    applied_override_id: str | None = None
    reason: str
    evaluated_at_utc: str


class SloGateReceipt(BaseModel):
    """Tamper-evident HMAC-SHA256 receipt over a persisted release gate decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate_eval_id: str
    tenant_id: str
    change_id: str
    change_kind: ChangeKind
    gate_verdict: ReleaseGateVerdict
    allowed: bool
    blocking_slo_ids: tuple[str, ...]
    applied_override_id: str | None = None
    evaluated_at_utc: str
    payload_sha256: str
    hmac_sha256: str


class PersistedSloGateRecord(BaseModel):
    """Hydrated release gate evaluation and verified HMAC receipt from SQLite WAL storage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate_eval_id: str
    tenant_id: str
    evaluations: tuple[SloBurnEvaluation, ...]
    decision: ReleaseGateDecision
    receipt: SloGateReceipt


def compute_wilson_bad_rate_lower_bound(
    *,
    bad_events: int,
    total_events: int,
    z: float = 1.96,
) -> float:
    """Compute exact binomial Wilson score lower confidence bound on bad_events / total_events."""
    if not math.isfinite(z) or z <= 0.0:
        raise SloValidationError("Wilson z-score must be finite and > 0.0.")
    if total_events < 0 or bad_events < 0 or bad_events > total_events:
        raise SloValidationError("Invalid event counts: require 0 <= bad_events <= total_events.")
    if total_events == 0 or bad_events == 0:
        return 0.0

    n = float(total_events)
    p_hat = bad_events / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p_hat + z2 / (2.0 * n)
    radicand = max(0.0, (p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n)
    margin = z * math.sqrt(radicand)
    lower = (center - margin) / denom
    return max(0.0, min(1.0, lower))


def _sum_window(
    buckets: Sequence[MinuteSliBucket],
    *,
    eval_minute: int,
    window_minutes: int,
) -> tuple[int, int, int]:
    lower_excl = eval_minute - window_minutes
    tot = 0
    bad = 0
    active_mins = 0
    for bkt in buckets:
        if lower_excl < bkt.minute_epoch <= eval_minute:
            tot += bkt.count_total
            bad += bkt.bad_events
            if bkt.count_total > 0:
                active_mins += 1
    return tot, bad, active_mins


def evaluate_slo_burn_rate(
    *,
    slo: SloDefinition,
    buckets: Sequence[MinuteSliBucket],
    evaluated_at_minute: int | None = None,
) -> SloBurnEvaluation:
    """Evaluate Google SRE multi-window multi-burn-rate SLO status with Wilson false-page protection."""
    for prev_b, next_b in zip(buckets, buckets[1:], strict=False):
        if next_b.minute_epoch <= prev_b.minute_epoch:
            raise SloValidationError(
                "MinuteSliBucket sequence must be strictly ascending "
                f"(got {prev_b.minute_epoch} -> {next_b.minute_epoch})."
            )

    if evaluated_at_minute is None:
        eval_min = buckets[-1].minute_epoch if buckets else 0
    else:
        if evaluated_at_minute < 0:
            raise SloValidationError("evaluated_at_minute must be >= 0.")
        if buckets and buckets[-1].minute_epoch > evaluated_at_minute:
            raise SloValidationError("Bucket minute_epoch cannot be in the future past evaluated_at_minute.")
        eval_min = evaluated_at_minute

    err_budget = slo.error_budget_fraction
    window_metrics: list[DualWindowMetrics] = []

    for tier_name, long_mins, short_mins, threshold in _DUAL_WINDOW_SPECS:
        long_tot, long_bad, _ = _sum_window(buckets, eval_minute=eval_min, window_minutes=long_mins)
        short_tot, short_bad, _ = _sum_window(buckets, eval_minute=eval_min, window_minutes=short_mins)

        long_raw_burn = ((long_bad / long_tot) / err_budget) if long_tot > 0 else 0.0
        short_raw_burn = ((short_bad / short_tot) / err_budget) if short_tot > 0 else 0.0

        long_wilson_lb = compute_wilson_bad_rate_lower_bound(
            bad_events=long_bad,
            total_events=long_tot,
            z=slo.wilson_z,
        )
        short_wilson_lb = compute_wilson_bad_rate_lower_bound(
            bad_events=short_bad,
            total_events=short_tot,
            z=slo.wilson_z,
        )
        long_wilson_burn = long_wilson_lb / err_budget
        short_wilson_burn = short_wilson_lb / err_budget

        raw_breached = (long_raw_burn >= threshold - 1e-9) and (short_raw_burn >= threshold - 1e-9)
        confirmed = (
            raw_breached
            and long_tot >= slo.min_events_long_window
            and short_tot >= slo.min_events_short_window
            and long_wilson_burn >= threshold - 1e-9
            and short_wilson_burn >= threshold - 1e-9
        )

        window_metrics.append(
            DualWindowMetrics(
                tier_name=tier_name,
                long_window_minutes=long_mins,
                short_window_minutes=short_mins,
                burn_threshold=threshold,
                long_total_events=long_tot,
                long_bad_events=long_bad,
                long_raw_burn_rate=round(long_raw_burn, 6),
                long_wilson_burn_rate=round(long_wilson_burn, 6),
                short_total_events=short_tot,
                short_bad_events=short_bad,
                short_raw_burn_rate=round(short_raw_burn, 6),
                short_wilson_burn_rate=round(short_wilson_burn, 6),
                raw_breached=raw_breached,
                statistically_confirmed=confirmed,
            )
        )

    tot_30d, bad_30d, active_mins_30d = _sum_window(
        buckets,
        eval_minute=eval_min,
        window_minutes=slo.compliance_window_minutes,
    )
    if tot_30d == 0 or bad_30d == 0:
        remaining_pct = 100.0
    else:
        observed_burn_30d = (bad_30d / tot_30d) / err_budget
        time_coverage = min(1.0, active_mins_30d / slo.compliance_window_minutes)
        consumed_fraction = observed_burn_30d * time_coverage
        remaining_pct = round(max(-100.0, min(100.0, 100.0 * (1.0 - consumed_fraction))), 4)

    fast_m, slow_m, ticket_m = window_metrics
    verdict: SloEvaluationVerdict
    if fast_m.statistically_confirmed:
        verdict = "PAGE_FAST_BURN"
    elif slow_m.statistically_confirmed:
        verdict = "PAGE_SLOW_BURN"
    elif fast_m.raw_breached or slow_m.raw_breached:
        verdict = "INSUFFICIENT_VOLUME_OBSERVE"
    elif ticket_m.statistically_confirmed or (tot_30d >= slo.min_events_long_window and remaining_pct < 10.0):
        verdict = "TICKET_SUSTAINED_BURN"
    elif ticket_m.raw_breached:
        verdict = "INSUFFICIENT_VOLUME_OBSERVE"
    else:
        verdict = "HEALTHY"

    return SloBurnEvaluation(
        slo_id=slo.slo_id,
        target_ratio=slo.target_ratio,
        tier=slo.tier,
        evaluated_at_minute=eval_min,
        verdict=verdict,
        remaining_budget_pct=remaining_pct,
        window_30d_total_events=tot_30d,
        window_30d_bad_events=bad_30d,
        windows=tuple(window_metrics),
    )


def evaluate_release_gate_decision(
    *,
    change_id: str,
    change_kind: ChangeKind,
    evaluations: Sequence[SloBurnEvaluation],
    now_utc: datetime | None = None,
    break_glass_override: BreakGlassOverride | None = None,
) -> ReleaseGateDecision:
    """Evaluate deployment/experiment admission freeze gate with rollback bypass and break-glass audit."""
    if not change_id.strip():
        raise SloValidationError("change_id must not be empty.")

    eval_dt = (now_utc or datetime.now(UTC)).astimezone(UTC)
    eval_iso = eval_dt.isoformat().replace("+00:00", "Z")

    if break_glass_override is not None:
        issued_dt = break_glass_override.issued_at_utc.astimezone(UTC)
        age_s = (eval_dt - issued_dt).total_seconds()
        if age_s < -1.0 or age_s > break_glass_override.ttl_seconds:
            raise SloBreakGlassForbiddenError(
                f"Break-glass override '{break_glass_override.override_id}' is expired or outside valid TTL window."
            )

    blocking_ids = sorted(
        {
            ev.slo_id
            for ev in evaluations
            if ev.tier == "tier_0"
            and (ev.verdict in ("PAGE_FAST_BURN", "PAGE_SLOW_BURN") or ev.remaining_budget_pct <= 0.0)
        }
    )

    if not blocking_ids:
        return ReleaseGateDecision(
            change_id=change_id.strip(),
            change_kind=change_kind,
            verdict="DEPLOY_ALLOWED",
            allowed=True,
            blocking_slo_ids=(),
            applied_override_id=None,
            reason="All tier-0 SLOs are within error budget and non-paging.",
            evaluated_at_utc=eval_iso,
        )

    if change_kind in ("rollback", "incident_hotfix"):
        return ReleaseGateDecision(
            change_id=change_id.strip(),
            change_kind=change_kind,
            verdict="DEPLOY_ALLOWED_EMERGENCY_BYPASS",
            allowed=True,
            blocking_slo_ids=tuple(blocking_ids),
            applied_override_id=None,
            reason=f"Emergency '{change_kind}' automatically bypasses SLO freeze on {blocking_ids}.",
            evaluated_at_utc=eval_iso,
        )

    if break_glass_override is not None:
        return ReleaseGateDecision(
            change_id=change_id.strip(),
            change_kind=change_kind,
            verdict="DEPLOY_ALLOWED_BREAK_GLASS",
            allowed=True,
            blocking_slo_ids=tuple(blocking_ids),
            applied_override_id=break_glass_override.override_id,
            reason=(
                f"Break-glass override '{break_glass_override.override_id}' by "
                f"'{break_glass_override.operator_id}' ({break_glass_override.incident_ticket_id}) permitted deploy."
            ),
            evaluated_at_utc=eval_iso,
        )

    return ReleaseGateDecision(
        change_id=change_id.strip(),
        change_kind=change_kind,
        verdict="DEPLOY_FROZEN",
        allowed=False,
        blocking_slo_ids=tuple(blocking_ids),
        applied_override_id=None,
        reason=f"Deployment frozen due to active tier-0 SLO burn or exhausted error budget: {blocking_ids}.",
        evaluated_at_utc=eval_iso,
    )


def _normalize_key_bytes(signing_key: bytes | str) -> bytes:
    raw = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(raw) < 16:
        raise SloValidationError("HMAC signing_key must be at least 16 bytes.")
    return raw


def _canonical_gate_receipt_payload(
    *,
    gate_eval_id: str,
    tenant_id: str,
    change_id: str,
    change_kind: str,
    gate_verdict: str,
    allowed: bool,
    blocking_slo_ids: Sequence[str],
    applied_override_id: str | None,
    evaluated_at_utc: str,
) -> bytes:
    body = {
        "gate_eval_id": gate_eval_id,
        "tenant_id": tenant_id,
        "change_id": change_id,
        "change_kind": change_kind,
        "gate_verdict": gate_verdict,
        "allowed": bool(allowed),
        "blocking_slo_ids": list(blocking_slo_ids),
        "applied_override_id": applied_override_id,
        "evaluated_at_utc": evaluated_at_utc,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_slo_gate_receipt(
    receipt: SloGateReceipt,
    *,
    signing_key: bytes | str,
) -> bool:
    """Verify canonical SHA-256 payload digest and HMAC-SHA256 signature on an SloGateReceipt."""
    key_bytes = _normalize_key_bytes(signing_key)
    canonical = _canonical_gate_receipt_payload(
        gate_eval_id=receipt.gate_eval_id,
        tenant_id=receipt.tenant_id,
        change_id=receipt.change_id,
        change_kind=receipt.change_kind,
        gate_verdict=receipt.gate_verdict,
        allowed=receipt.allowed,
        blocking_slo_ids=receipt.blocking_slo_ids,
        applied_override_id=receipt.applied_override_id,
        evaluated_at_utc=receipt.evaluated_at_utc,
    )
    expected_sha = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(receipt.payload_sha256, expected_sha):
        raise SloValidationError("SloGateReceipt payload_sha256 mismatch (tampered payload).")

    expected_mac = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(receipt.hmac_sha256, expected_mac):
        raise SloValidationError("SloGateReceipt hmac_sha256 verification failed.")
    return True


def _assert_safe_sqlite_path(db_path: Path) -> None:
    raw_path = Path(db_path)
    if raw_path.is_symlink():
        raise SloValidationError(f"Refusing symlinked SQLite database path: {raw_path}")

    for ancestor in (raw_path.parent, *raw_path.parent.parents):
        if ancestor.is_symlink():
            raise SloValidationError(f"Refusing symlinked parent directory: {ancestor}")

    raw_path.parent.mkdir(parents=True, exist_ok=True)

    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{raw_path}{suffix}")
        if candidate.is_symlink():
            raise SloValidationError(f"Refusing symlinked SQLite file/sidecar: {candidate}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(raw_path), flags, 0o600)
    except OSError as exc:
        raise SloValidationError(f"Unsafe or inaccessible SQLite database path: {raw_path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SloValidationError(f"SQLite path must be a regular file: {raw_path}")
    finally:
        os.close(fd)


class SloBurnRateStore:
    """SQLite WAL store for minute-bucket SLI telemetry, break-glass audits, and signed release gates."""

    def __init__(self, db_path: Path | str, *, signing_key: bytes | str) -> None:
        self._db_path = Path(db_path)
        self._signing_material = _normalize_key_bytes(signing_key)
        _assert_safe_sqlite_path(self._db_path)
        self._init_schema()

    def __repr__(self) -> str:
        return f"SloBurnRateStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_MARKER!r})"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        _assert_safe_sqlite_path(self._db_path)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def inspect_connection_pragmas(self) -> dict[str, int | str]:
        """Return active SQLite WAL, busy_timeout, and foreign_keys pragmas on a store connection."""
        conn = self._connect()
        try:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            return {
                "journal_mode": journal_mode,
                "busy_timeout": busy_timeout,
                "foreign_keys": foreign_keys,
            }
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_SQL_CREATE_BUCKETS)
            conn.execute(_SQL_CREATE_BREAK_GLASS)
            conn.execute(_SQL_CREATE_GATE_EVALS)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def record_minute_bucket(
        self,
        *,
        tenant_id: str,
        slo_id: str,
        bucket: MinuteSliBucket,
    ) -> None:
        """Idempotently record a single minute SLI bucket (409 on conflicting counts for the same minute)."""
        self.record_minute_buckets(tenant_id=tenant_id, slo_id=slo_id, buckets=(bucket,))

    def record_minute_buckets(
        self,
        *,
        tenant_id: str,
        slo_id: str,
        buckets: Sequence[MinuteSliBucket],
    ) -> int:
        """Idempotently record a batch of minute SLI buckets inside a single BEGIN IMMEDIATE transaction."""
        safe_tenant = tenant_id.strip()
        safe_slo = slo_id.strip()
        if not _SAFE_ID_RE.match(safe_tenant) or not _SAFE_ID_RE.match(safe_slo):
            raise SloValidationError("Invalid tenant_id or slo_id format.")

        inserted = 0
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for bkt in buckets:
                existing = conn.execute(
                    _SQL_SELECT_BUCKET,
                    (safe_tenant, safe_slo, bkt.minute_epoch),
                ).fetchone()
                if existing is not None:
                    if int(existing["good_events"]) != bkt.good_events or int(existing["bad_events"]) != bkt.bad_events:
                        conn.execute("ROLLBACK")
                        raise SloTelemetryConflictError(
                            f"Conflicting SLI telemetry for slo='{safe_slo}' minute={bkt.minute_epoch}."
                        )
                    continue
                conn.execute(
                    _SQL_INSERT_BUCKET,
                    (safe_tenant, safe_slo, bkt.minute_epoch, bkt.good_events, bkt.bad_events),
                )
                inserted += 1
            conn.execute("COMMIT")
            return inserted
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _compute_gate_request_digest(
        *,
        gate_eval_id: str,
        change_id: str,
        change_kind: str,
        slo_ids: Sequence[str],
        evaluated_at_minute: int,
        override: BreakGlassOverride | None,
    ) -> str:
        envelope = {
            "gate_eval_id": gate_eval_id,
            "change_id": change_id,
            "change_kind": change_kind,
            "slo_ids": list(slo_ids),
            "evaluated_at_minute": evaluated_at_minute,
            "override": override.model_dump(mode="json") if override else None,
        }
        return hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    def evaluate_and_persist_release_gate(
        self,
        *,
        tenant_id: str,
        gate_eval_id: str,
        idempotency_key: str,
        change_id: str,
        change_kind: ChangeKind,
        slos: Sequence[SloDefinition],
        evaluated_at_minute: int,
        now_utc: datetime | None = None,
        break_glass_override: BreakGlassOverride | None = None,
    ) -> PersistedSloGateRecord:
        """Atomically evaluate multi-window SLOs from stored buckets, audit break-glass, and sign gate receipt."""
        safe_tenant = tenant_id.strip()
        safe_eval_id = gate_eval_id.strip()
        if not _SAFE_ID_RE.match(safe_tenant) or not _SAFE_ID_RE.match(safe_eval_id) or not idempotency_key.strip():
            raise SloValidationError("Invalid tenant_id, gate_eval_id, or idempotency_key.")
        if not slos:
            raise SloValidationError("slos must contain at least one SloDefinition.")

        req_digest = self._compute_gate_request_digest(
            gate_eval_id=safe_eval_id,
            change_id=change_id.strip(),
            change_kind=change_kind,
            slo_ids=[s.slo_id for s in slos],
            evaluated_at_minute=evaluated_at_minute,
            override=break_glass_override,
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            idem_row = conn.execute(_SQL_SELECT_GATE_BY_IDEM, (safe_tenant, idempotency_key)).fetchone()
            if idem_row is not None:
                if idem_row["request_sha256"] != req_digest or idem_row["gate_eval_id"] != safe_eval_id:
                    conn.execute("ROLLBACK")
                    raise SloTelemetryConflictError(
                        f"Idempotency key '{idempotency_key}' already bound to a different release gate request."
                    )
                conn.execute("COMMIT")
                return self.get_gate_evaluation(tenant_id=safe_tenant, gate_eval_id=safe_eval_id)

            existing_id = conn.execute(_SQL_SELECT_EXISTING_GATE_ID, (safe_eval_id,)).fetchone()
            if existing_id is not None:
                conn.execute("ROLLBACK")
                raise SloTelemetryConflictError(f"gate_eval_id '{safe_eval_id}' already exists.")

            evaluations: list[SloBurnEvaluation] = []
            for slo in slos:
                lower_bound = evaluated_at_minute - slo.compliance_window_minutes
                rows = conn.execute(
                    _SQL_SELECT_SERIES,
                    (safe_tenant, slo.slo_id, evaluated_at_minute, lower_bound),
                ).fetchall()
                bkt_list = [
                    MinuteSliBucket(
                        minute_epoch=int(r["minute_epoch"]),
                        good_events=int(r["good_events"]),
                        bad_events=int(r["bad_events"]),
                    )
                    for r in rows
                ]
                evaluations.append(
                    evaluate_slo_burn_rate(
                        slo=slo,
                        buckets=bkt_list,
                        evaluated_at_minute=evaluated_at_minute,
                    )
                )

            decision = evaluate_release_gate_decision(
                change_id=change_id,
                change_kind=change_kind,
                evaluations=evaluations,
                now_utc=now_utc,
                break_glass_override=break_glass_override,
            )

            if break_glass_override is not None:
                conn.execute(
                    _SQL_INSERT_BREAK_GLASS,
                    (
                        break_glass_override.override_id,
                        safe_tenant,
                        safe_eval_id,
                        break_glass_override.operator_id,
                        break_glass_override.incident_ticket_id,
                        break_glass_override.justification,
                        break_glass_override.issued_at_utc.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                        break_glass_override.ttl_seconds,
                        decision.evaluated_at_utc,
                    ),
                )

            canonical = _canonical_gate_receipt_payload(
                gate_eval_id=safe_eval_id,
                tenant_id=safe_tenant,
                change_id=decision.change_id,
                change_kind=decision.change_kind,
                gate_verdict=decision.verdict,
                allowed=decision.allowed,
                blocking_slo_ids=decision.blocking_slo_ids,
                applied_override_id=decision.applied_override_id,
                evaluated_at_utc=decision.evaluated_at_utc,
            )
            payload_sha256 = hashlib.sha256(canonical).hexdigest()
            mac_hex = hmac.new(self._signing_material, canonical, hashlib.sha256).hexdigest()

            receipt = SloGateReceipt(
                gate_eval_id=safe_eval_id,
                tenant_id=safe_tenant,
                change_id=decision.change_id,
                change_kind=decision.change_kind,
                gate_verdict=decision.verdict,
                allowed=decision.allowed,
                blocking_slo_ids=decision.blocking_slo_ids,
                applied_override_id=decision.applied_override_id,
                evaluated_at_utc=decision.evaluated_at_utc,
                payload_sha256=payload_sha256,
                hmac_sha256=mac_hex,
            )

            conn.execute(
                _SQL_INSERT_GATE_EVAL,
                (
                    safe_eval_id,
                    safe_tenant,
                    idempotency_key,
                    req_digest,
                    decision.change_id,
                    decision.change_kind,
                    decision.verdict,
                    1 if decision.allowed else 0,
                    json.dumps(list(decision.blocking_slo_ids)),
                    decision.applied_override_id,
                    json.dumps([ev.model_dump(mode="json") for ev in evaluations]),
                    decision.model_dump_json(),
                    decision.evaluated_at_utc,
                    payload_sha256,
                    mac_hex,
                ),
            )
            conn.execute("COMMIT")

            return PersistedSloGateRecord(
                gate_eval_id=safe_eval_id,
                tenant_id=safe_tenant,
                evaluations=tuple(evaluations),
                decision=decision,
                receipt=receipt,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_gate_evaluation(
        self,
        *,
        tenant_id: str,
        gate_eval_id: str,
        verify_receipt: bool = True,
    ) -> PersistedSloGateRecord:
        """Load a tenant-scoped PersistedSloGateRecord and verify its HMAC receipt (422 on tamper)."""
        conn = self._connect()
        try:
            row = conn.execute(_SQL_SELECT_GATE_EVAL, (tenant_id.strip(), gate_eval_id.strip())).fetchone()
        finally:
            conn.close()

        if row is None:
            raise SloTenantNotFoundError(f"SLO gate evaluation '{gate_eval_id}' not found for tenant '{tenant_id}'.")

        receipt = SloGateReceipt(
            gate_eval_id=row["gate_eval_id"],
            tenant_id=row["tenant_id"],
            change_id=row["change_id"],
            change_kind=row["change_kind"],
            gate_verdict=row["gate_verdict"],
            allowed=bool(int(row["allowed"])),
            blocking_slo_ids=tuple(json.loads(row["blocking_slo_ids_json"])),
            applied_override_id=row["applied_override_id"],
            evaluated_at_utc=row["evaluated_at_utc"],
            payload_sha256=row["payload_sha256"],
            hmac_sha256=row["hmac_sha256"],
        )
        if verify_receipt:
            verify_slo_gate_receipt(receipt, signing_key=self._signing_material)

        eval_items = tuple(SloBurnEvaluation.model_validate(item) for item in json.loads(row["evaluations_json"]))
        decision = ReleaseGateDecision.model_validate_json(row["decision_json"])

        return PersistedSloGateRecord(
            gate_eval_id=row["gate_eval_id"],
            tenant_id=row["tenant_id"],
            evaluations=eval_items,
            decision=decision,
            receipt=receipt,
        )


__all__ = [
    "COMPLIANCE_WINDOW_30D_MINUTES",
    "DEFAULT_FILMFUSION_SLOS",
    "MAX_BREAK_GLASS_TTL_S",
    "BreakGlassOverride",
    "ChangeKind",
    "DualWindowMetrics",
    "MinuteSliBucket",
    "PersistedSloGateRecord",
    "ReleaseGateDecision",
    "ReleaseGateVerdict",
    "SloBreakGlassForbiddenError",
    "SloBurnEvaluation",
    "SloBurnRateStore",
    "SloDefinition",
    "SloEvaluationVerdict",
    "SloGateError",
    "SloGateReceipt",
    "SloTelemetryConflictError",
    "SloTenantNotFoundError",
    "SloValidationError",
    "compute_wilson_bad_rate_lower_bound",
    "evaluate_release_gate_decision",
    "evaluate_slo_burn_rate",
    "verify_slo_gate_receipt",
]
