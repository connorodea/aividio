"""Unified tenant spend ledger, per-plan USD cap enforcement, and spend summary.

Routes provider reservations (`entry_kind="provider"`), conversational agent LLM calls
(`entry_kind="agent"`), and priced Studio operations (`entry_kind="studio"`) through one
shared `agent_ledger` enforcement plane so a tenant cannot bypass monthly USD caps by
switching endpoints.

No fixed prices are hardcoded: per-plan monthly USD ceilings and Studio unit prices are
read strictly from server config (`VS_SPEND_CAP_<PLAN>_MONTHLY_USD`, `VS_STUDIO_USD_PER_*`)
and reported as `null` with an explanatory `reason` when unconfigured. Hard blocking vs
soft-warning is controlled by `VS_SPEND_CAP_MODE` (`"warn"` default, `"enforce"` for HTTP 429).
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any, NoReturn

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from video_studio.agent import costs as agent_costs
from video_studio.api_errors import APIError
from video_studio.config import Settings
from video_studio.db import AgentLedgerEntry, StudioUsage, Tenant, utcnow
from video_studio.observability import audit
from video_studio.providers.budget import MICROS, PROVIDER_ENTRY_KIND, to_micros_ceil
from video_studio.quotas import PLANS, check_spend_cap

log = logging.getLogger(__name__)

AGENT_ENTRY_KIND = "agent"
STUDIO_ENTRY_KIND = "studio"
UNIFIED_ENTRY_KINDS: tuple[str, ...] = (PROVIDER_ENTRY_KIND, AGENT_ENTRY_KIND, STUDIO_ENTRY_KIND)

STUDIO_RATE_CONFIG: dict[str, tuple[str, str]] = {
    "tts_chars": ("studio_usd_per_tts_char", "VS_STUDIO_USD_PER_TTS_CHAR"),
    "images": ("studio_usd_per_image", "VS_STUDIO_USD_PER_IMAGE"),
    "animated_minutes": ("studio_usd_per_animated_minute", "VS_STUDIO_USD_PER_ANIMATED_MINUTE"),
    "renders": ("studio_usd_per_render", "VS_STUDIO_USD_PER_RENDER"),
    "media_minutes": ("studio_usd_per_media_minute", "VS_STUDIO_USD_PER_MEDIA_MINUTE"),
}


class TenantSpendCapExceeded(Exception):
    """A tenant's unified monthly USD spend cap would be exceeded under hard enforcement."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: int,
        used_usd: float,
        cap_usd: float,
        plan: str,
        operation: str = "",
    ) -> None:
        super().__init__(message)
        self.retry_after_s = max(1, int(retry_after_s))
        self.used_usd = used_usd
        self.cap_usd = cap_usd
        self.plan = plan
        self.operation = operation


@dataclass(frozen=True, slots=True)
class SpendCheckResult:
    """Outcome of checking a tenant against the unified monthly USD spend cap."""

    allowed: bool
    mode: str
    plan: str
    cap_usd: float | None
    cap_reason: str | None
    used_usd: float
    over_cap: bool
    warned: bool = False
    retry_after_s: int | None = None


def raise_spend_cap_http_error(exc: TenantSpendCapExceeded) -> NoReturn:
    """Translate a unified spend-cap denial into the uniform #375 HTTP 429 error envelope."""
    raise APIError(
        status_code=429,
        message=str(exc),
        code="quota_exceeded",
        retryable=True,
        details={
            "scope": "tenant_monthly_spend",
            "plan": exc.plan,
            "used_usd": exc.used_usd,
            "cap_usd": exc.cap_usd,
            "operation": exc.operation or None,
            "retry_after_s": exc.retry_after_s,
        },
        headers={"Retry-After": str(exc.retry_after_s)},
    ) from exc


def any_spend_cap_configured(settings: Settings) -> bool:
    """Return True when any plan has a configured unified monthly USD spend cap."""
    if (
        settings.spend_cap_free_monthly_usd is not None
        or settings.spend_cap_creator_monthly_usd is not None
        or settings.spend_cap_pro_monthly_usd is not None
        or settings.spend_cap_business_monthly_usd is not None
    ):
        return True
    return any(plan.monthly_spend_cap_usd is not None for plan in PLANS.values())


def plan_spend_cap_usd(settings: Settings, plan_name: str) -> tuple[float | None, str | None]:
    """Resolve the unified monthly USD spend cap for `plan_name` strictly from config/plan.

    Returns `(cap_usd, None)` when configured, or `(None, reason)` when unconfigured.
    """
    plan = PLANS.get(plan_name, PLANS["free"])
    by_plan = {
        "free": settings.spend_cap_free_monthly_usd,
        "creator": settings.spend_cap_creator_monthly_usd,
        "pro": settings.spend_cap_pro_monthly_usd,
        "business": settings.spend_cap_business_monthly_usd,
    }
    configured = by_plan.get(plan.name)
    if configured is not None:
        return float(configured), None
    if plan.monthly_spend_cap_usd is not None:
        return float(plan.monthly_spend_cap_usd), None
    env_var = f"VS_SPEND_CAP_{plan.name.upper()}_MONTHLY_USD"
    return None, f"no monthly spend cap configured for plan '{plan.name}'; set {env_var}"


def cpu_ops_limit(settings: Settings, plan_name: str) -> int:
    """Resolve the max concurrent synchronous CPU-heavy subprocesses for `plan_name`."""
    plan = PLANS.get(plan_name, PLANS["free"])
    overrides = {
        "free": settings.cpu_ops_free_max,
        "creator": settings.cpu_ops_creator_max,
        "pro": settings.cpu_ops_pro_max,
        "business": settings.cpu_ops_business_max,
    }
    override = overrides.get(plan.name)
    return max(1, int(override if override is not None else plan.max_concurrent_cpu_ops))


def studio_unit_price_usd(settings: Settings, kind: str) -> tuple[float | None, str | None]:
    """Return configured unit USD price for a Studio usage kind, or `(None, reason)`."""
    spec = STUDIO_RATE_CONFIG.get(kind)
    if spec is None:
        return None, f"unknown studio usage kind '{kind}'"
    attr, env_name = spec
    rate = getattr(settings, attr, None)
    if rate is None:
        return None, f"unit price not configured for studio '{kind}'; set {env_name}"
    return float(rate), None


def studio_charge_usd(settings: Settings, kind: str, quantity: float) -> tuple[float | None, str | None]:
    """Compute USD cost for `quantity` of a Studio usage kind from config, or `(None, reason)`."""
    if quantity <= 0:
        return 0.0, None
    rate, reason = studio_unit_price_usd(settings, kind)
    if rate is None:
        return None, reason
    exact = Decimal(str(rate)) * Decimal(str(quantity))
    micros = int((exact * MICROS).to_integral_value(rounding=ROUND_CEILING))
    return round(micros / MICROS, 6), None


def _is_postgres(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _unified_lock_key(tenant_id: uuid.UUID) -> int:
    digest = hashlib.blake2b(b"vs-unified-spend:" + tenant_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def lock_tenant_spend(db: Session, tenant_id: uuid.UUID) -> None:
    """Serialize unified tenant spend checks across provider, agent, and studio calls on Postgres."""
    if not _is_postgres(db):
        return
    db.execute(select(func.pg_advisory_xact_lock(_unified_lock_key(tenant_id))))


def _charged_expr() -> ColumnElement[int]:
    entry = AgentLedgerEntry
    return func.coalesce(
        func.sum(
            case(
                (entry.state == "settled", entry.actual_micros),
                (entry.state == "released", 0),
                else_=entry.reserved_micros,
            )
        ),
        0,
    )


def tenant_unified_charged_micros(
    db: Session,
    tenant_id: uuid.UUID,
    now: datetime,
    *,
    month: str | None = None,
) -> int:
    """Sum charged micros across provider, agent, and studio ledger rows for `tenant_id` in one UTC month."""
    start, end = agent_costs.month_range(month, now)
    return int(
        db.scalar(
            select(_charged_expr()).where(
                AgentLedgerEntry.tenant_id == tenant_id,
                AgentLedgerEntry.entry_kind.in_(UNIFIED_ENTRY_KINDS),
                AgentLedgerEntry.created_at >= start,
                AgentLedgerEntry.created_at < end,
            )
        )
        or 0
    )


def _tenant_plan_name(db: Session, tenant_id: uuid.UUID) -> str:
    tenant = db.get(Tenant, tenant_id)
    return tenant.plan if tenant is not None else "free"


def check_unified_cap_in_session(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    requested_micros: int = 0,
    operation: str = "",
    now: datetime | None = None,
    lock: bool = False,
) -> SpendCheckResult:
    """Evaluate a tenant's unified monthly USD spend against its configured plan cap.

    In `enforce` mode, raises `TenantSpendCapExceeded` when the cap is reached or would be
    exceeded. In `warn` mode, logs an audit warning and returns `allowed=True, over_cap=True, warned=True`.
    """
    cur = now or utcnow()
    if lock:
        lock_tenant_spend(db, tenant_id)
    plan_name = _tenant_plan_name(db, tenant_id)
    cap_usd, cap_reason = plan_spend_cap_usd(settings, plan_name)
    used_micros = tenant_unified_charged_micros(db, tenant_id, cur)
    used_usd = round(used_micros / MICROS, 6)
    if cap_usd is None:
        return SpendCheckResult(
            allowed=True,
            mode=settings.spend_cap_mode,
            plan=plan_name,
            cap_usd=None,
            cap_reason=cap_reason,
            used_usd=used_usd,
            over_cap=False,
        )

    from video_studio.billing import active_credit_balance

    topup_micros = int(active_credit_balance(db, tenant_id, now=cur)["ai_allowance_micros"])
    cap_micros = to_micros_ceil(cap_usd) + topup_micros
    effective_cap_usd = round(cap_micros / MICROS, 6)
    exceeded = (used_micros + requested_micros > cap_micros) if requested_micros > 0 else (used_micros >= cap_micros)
    if not exceeded:
        return SpendCheckResult(
            allowed=True,
            mode=settings.spend_cap_mode,
            plan=plan_name,
            cap_usd=effective_cap_usd,
            cap_reason=None,
            used_usd=used_usd,
            over_cap=False,
        )

    decision = check_spend_cap(
        effective_cap_usd,
        used_micros / MICROS,
        cur,
        requested_usd=requested_micros / MICROS,
    )
    retry_after_s = decision.retry_after_s or 60
    reason = decision.reason or f"monthly spend quota exceeded (${used_usd:.6f} of ${effective_cap_usd:.4f} USD)"

    if settings.spend_cap_mode == "enforce":
        audit(
            "spend_cap.exceeded",
            tenant_id=str(tenant_id),
            plan=plan_name,
            operation=operation,
            used_usd=used_usd,
            cap_usd=effective_cap_usd,
        )
        raise TenantSpendCapExceeded(
            reason,
            retry_after_s=retry_after_s,
            used_usd=used_usd,
            cap_usd=effective_cap_usd,
            plan=plan_name,
            operation=operation,
        )

    audit(
        "spend_cap.soft_warn",
        tenant_id=str(tenant_id),
        plan=plan_name,
        operation=operation,
        used_usd=used_usd,
        cap_usd=effective_cap_usd,
    )
    log.warning(
        "tenant %s exceeded monthly spend cap (mode=warn): used=$%.6f cap=$%.4f op=%s",
        tenant_id,
        used_usd,
        effective_cap_usd,
        operation,
    )
    return SpendCheckResult(
        allowed=True,
        mode="warn",
        plan=plan_name,
        cap_usd=effective_cap_usd,
        cap_reason=None,
        used_usd=used_usd,
        over_cap=True,
        warned=True,
        retry_after_s=retry_after_s,
    )


def require_spend_capacity(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    requested_usd: float = 0.0,
    operation: str = "",
    now: datetime | None = None,
    rollback_on_deny: bool = False,
) -> SpendCheckResult:
    """HTTP-layer gate: raise uniform #375 HTTP 429 `quota_exceeded` when unified spend cap is exhausted."""
    requested_micros = to_micros_ceil(requested_usd) if requested_usd > 0 else 0
    try:
        return check_unified_cap_in_session(
            db,
            settings,
            tenant_id,
            requested_micros=requested_micros,
            operation=operation,
            now=now,
            lock=False,
        )
    except TenantSpendCapExceeded as exc:
        if rollback_on_deny:
            db.rollback()
        raise_spend_cap_http_error(exc)


def record_studio_ledger_entries(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    charges: list[dict[str, Any]],
    job_id: uuid.UUID | None,
    project_id: uuid.UUID | None = None,
    *,
    now: datetime | None = None,
) -> list[AgentLedgerEntry]:
    """Record priced Studio usage rows into the unified `agent_ledger` (`entry_kind="studio"`).

    Idempotent per `(tenant_id, job_id, kind)`. Unpriced kinds (where the corresponding
    `VS_STUDIO_USD_PER_*` setting is None) are skipped rather than inventing fixed prices.
    """
    cur = now or utcnow()
    created: list[AgentLedgerEntry] = []
    for item in charges:
        kind = str(item.get("kind") or "")
        quantity = float(item.get("quantity") or 0.0)
        if not kind or quantity <= 0:
            continue
        usd, _reason = studio_charge_usd(settings, kind, quantity)
        if usd is None or usd <= 0:
            continue
        micros = to_micros_ceil(usd)
        idem_key = f"studio:{job_id}:{kind}"[:160] if job_id is not None else None
        if idem_key is not None:
            exists = db.scalar(
                select(AgentLedgerEntry.id).where(
                    AgentLedgerEntry.tenant_id == tenant_id,
                    AgentLedgerEntry.idempotency_key == idem_key,
                )
            )
            if exists is not None:
                continue
        entry = AgentLedgerEntry(
            entry_kind=STUDIO_ENTRY_KIND,
            tenant_id=tenant_id,
            job_id=job_id,
            state="settled",
            provider="studio",
            operation=f"studio:{kind}"[:128],
            idempotency_key=idem_key,
            model=kind[:100],
            price_version="studio-config-v1",
            reserved_micros=micros,
            actual_micros=micros,
            provider_meta={
                "kind": kind,
                "quantity": quantity,
                "unit": item.get("unit"),
                "project_id": str(project_id) if project_id else None,
            },
            attempts=1,
            created_at=cur,
            updated_at=cur,
            settled_at=cur,
        )
        db.add(entry)
        created.append(entry)
    return created


def _source_bucket(entries: list[AgentLedgerEntry]) -> dict[str, Any]:
    settled = [e for e in entries if e.state == "settled"]
    reserved = [e for e in entries if e.state == "reserved"]
    uncertain = [e for e in entries if e.state == "uncertain"]
    settled_micros = sum(int(e.actual_micros or 0) for e in settled)
    reserved_micros = sum(int(e.reserved_micros) for e in reserved)
    uncertain_micros = sum(int(e.reserved_micros) for e in uncertain)
    charged_micros = settled_micros + reserved_micros + uncertain_micros
    return {
        "settled_usd": round(settled_micros / MICROS, 6),
        "reserved_usd": round(reserved_micros / MICROS, 6),
        "uncertain_usd": round(uncertain_micros / MICROS, 6),
        "charged_usd": round(charged_micros / MICROS, 6),
        "entries": len(entries),
        "unresolved": len(reserved) + len(uncertain),
    }


def account_spend_summary(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    month: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate provider, agent, and studio spend vs the tenant's plan spend cap for one UTC month."""
    from video_studio.compute_quota import active_cpu_ops

    cur = now or utcnow()
    start, end = agent_costs.month_range(month, cur)
    plan_name = _tenant_plan_name(db, tenant_id)
    cap_usd, cap_reason = plan_spend_cap_usd(settings, plan_name)

    entries = list(
        db.execute(
            select(AgentLedgerEntry).where(
                AgentLedgerEntry.tenant_id == tenant_id,
                AgentLedgerEntry.entry_kind.in_(UNIFIED_ENTRY_KINDS),
                AgentLedgerEntry.created_at >= start,
                AgentLedgerEntry.created_at < end,
            )
        ).scalars()
    )
    by_kind: dict[str, list[AgentLedgerEntry]] = {k: [] for k in UNIFIED_ENTRY_KINDS}
    for entry in entries:
        by_kind.setdefault(entry.entry_kind, []).append(entry)

    provider_bucket = _source_bucket(by_kind[PROVIDER_ENTRY_KIND])
    agent_bucket = _source_bucket(by_kind[AGENT_ENTRY_KIND])
    studio_bucket = _source_bucket(by_kind[STUDIO_ENTRY_KIND])

    # Include monthly raw studio_usage quantities and surface any unpriced kinds honestly (null + reason).
    studio_rows = db.execute(
        select(StudioUsage.kind, StudioUsage.unit, func.sum(StudioUsage.quantity))
        .where(
            StudioUsage.tenant_id == tenant_id,
            StudioUsage.created_at >= start,
            StudioUsage.created_at < end,
        )
        .group_by(StudioUsage.kind, StudioUsage.unit)
    ).all()
    usage_totals: dict[str, dict[str, Any]] = {}
    unpriced_kinds: list[dict[str, Any]] = []
    for kind, unit, raw_qty in studio_rows:
        qty = round(float(raw_qty or 0.0), 4)
        unit_price, reason = studio_unit_price_usd(settings, kind)
        estimated_usd, _ = studio_charge_usd(settings, kind, qty)
        usage_totals[kind] = {
            "unit": unit,
            "quantity": qty,
            "unit_price_usd": unit_price,
            "estimated_usd": estimated_usd,
            "reason": reason,
        }
        if unit_price is None and qty > 0:
            unpriced_kinds.append(
                {
                    "kind": kind,
                    "unit": unit,
                    "quantity": qty,
                    "estimated_usd": None,
                    "reason": reason,
                }
            )
    studio_bucket["usage"] = usage_totals
    studio_bucket["unpriced_kinds"] = unpriced_kinds

    total_settled_micros = sum(int(e.actual_micros or 0) for e in entries if e.state == "settled")
    total_reserved_micros = sum(int(e.reserved_micros) for e in entries if e.state == "reserved")
    total_uncertain_micros = sum(int(e.reserved_micros) for e in entries if e.state == "uncertain")
    total_charged_micros = total_settled_micros + total_reserved_micros + total_uncertain_micros
    total_charged_usd = round(total_charged_micros / MICROS, 6)

    if cap_usd is not None:
        from video_studio.billing import active_credit_balance

        topup_micros = int(active_credit_balance(db, tenant_id, now=cur)["ai_allowance_micros"])
        cap_micros = to_micros_ceil(cap_usd) + topup_micros
        effective_cap_usd = round(cap_micros / MICROS, 6)
        remaining_usd: float | None = round(max(0, cap_micros - total_charged_micros) / MICROS, 6)
        utilization_pct: float | None = (
            round((total_charged_usd / effective_cap_usd) * 100.0, 2)
            if effective_cap_usd > 0
            else (100.0 if total_charged_micros > 0 else 0.0)
        )
        over_cap = total_charged_micros >= cap_micros
    else:
        remaining_usd = None
        utilization_pct = None
        over_cap = False

    max_cpu = cpu_ops_limit(settings, plan_name)
    active_cpu = active_cpu_ops(tenant_id, settings=settings)

    return {
        "tenant_id": str(tenant_id),
        "plan": plan_name,
        "month": start.strftime("%Y-%m"),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "enforcement_mode": settings.spend_cap_mode,
        "cap": {
            "monthly_usd": cap_usd,
            "reason": cap_reason,
            "provider_cap_usd": settings.provider_tenant_monthly_budget_usd,
            "agent_cap_usd": settings.agent_tenant_monthly_budget_usd,
        },
        "totals": {
            "settled_usd": round(total_settled_micros / MICROS, 6),
            "reserved_usd": round(total_reserved_micros / MICROS, 6),
            "uncertain_usd": round(total_uncertain_micros / MICROS, 6),
            "charged_usd": total_charged_usd,
            "remaining_usd": remaining_usd,
            "utilization_pct": utilization_pct,
            "over_cap": over_cap,
            "blocked": bool(over_cap and settings.spend_cap_mode == "enforce"),
        },
        "sources": {
            "provider": provider_bucket,
            "agent": agent_bucket,
            "studio": studio_bucket,
        },
        "compute_quota": {
            "max_concurrent_cpu_ops": max_cpu,
            "active_cpu_ops": active_cpu,
        },
    }
