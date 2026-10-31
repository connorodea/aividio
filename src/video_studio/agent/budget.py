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
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from video_studio.config import Settings
from video_studio.db import AgentLedgerEntry, session_scope, utcnow

_LOCK_KEY = 0x5653_4147  # "VSAG": serializes every reservation in this deployment.
MICROS = 1_000_000


class BudgetRefused(Exception):
    """Not enough budget is left for this call. str() is safe to show the tenant."""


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
    query = select(_charged()).where(AgentLedgerEntry.created_at >= month_start(now))
    if tenant_id is not None:
        query = query.where(AgentLedgerEntry.tenant_id == tenant_id)
    return int(db.scalar(query))


def run_charged_micros(db: Session, run_id: uuid.UUID) -> int:
    return int(db.scalar(select(_charged()).where(AgentLedgerEntry.run_id == run_id)))


def reserve(settings: Settings, tenant_id: uuid.UUID, run_id: uuid.UUID, amount: int) -> uuid.UUID:
    """Commit a reservation for one call and return its entry, or raise BudgetRefused. Nothing is held on refusal."""
    now = utcnow()
    with session_scope() as db:
        db.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))
        if run_charged_micros(db, run_id) + amount > to_micros(settings.agent_max_usd_per_run):
            raise BudgetRefused("this request reached its spending limit")
        if spent_micros(db, now) + amount > to_micros(settings.agent_monthly_budget_usd):
            raise BudgetRefused("the agent's monthly budget is used up")
        tenant_cap = settings.agent_tenant_monthly_budget_usd
        if tenant_cap is not None and spent_micros(db, now, tenant_id) + amount > to_micros(tenant_cap):
            raise BudgetRefused("your account's monthly agent budget is used up")
        entry = AgentLedgerEntry(
            tenant_id=tenant_id,
            run_id=run_id,
            model=settings.agent_model,
            price_version=settings.agent_price_version,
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
