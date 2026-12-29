from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import sqlite3
import statistics
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

UsageCategory = Literal[
    "llm_tokens",
    "tts_characters",
    "image_generations",
    "video_seconds",
    "gpu_render_seconds",
    "egress_gib",
    "storage_gib_month",
]
AnomalyKind = Literal["spend_velocity_spike", "runaway_stage_retry"]
AnomalySeverity = Literal["WARNING", "CRITICAL"]
TenantBudgetState = Literal["active", "frozen"]
ReservationStatus = Literal["reserved", "reconciled", "released"]


class CostAnomalyValidationError(ValueError):
    """Raised when unit-economics inputs, negative rates, symlinks, or HMAC checks fail."""

    status_code: int = 422

    def __init__(self, detail: str, *, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class CostAnomalyNotFoundError(LookupError):
    """Raised when a tenant budget, reservation, or receipt is missing or cross-tenant."""

    status_code: int = 404

    def __init__(self, detail: str, *, status_code: int = 404) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class BudgetFrozenError(RuntimeError):
    """Raised with HTTP 429 semantics when a tenant budget is frozen or breaches a hard cap."""

    status_code: int = 429

    def __init__(self, detail: str, *, freeze_reason: str = "", status_code: int = 429) -> None:
        super().__init__(detail)
        self.detail = detail
        self.freeze_reason = freeze_reason or detail
        self.status_code = status_code


class CategoryRateRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    micros_per_unit_block: int
    unit_block_size: int = 1


class ProviderRateCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rates: dict[UsageCategory, CategoryRateRule] = Field(
        default_factory=lambda: {
            "llm_tokens": CategoryRateRule(micros_per_unit_block=3_000_000, unit_block_size=1_000_000),
            "tts_characters": CategoryRateRule(
                micros_per_unit_block=15_000_000,
                unit_block_size=1_000_000,
            ),
            "image_generations": CategoryRateRule(micros_per_unit_block=35_000, unit_block_size=1),
            "video_seconds": CategoryRateRule(micros_per_unit_block=80_000, unit_block_size=1),
            "gpu_render_seconds": CategoryRateRule(micros_per_unit_block=1_200, unit_block_size=1),
            "egress_gib": CategoryRateRule(micros_per_unit_block=15_000, unit_block_size=1),
            "storage_gib_month": CategoryRateRule(micros_per_unit_block=15_000, unit_block_size=1),
        }
    )


class JobUsageLineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: UsageCategory
    quantity: int | Decimal | str
    provider: str = "default"


class ComputedLineItemCost(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: UsageCategory
    provider: str
    quantity_str: str
    cost_micros: int


class UnitEconomicsReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: str
    tenant_id: str
    job_id: str
    line_items: list[ComputedLineItemCost]
    total_cogs_micros: int
    finished_video_seconds_str: str
    cost_per_finished_minute_micros: int
    allotted_revenue_micros: int
    gross_margin_bps: int
    min_target_margin_bps: int
    negative_margin: bool
    underwater_plan_tier: bool
    created_at: str
    signature_hex: str | None = None


class SpendCallEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    tenant_id: str
    job_id: str
    stage: str
    provider: str
    prompt_or_input_sha256: str
    cost_micros: int
    timestamp_s: float


class SpendAnomalyFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: AnomalyKind
    severity: AnomalySeverity
    tenant_id: str
    job_id: str | None = None
    stage: str | None = None
    prompt_or_input_sha256: str | None = None
    observed_micros: int
    baseline_median_micros: int = 0
    burn_multiplier: float = 0.0
    robust_z_score: float = 0.0
    call_count: int = 0
    should_freeze: bool = False
    detail: str


class SpendAnomalyReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluation_time_s: float
    current_window_micros: int
    baseline_median_micros: int
    baseline_mad_micros: float
    anomalies: list[SpendAnomalyFinding] = Field(default_factory=list)
    should_freeze_tenant: bool = False


class BudgetReservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation_id: str
    tenant_id: str
    job_id: str
    reservation_key: str
    stage: str
    prompt_or_input_sha256: str | None = None
    reserved_micros: int
    actual_micros: int | None = None
    refunded_micros: int = 0
    overage_micros: int = 0
    status: ReservationStatus
    created_epoch_s: float
    reconciled_epoch_s: float | None = None


class TenantBudgetStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    state: TenantBudgetState
    freeze_reason: str | None = None
    hourly_cap_micros: int
    daily_cap_micros: int
    per_job_cap_micros: int
    hourly_committed_micros: int
    daily_committed_micros: int


def _require_non_negative_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CostAnomalyValidationError(f"{field_name} must be an exact int.")
    if value < 0:
        raise CostAnomalyValidationError(f"{field_name} must be >= 0 (got {value}).")
    return value


def _require_positive_int(value: int, field_name: str) -> int:
    val = _require_non_negative_int(value, field_name)
    if val <= 0:
        raise CostAnomalyValidationError(f"{field_name} must be > 0.")
    return val


def _to_non_negative_decimal(value: int | Decimal | str | float, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise CostAnomalyValidationError(f"{field_name} cannot be a boolean.")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CostAnomalyValidationError(f"{field_name} must be finite.")
        dec = Decimal(str(value))
    else:
        try:
            dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise CostAnomalyValidationError(f"Invalid numeric quantity for {field_name}: {value!r}") from exc
    if not dec.is_finite() or dec < Decimal(0):
        raise CostAnomalyValidationError(f"{field_name} must be finite and >= 0.")
    return dec


def _to_positive_decimal(value: int | Decimal | str | float, field_name: str) -> Decimal:
    dec = _to_non_negative_decimal(value, field_name)
    if dec <= Decimal(0):
        raise CostAnomalyValidationError(f"{field_name} must be > 0.")
    return dec


def _is_macos_private_root_symlink(candidate: Path) -> bool:
    if not candidate.is_symlink():
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _reject_symlink_chain(path: Path) -> None:
    if path.is_symlink():
        raise CostAnomalyValidationError(f"Symlink path rejected: {path}")
    for ancestor in path.parents:
        if _is_macos_private_root_symlink(ancestor):
            continue
        if ancestor.is_symlink():
            raise CostAnomalyValidationError(f"Symlink ancestor directory rejected: {ancestor}")


def _coerce_secret(signing_secret: str | bytes) -> bytes:
    raw = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
    if len(raw) < 16:
        raise CostAnomalyValidationError("signing_secret must be at least 16 bytes.")
    return raw


def _canonical_unit_economics_bytes(receipt: UnitEconomicsReceipt) -> bytes:
    payload = {
        "receipt_id": receipt.receipt_id,
        "tenant_id": receipt.tenant_id,
        "job_id": receipt.job_id,
        "line_items": [item.model_dump(mode="json") for item in receipt.line_items],
        "total_cogs_micros": int(receipt.total_cogs_micros),
        "finished_video_seconds_str": receipt.finished_video_seconds_str,
        "cost_per_finished_minute_micros": int(receipt.cost_per_finished_minute_micros),
        "allotted_revenue_micros": int(receipt.allotted_revenue_micros),
        "gross_margin_bps": int(receipt.gross_margin_bps),
        "min_target_margin_bps": int(receipt.min_target_margin_bps),
        "negative_margin": bool(receipt.negative_margin),
        "underwater_plan_tier": bool(receipt.underwater_plan_tier),
        "created_at": receipt.created_at,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_job_unit_economics(
    *,
    tenant_id: str,
    job_id: str,
    line_items: Sequence[JobUsageLineItem | Mapping[str, Any]],
    finished_video_seconds: int | Decimal | str,
    allotted_revenue_micros: int,
    min_target_margin_bps: int = 6000,
    rate_card: ProviderRateCard | None = None,
    signing_secret: str | bytes | None = None,
    receipt_id: str | None = None,
) -> UnitEconomicsReceipt:
    """Compute exact integer-microdollar COGS, per-minute cost, and gross margin basis points."""
    t_id = tenant_id.strip()
    j_id = job_id.strip()
    if not t_id or not j_id:
        raise CostAnomalyValidationError("tenant_id and job_id must be non-empty.")

    rev_micros = _require_non_negative_int(allotted_revenue_micros, "allotted_revenue_micros")
    if isinstance(min_target_margin_bps, bool) or not isinstance(min_target_margin_bps, int):
        raise CostAnomalyValidationError("min_target_margin_bps must be an exact int.")
    if min_target_margin_bps < -10_000 or min_target_margin_bps > 10_000:
        raise CostAnomalyValidationError("min_target_margin_bps must be within -10000..10000.")

    fin_secs = _to_positive_decimal(finished_video_seconds, "finished_video_seconds")
    active_card = rate_card if rate_card is not None else ProviderRateCard()

    for cat_key, rule in active_card.rates.items():
        _require_non_negative_int(rule.micros_per_unit_block, f"rate_card[{cat_key}].micros_per_unit_block")
        _require_positive_int(rule.unit_block_size, f"rate_card[{cat_key}].unit_block_size")

    computed_items: list[ComputedLineItemCost] = []
    total_cogs_micros = 0

    for idx, raw_item in enumerate(line_items):
        if isinstance(raw_item, JobUsageLineItem):
            item = raw_item
        elif isinstance(raw_item, Mapping):
            try:
                item = JobUsageLineItem.model_validate(dict(raw_item))
            except Exception as exc:
                raise CostAnomalyValidationError(f"Invalid line item at index {idx}: {exc}") from exc
        else:
            raise CostAnomalyValidationError(f"Unsupported line item type: {type(raw_item).__name__}")

        qty_dec = _to_non_negative_decimal(item.quantity, f"line_items[{idx}].quantity")
        if item.category not in active_card.rates:
            raise CostAnomalyValidationError(f"Missing rate rule for category '{item.category}'.")
        rule = active_card.rates[item.category]

        exact_micros_dec = (qty_dec * Decimal(rule.micros_per_unit_block)) / Decimal(rule.unit_block_size)
        item_micros = int(exact_micros_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        total_cogs_micros += item_micros

        computed_items.append(
            ComputedLineItemCost(
                category=item.category,
                provider=item.provider.strip() or "default",
                quantity_str=format(qty_dec.normalize(), "f") if qty_dec != 0 else "0",
                cost_micros=item_micros,
            )
        )

    cost_per_min_dec = (Decimal(total_cogs_micros) * Decimal(60)) / fin_secs
    cost_per_min_micros = int(cost_per_min_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    if rev_micros == 0:
        margin_bps = -10_000 if total_cogs_micros > 0 else 0
    else:
        raw_margin_dec = (Decimal(rev_micros - total_cogs_micros) * Decimal(10_000)) / Decimal(rev_micros)
        raw_bps = int(raw_margin_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        margin_bps = max(-10_000, min(10_000, raw_bps))

    negative_margin = total_cogs_micros > rev_micros
    underwater = margin_bps < min_target_margin_bps

    r_id = (receipt_id or f"uer_{uuid.uuid4().hex}").strip()
    created_at = datetime.now(UTC).isoformat()

    unsigned = UnitEconomicsReceipt(
        receipt_id=r_id,
        tenant_id=t_id,
        job_id=j_id,
        line_items=computed_items,
        total_cogs_micros=total_cogs_micros,
        finished_video_seconds_str=format(fin_secs.normalize(), "f"),
        cost_per_finished_minute_micros=cost_per_min_micros,
        allotted_revenue_micros=rev_micros,
        gross_margin_bps=margin_bps,
        min_target_margin_bps=min_target_margin_bps,
        negative_margin=negative_margin,
        underwater_plan_tier=underwater,
        created_at=created_at,
        signature_hex=None,
    )

    if signing_secret is None:
        return unsigned

    secret_bytes = _coerce_secret(signing_secret)
    sig_hex = hmac.new(secret_bytes, _canonical_unit_economics_bytes(unsigned), hashlib.sha256).hexdigest()
    return unsigned.model_copy(update={"signature_hex": sig_hex})


def verify_unit_economics_receipt(
    receipt: UnitEconomicsReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify HMAC-SHA256 signature and exact integer sum of a `UnitEconomicsReceipt` (`422` on tamper)."""
    if not receipt.signature_hex:
        raise CostAnomalyValidationError("UnitEconomicsReceipt carries no signature_hex.")
    secret_bytes = _coerce_secret(signing_secret)

    recomputed_sum = sum(int(item.cost_micros) for item in receipt.line_items)
    if recomputed_sum != receipt.total_cogs_micros:
        raise CostAnomalyValidationError(
            f"Tampered total_cogs_micros ({receipt.total_cogs_micros}) != line item sum ({recomputed_sum})."
        )

    expected_sig = hmac.new(secret_bytes, _canonical_unit_economics_bytes(receipt), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, receipt.signature_hex):
        raise CostAnomalyValidationError(
            f"HMAC-SHA256 verification failed for UnitEconomicsReceipt '{receipt.receipt_id}'."
        )
    return True


def detect_spend_anomalies(
    events: Sequence[SpendCallEvent | Mapping[str, Any]],
    *,
    evaluation_time_s: float | None = None,
    bucket_window_s: float = 300.0,
    retry_window_s: float = 300.0,
    max_identical_stage_calls: int = 4,
    min_burn_multiplier: float = 4.0,
    min_robust_z: float = 3.5,
) -> SpendAnomalyReport:
    """Detect spend-velocity spikes via outlier-resistant MAD and runaway identical-stage retry loops."""
    if not math.isfinite(bucket_window_s) or bucket_window_s <= 0.0:
        raise CostAnomalyValidationError("bucket_window_s must be finite and > 0.")
    if not math.isfinite(retry_window_s) or retry_window_s <= 0.0:
        raise CostAnomalyValidationError("retry_window_s must be finite and > 0.")
    _require_positive_int(max_identical_stage_calls, "max_identical_stage_calls")
    if max_identical_stage_calls < 2:
        raise CostAnomalyValidationError("max_identical_stage_calls must be >= 2.")

    parsed: list[SpendCallEvent] = []
    for idx, raw in enumerate(events):
        ev = raw if isinstance(raw, SpendCallEvent) else SpendCallEvent.model_validate(dict(raw))
        _require_non_negative_int(ev.cost_micros, f"events[{idx}].cost_micros")
        if not math.isfinite(ev.timestamp_s) or ev.timestamp_s < 0.0:
            raise CostAnomalyValidationError(f"events[{idx}].timestamp_s must be finite and >= 0.")
        parsed.append(ev)

    if not parsed:
        now_val = evaluation_time_s if evaluation_time_s is not None else 0.0
        return SpendAnomalyReport(
            evaluation_time_s=now_val,
            current_window_micros=0,
            baseline_median_micros=0,
            baseline_mad_micros=0.0,
            anomalies=[],
            should_freeze_tenant=False,
        )

    eval_ts = evaluation_time_s if evaluation_time_s is not None else max(ev.timestamp_s for ev in parsed)
    if not math.isfinite(eval_ts) or eval_ts < 0.0:
        raise CostAnomalyValidationError("evaluation_time_s must be finite and >= 0.")

    eligible = [ev for ev in parsed if ev.timestamp_s <= eval_ts + 1e-9]
    anomalies: list[SpendAnomalyFinding] = []

    # 1. Runaway identical-stage retry detector within [eval_ts - retry_window_s, eval_ts]
    retry_cutoff = eval_ts - retry_window_s
    grouped_retries: dict[tuple[str, str, str, str], list[SpendCallEvent]] = {}
    for ev in eligible:
        if ev.timestamp_s >= retry_cutoff - 1e-9:
            key = (ev.tenant_id, ev.job_id, ev.stage, ev.prompt_or_input_sha256)
            grouped_retries.setdefault(key, []).append(ev)

    for (t_id, j_id, stg, p_sha), grp in sorted(grouped_retries.items()):
        if len(grp) >= max_identical_stage_calls:
            wasted_micros = sum(item.cost_micros for item in grp)
            anomalies.append(
                SpendAnomalyFinding(
                    kind="runaway_stage_retry",
                    severity="CRITICAL",
                    tenant_id=t_id,
                    job_id=j_id,
                    stage=stg,
                    prompt_or_input_sha256=p_sha,
                    observed_micros=wasted_micros,
                    call_count=len(grp),
                    should_freeze=True,
                    detail=(
                        f"Runaway retry loop: {len(grp)} identical '{stg}' calls on job '{j_id}' "
                        f"within {retry_window_s:.0f}s ({wasted_micros} microdollars)."
                    ),
                )
            )

    # 2. Outlier-resistant MAD spend-velocity spike detector across fixed time buckets per tenant
    by_tenant: dict[str, list[SpendCallEvent]] = {}
    for ev in eligible:
        by_tenant.setdefault(ev.tenant_id, []).append(ev)

    primary_cur_micros = 0
    primary_med_micros = 0
    primary_mad_micros = 0.0

    for t_id, t_events in sorted(by_tenant.items()):
        earliest_ts = min(ev.timestamp_s for ev in t_events)
        cur_bucket_idx = int((eval_ts - earliest_ts) // bucket_window_s)
        bucket_totals: dict[int, int] = {b: 0 for b in range(cur_bucket_idx + 1)}
        for ev in t_events:
            b_idx = min(cur_bucket_idx, max(0, int((ev.timestamp_s - earliest_ts) // bucket_window_s)))
            bucket_totals[b_idx] = bucket_totals.get(b_idx, 0) + ev.cost_micros

        cur_micros = bucket_totals.get(cur_bucket_idx, 0)
        hist_buckets = [bucket_totals[b] for b in range(cur_bucket_idx)]
        if len(hist_buckets) >= 3:
            med_val = float(statistics.median(hist_buckets))
            abs_devs = [abs(float(x) - med_val) for x in hist_buckets]
            mad_val = float(statistics.median(abs_devs))
            sigma_floor = max(10_000.0, 0.08 * max(1.0, med_val))
            robust_sigma = max(sigma_floor, 1.4826 * mad_val)
            robust_z = (float(cur_micros) - med_val) / robust_sigma
            burn_mult = float(cur_micros) / max(1.0, med_val)

            primary_cur_micros = cur_micros
            primary_med_micros = round(med_val)
            primary_mad_micros = round(mad_val, 2)

            if burn_mult >= min_burn_multiplier and robust_z >= min_robust_z:
                is_crit = burn_mult >= 6.0 or robust_z >= 6.0
                anomalies.append(
                    SpendAnomalyFinding(
                        kind="spend_velocity_spike",
                        severity="CRITICAL" if is_crit else "WARNING",
                        tenant_id=t_id,
                        observed_micros=cur_micros,
                        baseline_median_micros=round(med_val),
                        burn_multiplier=round(burn_mult, 3),
                        robust_z_score=round(robust_z, 3),
                        should_freeze=is_crit,
                        detail=(
                            f"Spend velocity spike on tenant '{t_id}': {cur_micros} micros vs "
                            f"median {round(med_val)} micros ({burn_mult:.2f}x, MAD z={robust_z:.2f})."
                        ),
                    )
                )

    return SpendAnomalyReport(
        evaluation_time_s=eval_ts,
        current_window_micros=primary_cur_micros,
        baseline_median_micros=primary_med_micros,
        baseline_mad_micros=primary_mad_micros,
        anomalies=anomalies,
        should_freeze_tenant=any(a.should_freeze for a in anomalies),
    )


class CostAnomalyStore:
    """SQLite WAL atomic budget reservation, reconciliation, unit-economics, and auto-freeze store."""

    def __init__(self, *, db_path: Path | str, signing_secret: str | bytes) -> None:
        target = Path(db_path)
        _reject_symlink_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_chain(target.parent)

        self._db_path = target
        self._signing_key = _coerce_secret(signing_secret)
        self._init_schema()

    def __repr__(self) -> str:
        return f"CostAnomalyStore(db_path={str(self._db_path)!r}, signing_secret='***REDACTED***')"

    def _connect(self) -> sqlite3.Connection:
        _reject_symlink_chain(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def inspect_pragmas(self) -> dict[str, int | str]:
        conn = self._connect()
        try:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        finally:
            conn.close()
        return {
            "journal_mode": journal_mode,
            "busy_timeout": busy_timeout,
            "foreign_keys": foreign_keys,
        }

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tenant_budget_policies (
                    tenant_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    freeze_reason TEXT,
                    hourly_cap_micros INTEGER NOT NULL,
                    daily_cap_micros INTEGER NOT NULL,
                    per_job_cap_micros INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS budget_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    reservation_key TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    prompt_or_input_sha256 TEXT,
                    reserved_micros INTEGER NOT NULL,
                    actual_micros INTEGER,
                    refunded_micros INTEGER NOT NULL DEFAULT 0,
                    overage_micros INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    created_epoch_s REAL NOT NULL,
                    reconciled_epoch_s REAL,
                    UNIQUE (tenant_id, reservation_key)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_budget_res_tenant_epoch
                ON budget_reservations (tenant_id, created_epoch_s);
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS budget_freeze_audit (
                    audit_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unit_economics_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    total_cogs_micros INTEGER NOT NULL,
                    allotted_revenue_micros INTEGER NOT NULL,
                    gross_margin_bps INTEGER NOT NULL,
                    receipt_json TEXT NOT NULL,
                    signature_hex TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @staticmethod
    def _clean_id(val: str, name: str) -> str:
        cleaned = val.strip()
        if not cleaned or len(cleaned) > 128:
            raise CostAnomalyValidationError(f"{name} must be 1..128 non-empty characters.")
        return cleaned

    def configure_tenant_budget(
        self,
        *,
        tenant_id: str,
        hourly_cap_micros: int,
        daily_cap_micros: int,
        per_job_cap_micros: int,
    ) -> TenantBudgetStatus:
        t_id = self._clean_id(tenant_id, "tenant_id")
        h_cap = _require_positive_int(hourly_cap_micros, "hourly_cap_micros")
        d_cap = _require_positive_int(daily_cap_micros, "daily_cap_micros")
        j_cap = _require_positive_int(per_job_cap_micros, "per_job_cap_micros")
        if h_cap > d_cap:
            raise CostAnomalyValidationError("hourly_cap_micros cannot exceed daily_cap_micros.")

        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT state, freeze_reason FROM tenant_budget_policies WHERE tenant_id = ?",
                (t_id,),
            ).fetchone()
            cur_state = str(existing["state"]) if existing is not None else "active"
            cur_reason = str(existing["freeze_reason"]) if (existing and existing["freeze_reason"]) else None

            conn.execute(
                """
                INSERT OR REPLACE INTO tenant_budget_policies (
                    tenant_id, state, freeze_reason, hourly_cap_micros,
                    daily_cap_micros, per_job_cap_micros, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (t_id, cur_state, cur_reason, h_cap, d_cap, j_cap, now_iso),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        return self.get_tenant_budget_status(t_id)

    @staticmethod
    def _committed_micros_since(conn: sqlite3.Connection, tenant_id: str, cutoff_epoch_s: float) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(
                SUM(
                    CASE
                        WHEN status = 'reconciled' THEN actual_micros
                        WHEN status = 'reserved' THEN reserved_micros
                        ELSE 0
                    END
                ),
                0
            ) AS total_micros
            FROM budget_reservations
            WHERE tenant_id = ? AND created_epoch_s >= ?
            """,
            (tenant_id, cutoff_epoch_s),
        ).fetchone()
        return int(row["total_micros"]) if row is not None else 0

    @staticmethod
    def _committed_job_micros(conn: sqlite3.Connection, tenant_id: str, job_id: str) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(
                SUM(
                    CASE
                        WHEN status = 'reconciled' THEN actual_micros
                        WHEN status = 'reserved' THEN reserved_micros
                        ELSE 0
                    END
                ),
                0
            ) AS total_micros
            FROM budget_reservations
            WHERE tenant_id = ? AND job_id = ?
            """,
            (tenant_id, job_id),
        ).fetchone()
        return int(row["total_micros"]) if row is not None else 0

    @staticmethod
    def _freeze_tenant_in_tx(conn: sqlite3.Connection, tenant_id: str, reason: str) -> None:
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            """
            UPDATE tenant_budget_policies
            SET state = 'frozen', freeze_reason = ?, updated_at = ?
            WHERE tenant_id = ?
            """,
            (reason, now_iso, tenant_id),
        )
        conn.execute(
            """
            INSERT INTO budget_freeze_audit (audit_id, tenant_id, action, actor_id, reason, created_at)
            VALUES (?, ?, 'freeze', 'system_guard', ?, ?)
            """,
            (f"bfa_{uuid.uuid4().hex}", tenant_id, reason, now_iso),
        )

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> BudgetReservation:
        return BudgetReservation(
            reservation_id=str(row["reservation_id"]),
            tenant_id=str(row["tenant_id"]),
            job_id=str(row["job_id"]),
            reservation_key=str(row["reservation_key"]),
            stage=str(row["stage"]),
            prompt_or_input_sha256=(
                str(row["prompt_or_input_sha256"]) if row["prompt_or_input_sha256"] is not None else None
            ),
            reserved_micros=int(row["reserved_micros"]),
            actual_micros=int(row["actual_micros"]) if row["actual_micros"] is not None else None,
            refunded_micros=int(row["refunded_micros"]),
            overage_micros=int(row["overage_micros"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            created_epoch_s=float(row["created_epoch_s"]),
            reconciled_epoch_s=(float(row["reconciled_epoch_s"]) if row["reconciled_epoch_s"] is not None else None),
        )

    def reserve_budget(
        self,
        *,
        tenant_id: str,
        job_id: str,
        reservation_key: str,
        estimated_micros: int,
        stage: str = "render",
        prompt_or_input_sha256: str | None = None,
        max_identical_stage_calls: int = 4,
        retry_window_s: float = 300.0,
        now_epoch_s: float | None = None,
    ) -> BudgetReservation:
        """Atomically reserve microdollars under `BEGIN IMMEDIATE` or auto-freeze on cap/runaway breach."""
        t_id = self._clean_id(tenant_id, "tenant_id")
        j_id = self._clean_id(job_id, "job_id")
        r_key = self._clean_id(reservation_key, "reservation_key")
        est_micros = _require_positive_int(estimated_micros, "estimated_micros")
        stg = stage.strip() or "render"
        now_ts = float(now_epoch_s if now_epoch_s is not None else time.time())
        if not math.isfinite(now_ts) or now_ts < 0.0:
            raise CostAnomalyValidationError("now_epoch_s must be finite and >= 0.")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                """
                SELECT reservation_id, tenant_id, job_id, reservation_key, stage,
                       prompt_or_input_sha256, reserved_micros, actual_micros,
                       refunded_micros, overage_micros, status,
                       created_epoch_s, reconciled_epoch_s
                FROM budget_reservations
                WHERE tenant_id = ? AND reservation_key = ?
                """,
                (t_id, r_key),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT;")
                return self._row_to_reservation(existing)

            policy = conn.execute(
                """
                SELECT state, freeze_reason, hourly_cap_micros, daily_cap_micros, per_job_cap_micros
                FROM tenant_budget_policies
                WHERE tenant_id = ?
                """,
                (t_id,),
            ).fetchone()
            if policy is None:
                conn.execute("ROLLBACK;")
                raise CostAnomalyNotFoundError(f"Tenant budget policy not found for '{t_id}'.")

            if str(policy["state"]) == "frozen":
                reason = str(policy["freeze_reason"] or "Tenant budget is frozen.")
                conn.execute("COMMIT;")
                raise BudgetFrozenError(f"Budget frozen for tenant '{t_id}': {reason}", freeze_reason=reason)

            # Inline runaway stage-retry guard
            if prompt_or_input_sha256:
                dup_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM budget_reservations
                    WHERE tenant_id = ? AND job_id = ? AND stage = ?
                      AND prompt_or_input_sha256 = ? AND created_epoch_s >= ?
                    """,
                    (t_id, j_id, stg, prompt_or_input_sha256, now_ts - retry_window_s),
                ).fetchone()
                prior_calls = int(dup_row["cnt"]) if dup_row is not None else 0
                if prior_calls + 1 >= max_identical_stage_calls:
                    reason = (
                        f"runaway_stage_retry on job '{j_id}' stage '{stg}' "
                        f"({prior_calls + 1} identical calls within {retry_window_s:.0f}s)"
                    )
                    self._freeze_tenant_in_tx(conn, t_id, reason)
                    conn.execute("COMMIT;")
                    raise BudgetFrozenError(reason, freeze_reason=reason)

            job_used = self._committed_job_micros(conn, t_id, j_id)
            hour_used = self._committed_micros_since(conn, t_id, now_ts - 3600.0)
            day_used = self._committed_micros_since(conn, t_id, now_ts - 86_400.0)

            per_job_cap = int(policy["per_job_cap_micros"])
            hourly_cap = int(policy["hourly_cap_micros"])
            daily_cap = int(policy["daily_cap_micros"])

            breach_reason: str | None = None
            if job_used + est_micros > per_job_cap:
                breach_reason = f"per_job_cap_micros breached on '{j_id}' ({job_used + est_micros} > {per_job_cap})"
            elif hour_used + est_micros > hourly_cap:
                breach_reason = f"hourly_cap_micros breached ({hour_used + est_micros} > {hourly_cap})"
            elif day_used + est_micros > daily_cap:
                breach_reason = f"daily_cap_micros breached ({day_used + est_micros} > {daily_cap})"

            if breach_reason is not None:
                self._freeze_tenant_in_tx(conn, t_id, breach_reason)
                conn.execute("COMMIT;")
                raise BudgetFrozenError(breach_reason, freeze_reason=breach_reason)

            res_id = f"bres_{uuid.uuid4().hex}"
            conn.execute(
                """
                INSERT INTO budget_reservations (
                    reservation_id, tenant_id, job_id, reservation_key, stage,
                    prompt_or_input_sha256, reserved_micros, actual_micros,
                    refunded_micros, overage_micros, status,
                    created_epoch_s, reconciled_epoch_s
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, 0, 'reserved', ?, NULL)
                """,
                (res_id, t_id, j_id, r_key, stg, prompt_or_input_sha256, est_micros, now_ts),
            )
            conn.execute("COMMIT;")
        except (BudgetFrozenError, CostAnomalyNotFoundError, CostAnomalyValidationError):
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        return BudgetReservation(
            reservation_id=res_id,
            tenant_id=t_id,
            job_id=j_id,
            reservation_key=r_key,
            stage=stg,
            prompt_or_input_sha256=prompt_or_input_sha256,
            reserved_micros=est_micros,
            actual_micros=None,
            refunded_micros=0,
            overage_micros=0,
            status="reserved",
            created_epoch_s=now_ts,
            reconciled_epoch_s=None,
        )

    def reconcile_reservation(
        self,
        tenant_id: str,
        reservation_key: str,
        *,
        actual_micros: int,
        now_epoch_s: float | None = None,
    ) -> BudgetReservation:
        """Reconcile a budget reservation against exact integer actuals, refunding unused microdollars."""
        t_id = self._clean_id(tenant_id, "tenant_id")
        r_key = self._clean_id(reservation_key, "reservation_key")
        act = _require_non_negative_int(actual_micros, "actual_micros")
        rec_ts = float(now_epoch_s if now_epoch_s is not None else time.time())

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                """
                SELECT reservation_id, tenant_id, job_id, reservation_key, stage,
                       prompt_or_input_sha256, reserved_micros, actual_micros,
                       refunded_micros, overage_micros, status,
                       created_epoch_s, reconciled_epoch_s
                FROM budget_reservations
                WHERE tenant_id = ? AND reservation_key = ?
                """,
                (t_id, r_key),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise CostAnomalyNotFoundError(f"Reservation '{r_key}' not found.")

            if str(row["status"]) == "reconciled":
                prev_actual = int(row["actual_micros"])
                conn.execute("COMMIT;")
                if prev_actual != act:
                    raise CostAnomalyValidationError(
                        f"Reservation '{r_key}' already reconciled with actual_micros={prev_actual}."
                    )
                return self._row_to_reservation(row)

            reserved = int(row["reserved_micros"])
            refunded = max(0, reserved - act)
            overage = max(0, act - reserved)

            conn.execute(
                """
                UPDATE budget_reservations
                SET actual_micros = ?, refunded_micros = ?, overage_micros = ?,
                    status = 'reconciled', reconciled_epoch_s = ?
                WHERE tenant_id = ? AND reservation_key = ?
                """,
                (act, refunded, overage, rec_ts, t_id, r_key),
            )
            updated = conn.execute(
                """
                SELECT reservation_id, tenant_id, job_id, reservation_key, stage,
                       prompt_or_input_sha256, reserved_micros, actual_micros,
                       refunded_micros, overage_micros, status,
                       created_epoch_s, reconciled_epoch_s
                FROM budget_reservations
                WHERE tenant_id = ? AND reservation_key = ?
                """,
                (t_id, r_key),
            ).fetchone()
            conn.execute("COMMIT;")
            assert updated is not None
            return self._row_to_reservation(updated)
        except (CostAnomalyNotFoundError, CostAnomalyValidationError):
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def unfreeze_tenant_budget(
        self,
        tenant_id: str,
        *,
        operator_id: str,
        reason: str,
        now_epoch_s: float | None = None,
    ) -> TenantBudgetStatus:
        """Operator action to unfreeze a tenant budget with mandatory audit trail."""
        t_id = self._clean_id(tenant_id, "tenant_id")
        op_id = self._clean_id(operator_id, "operator_id")
        clean_reason = reason.strip()
        if len(clean_reason) < 4:
            raise CostAnomalyValidationError("Unfreeze audit reason must be at least 4 characters.")

        now_iso = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            policy = conn.execute(
                "SELECT tenant_id FROM tenant_budget_policies WHERE tenant_id = ?",
                (t_id,),
            ).fetchone()
            if policy is None:
                conn.execute("ROLLBACK;")
                raise CostAnomalyNotFoundError(f"Tenant budget policy not found for '{t_id}'.")

            conn.execute(
                """
                UPDATE tenant_budget_policies
                SET state = 'active', freeze_reason = NULL, updated_at = ?
                WHERE tenant_id = ?
                """,
                (now_iso, t_id),
            )
            conn.execute(
                """
                INSERT INTO budget_freeze_audit (audit_id, tenant_id, action, actor_id, reason, created_at)
                VALUES (?, ?, 'unfreeze', ?, ?, ?)
                """,
                (f"bfa_{uuid.uuid4().hex}", t_id, op_id, clean_reason, now_iso),
            )
            conn.execute("COMMIT;")
        except CostAnomalyNotFoundError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        return self.get_tenant_budget_status(t_id, now_epoch_s=now_epoch_s)

    def get_tenant_budget_status(
        self,
        tenant_id: str,
        *,
        now_epoch_s: float | None = None,
    ) -> TenantBudgetStatus:
        t_id = self._clean_id(tenant_id, "tenant_id")
        now_ts = float(now_epoch_s if now_epoch_s is not None else time.time())
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT tenant_id, state, freeze_reason,
                       hourly_cap_micros, daily_cap_micros, per_job_cap_micros
                FROM tenant_budget_policies
                WHERE tenant_id = ?
                """,
                (t_id,),
            ).fetchone()
            if row is None:
                raise CostAnomalyNotFoundError(f"Tenant budget policy not found for '{t_id}'.")
            hour_used = self._committed_micros_since(conn, t_id, now_ts - 3600.0)
            day_used = self._committed_micros_since(conn, t_id, now_ts - 86_400.0)
        finally:
            conn.close()

        return TenantBudgetStatus(
            tenant_id=t_id,
            state=str(row["state"]),  # type: ignore[arg-type]
            freeze_reason=str(row["freeze_reason"]) if row["freeze_reason"] is not None else None,
            hourly_cap_micros=int(row["hourly_cap_micros"]),
            daily_cap_micros=int(row["daily_cap_micros"]),
            per_job_cap_micros=int(row["per_job_cap_micros"]),
            hourly_committed_micros=hour_used,
            daily_committed_micros=day_used,
        )

    def save_unit_economics_receipt(self, receipt: UnitEconomicsReceipt) -> UnitEconomicsReceipt:
        signed = (
            receipt
            if receipt.signature_hex is not None
            else receipt.model_copy(
                update={
                    "signature_hex": hmac.new(
                        self._signing_key,
                        _canonical_unit_economics_bytes(receipt),
                        hashlib.sha256,
                    ).hexdigest()
                }
            )
        )
        verify_unit_economics_receipt(signed, signing_secret=self._signing_key)
        receipt_json = json.dumps(signed.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT tenant_id FROM unit_economics_receipts WHERE receipt_id = ?",
                (signed.receipt_id,),
            ).fetchone()
            if existing is not None and str(existing["tenant_id"]) != signed.tenant_id:
                conn.execute("ROLLBACK;")
                raise CostAnomalyNotFoundError(f"Receipt '{signed.receipt_id}' not found.")

            conn.execute(
                """
                INSERT OR REPLACE INTO unit_economics_receipts (
                    receipt_id, tenant_id, job_id, total_cogs_micros,
                    allotted_revenue_micros, gross_margin_bps,
                    receipt_json, signature_hex, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signed.receipt_id,
                    signed.tenant_id,
                    signed.job_id,
                    int(signed.total_cogs_micros),
                    int(signed.allotted_revenue_micros),
                    int(signed.gross_margin_bps),
                    receipt_json,
                    signed.signature_hex,
                    signed.created_at,
                ),
            )
            conn.execute("COMMIT;")
        except CostAnomalyNotFoundError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        return signed

    def get_unit_economics_receipt(self, tenant_id: str, receipt_id: str) -> UnitEconomicsReceipt:
        t_id = self._clean_id(tenant_id, "tenant_id")
        r_id = self._clean_id(receipt_id, "receipt_id")
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT tenant_id, total_cogs_micros, allotted_revenue_micros,
                       gross_margin_bps, receipt_json, signature_hex
                FROM unit_economics_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (r_id, t_id),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise CostAnomalyNotFoundError(f"UnitEconomicsReceipt '{r_id}' not found.")

        try:
            loaded = UnitEconomicsReceipt.model_validate(json.loads(str(row["receipt_json"])))
        except Exception as exc:
            raise CostAnomalyValidationError(f"Corrupted receipt_json in SQLite: {exc}") from exc

        if (
            loaded.total_cogs_micros != int(row["total_cogs_micros"])
            or loaded.allotted_revenue_micros != int(row["allotted_revenue_micros"])
            or loaded.gross_margin_bps != int(row["gross_margin_bps"])
            or loaded.signature_hex != str(row["signature_hex"])
        ):
            raise CostAnomalyValidationError(f"Persisted column tamper detected on UnitEconomicsReceipt '{r_id}'.")

        verify_unit_economics_receipt(loaded, signing_secret=self._signing_key)
        return loaded
