"""The agent's Claude budget. Money is whole millionths of a dollar, so sums never drift.

Every model call reserves its largest possible charge first, in its own committed transaction, under one
Postgres advisory lock: concurrent workers cannot together reserve past the cap. Spend is summed from the ledger,
so there is no counter to drift. A reservation only shrinks once the provider's usage is known. A call whose outcome is
unknown stays charged at the reserved amount, which fails closed.
"""

import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from video_studio.config import Settings
from video_studio.db import AgentLedgerEntry, Tenant, session_scope, utcnow

_LOCK_KEY = 0x5653_4147  # "VSAG": serializes every reservation in this deployment.
MICROS = 1_000_000


class ReconcileRefused(Exception):
    """This entry's charge is already known, or its call may still be running. str() is safe to print."""


class BudgetRefused(Exception):
    """Not enough budget is left for this call. str() is safe to show the tenant."""


class CallLimitReached(BudgetRefused):
    """The agent run has reached its per-run model call cap."""


class TenantSpendCapRefused(BudgetRefused):
    """Unified monthly USD spend cap for this tenant's plan has been reached."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: int,
        used_usd: float,
        cap_usd: float,
        plan: str,
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.used_usd = used_usd
        self.cap_usd = cap_usd
        self.plan = plan


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


def to_micros(usd: float) -> int:
    return int(Decimal(str(usd)) * MICROS)


def _cost(tokens: int, usd_per_mtok: float) -> Decimal:
    # usd per million tokens is the same number as micros per token.
    return tokens * Decimal(str(usd_per_mtok))


def cost_micros(settings: Settings, usage: Usage) -> int:
    """What the provider's price list charges for this usage, rounded up to a whole micro."""
    if settings.agent_provider == "ollama":
        return 0
    prompt = usage.input_tokens + usage.cache_write_tokens + usage.cache_read_tokens
    s, long = settings, prompt > settings.agent_long_prompt_tokens
    total = (
        _cost(usage.input_tokens, s.agent_long_input_usd_per_mtok if long else s.agent_input_usd_per_mtok)
        + _cost(usage.output_tokens, s.agent_long_output_usd_per_mtok if long else s.agent_output_usd_per_mtok)
        + _cost(
            usage.cache_write_tokens,
            s.agent_long_cache_write_usd_per_mtok if long else s.agent_cache_write_usd_per_mtok,
        )
        + _cost(
            usage.cache_read_tokens, s.agent_long_cache_read_usd_per_mtok if long else s.agent_cache_read_usd_per_mtok
        )
    )
    return int(total.to_integral_value(rounding=ROUND_CEILING))


def estimate_prompt_tokens(payload: object) -> int:
    """An estimate above the real count: tokens average more than two UTF-8 bytes each."""
    return math.ceil(len(json.dumps(payload, ensure_ascii=False).encode()) / 2)


def reservation_micros(settings: Settings, prompt_tokens: int) -> int:
    """The most this call can cost: all of the prompt at the dearer cache-write price, and the full output limit."""
    if settings.agent_provider == "ollama":
        return 0
    dearest = max(settings.agent_input_usd_per_mtok, settings.agent_cache_write_usd_per_mtok)
    worst = _cost(prompt_tokens, dearest) + _cost(settings.agent_max_output_tokens, settings.agent_output_usd_per_mtok)
    return int(worst.to_integral_value(rounding=ROUND_CEILING))


def _charged() -> ColumnElement[int]:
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


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def spent_micros(db: Session, now: datetime, tenant_id: uuid.UUID | None = None) -> int:
    """Charged this calendar month, for the deployment or one tenant, counting open and uncertain reservations."""
    query = select(_charged()).where(
        AgentLedgerEntry.entry_kind == "agent",
        AgentLedgerEntry.created_at >= month_start(now),
    )
    if tenant_id is not None:
        query = query.where(AgentLedgerEntry.tenant_id == tenant_id)
    return int(db.scalar(query))


def run_charged_micros(db: Session, run_id: uuid.UUID) -> int:
    return int(
        db.scalar(
            select(_charged()).where(
                AgentLedgerEntry.entry_kind == "agent",
                AgentLedgerEntry.run_id == run_id,
            )
        )
    )


def reserve(settings: Settings, tenant_id: uuid.UUID, run_id: uuid.UUID | None, amount: int) -> uuid.UUID:
    """Commit a reservation for one call and return its entry, or raise BudgetRefused. Nothing is held on refusal."""
    now = utcnow()
    with session_scope() as db:
        db.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))
        db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()).scalar_one_or_none()
        if run_id is not None:
            calls = db.scalar(
                select(func.count())
                .select_from(AgentLedgerEntry)
                .where(AgentLedgerEntry.entry_kind == "agent", AgentLedgerEntry.run_id == run_id)
            )
            if int(calls or 0) >= settings.agent_max_calls_per_run:
                raise CallLimitReached("this request reached its model call limit")
        run_charged = run_charged_micros(db, run_id) if run_id is not None else 0
        if amount and run_charged + amount > to_micros(settings.agent_max_usd_per_run):
            raise BudgetRefused("this request reached its spending limit")
        if amount and spent_micros(db, now) + amount > to_micros(settings.agent_monthly_budget_usd):
            raise BudgetRefused("the agent's monthly budget is used up")
        tenant_cap = settings.agent_tenant_monthly_budget_usd
        if amount and tenant_cap is not None and spent_micros(db, now, tenant_id) + amount > to_micros(tenant_cap):
            raise BudgetRefused("your account's monthly agent budget is used up")
        if amount:
            from video_studio.spend import TenantSpendCapExceeded, check_unified_cap_in_session

            try:
                check_unified_cap_in_session(
                    db,
                    settings,
                    tenant_id,
                    requested_micros=amount,
                    operation="agent.model_call",
                    now=now,
                    lock=False,
                )
            except TenantSpendCapExceeded as exc:
                raise TenantSpendCapRefused(
                    str(exc),
                    retry_after_s=exc.retry_after_s,
                    used_usd=exc.used_usd,
                    cap_usd=exc.cap_usd,
                    plan=exc.plan,
                ) from exc
        entry = AgentLedgerEntry(
            entry_kind="agent",
            tenant_id=tenant_id,
            run_id=run_id,
            model=settings.agent_model_id,
            price_version=settings.agent_rate_card,
            reserved_micros=amount,
        )
        db.add(entry)
        db.flush()
        return entry.id


def settle(settings: Settings, entry_id: uuid.UUID, usage: Usage, provider_message_id: str | None) -> int:
    """Record the provider's usage and return the charge, which replaces the reservation."""
    actual = cost_micros(settings, usage)
    with session_scope() as db:
        entry = db.get(AgentLedgerEntry, entry_id)
        entry.state, entry.actual_micros, entry.settled_at = "settled", actual, utcnow()
        entry.input_tokens, entry.output_tokens = usage.input_tokens, usage.output_tokens
        entry.cache_write_tokens, entry.cache_read_tokens = usage.cache_write_tokens, usage.cache_read_tokens
        entry.provider_message_id = provider_message_id
    return actual


def release(entry_id: uuid.UUID, note: str) -> None:
    """The provider refused the call before doing any work, so it costs nothing."""
    with session_scope() as db:
        entry = db.get(AgentLedgerEntry, entry_id)
        entry.state, entry.actual_micros, entry.settled_at, entry.note = "released", 0, utcnow(), note[:100]


def mark_uncertain(entry_id: uuid.UUID, note: str, provider_message_id: str | None = None) -> None:
    """The charge is unknown, so the reservation keeps counting until someone reconciles it."""
    with session_scope() as db:
        entry = db.get(AgentLedgerEntry, entry_id)
        entry.state, entry.note, entry.provider_message_id = "uncertain", note[:100], provider_message_id


def _open_cutoff(settings: Settings, now: datetime) -> datetime:
    # The same margin that closes a dead run: a reservation this old has no live call behind it.
    return now - timedelta(seconds=2 * settings.agent_max_run_seconds)


def unresolved(settings: Settings, db: Session, now: datetime) -> list[AgentLedgerEntry]:
    """Every entry whose charge nobody knows, oldest first. Each keeps counting against the cap until reconciled."""
    entry = AgentLedgerEntry
    query = select(entry).where(
        entry.entry_kind == "agent",
        or_(
            entry.state == "uncertain", and_(entry.state == "reserved", entry.created_at < _open_cutoff(settings, now))
        ),
    )
    return list(db.execute(query.order_by(entry.created_at)).scalars())


def reconcile(settings: Settings, entry_id: uuid.UUID, actual: int, note: str) -> None:
    """An operator read the real charge from the provider's console (0 if it did not bill) and records it."""
    if actual < 0:
        raise ReconcileRefused("the charge cannot be negative")
    now = utcnow()
    with session_scope() as db:
        entry = db.execute(select(AgentLedgerEntry).where(AgentLedgerEntry.id == entry_id).with_for_update()).scalar()
        if entry is None:
            raise ReconcileRefused("no such ledger entry")
        if entry.state not in ("uncertain", "reserved"):
            raise ReconcileRefused(f"this entry is already {entry.state}")
        if entry.state == "reserved" and entry.created_at >= _open_cutoff(settings, now):
            raise ReconcileRefused("this call may still be running; try again later")
        entry.state, entry.actual_micros, entry.settled_at = "settled", actual, now
        entry.note = f"reconciled: {note}"[:100]
