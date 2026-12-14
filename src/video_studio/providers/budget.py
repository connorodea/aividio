"""Persistent per-job and per-tenant USD budget, canonical model pricing, reservations, and reconciliation.

Extends the existing `CostBudget` and shares the existing `agent_ledger` table (`entry_kind="provider"`) and
`video_studio.agent.budget` money primitives (`MICROS`, `month_start`, `ReconcileRefused`) — no parallel cost table.
Also serves as the single source of truth for paid AI media spend caps, canonical model pricing (`MODEL_PRICING`,
`estimate_model_cost`), and file-ledger reservations across Replicate, fal.ai, and generative media tools
(`video_studio.tools.generative`).

Every paid provider call follows a crash-safe lifecycle:
1. `reserve()` commits a `reserved` row under DB locks before any external HTTP call leaves the process.
   Concurrent workers sharing a job or tenant cap are serialized by Postgres advisory + row locks (`FOR UPDATE`).
2. `record_request()` persists the external `provider_request_id` (and status/result URLs) as soon as the provider
   accepts the call, before polling or downloading.
3. `settle()` records the confirmed actual charge (`state="settled"`), replacing the worst-case reservation.
4. `release()` zeros out a reservation (`state="released"`) ONLY when the provider refused work before billing.
5. `mark_uncertain()` leaves `reserved_micros` counting fail-closed until reconciled.
6. On retries or worker restarts, calling `reserve()` with the same `(tenant_id, idempotency_key)` reuses the
   existing reservation instead of double-reserving or double-billing; `reconcile_reservation()` resolves unknown
   outcomes against the provider before any retry can bill again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from video_studio.agent import budget as agent_budget
from video_studio.agent import costs as agent_costs
from video_studio.config import Settings
from video_studio.db import AgentLedgerEntry, Job, Tenant, session_scope, utcnow
from video_studio.observability import (
    audit,
    provider_budget_overage_usd_total,
    provider_budget_overages_total,
)
from video_studio.providers.base import MediaProvider, MediaResult, ProviderError

MICROS = agent_budget.MICROS
ReconcileRefused = agent_budget.ReconcileRefused
month_start = agent_budget.month_start

PROVIDER_ENTRY_KIND = "provider"
_PROVIDER_GLOBAL_LOCK_KEY = 0x5653_5042  # "VSPB": deployment-wide provider cap lock key

RequestStatus = Literal["reserved", "settled", "released", "uncertain"]

# Canonical per-model pricing table (USD per unit). Single source of truth for paid media tools & providers.
MODEL_PRICING: dict[str, dict[str, Any]] = {
    "fal:fal-ai/flux-pro/v1/fill": {"unit": "megapixel", "unit_price_usd": 0.05},
    "replicate:black-forest-labs/flux-fill-pro": {"unit": "megapixel", "unit_price_usd": 0.05},
    "replicate:allenhooo/lama": {"unit": "run", "unit_price_usd": 0.002},
    "fal:fal-ai/wan-vace-14b/inpainting": {"unit": "second", "unit_price_usd": 0.08},
    "replicate:wan-video/wan-2.1-vace": {"unit": "second", "unit_price_usd": 0.08},
    "fal:fal-ai/veed/fabric-1.0": {
        "unit": "second",
        "unit_price_usd": 0.08,
        "by_resolution": {"480p": 0.08, "720p": 0.15},
    },
    "replicate:wan-video/wan-2.2-s2v": {"unit": "second", "unit_price_usd": 0.10},
    "replicate:vaibhavs10/incredibly-fast-whisper:c6433aab18b7318bbae316495f1a097fc067deef7d59dc2f33e45077ae5956c7": {
        "unit": "compute_second",
        "unit_price_usd": 0.000975,
        "hardware": "nvidia-l40s",
    },
    "openai:dall-e-3": {
        "unit": "image",
        "unit_price_usd": 0.08,
        "by_resolution": {
            "1024x1024": 0.04,
            "1024x1024:standard": 0.04,
            "1024x1024:hd": 0.08,
            "1792x1024": 0.08,
            "1792x1024:standard": 0.08,
            "1792x1024:hd": 0.12,
            "1024x1792": 0.08,
            "1024x1792:standard": 0.08,
            "1024x1792:hd": 0.12,
        },
    },
    "openai:gpt-image-1": {
        "unit": "image",
        "unit_price_usd": 0.042,
        "by_resolution": {
            "1024x1024": 0.042,
            "1024x1536": 0.063,
            "1536x1024": 0.063,
            "1024x1024:low": 0.011,
            "1024x1536:low": 0.016,
            "1536x1024:low": 0.016,
            "1024x1024:medium": 0.042,
            "1024x1536:medium": 0.063,
            "1536x1024:medium": 0.063,
            "1024x1024:auto": 0.042,
            "1024x1536:auto": 0.063,
            "1536x1024:auto": 0.063,
            "1024x1024:high": 0.167,
            "1024x1536:high": 0.25,
            "1536x1024:high": 0.25,
        },
    },
    "openai:gpt-image-1-mini": {
        "unit": "image",
        "unit_price_usd": 0.011,
        "by_resolution": {
            "1024x1024": 0.011,
            "1024x1536": 0.016,
            "1536x1024": 0.016,
            "1024x1024:low": 0.005,
            "1024x1536:low": 0.006,
            "1536x1024:low": 0.006,
            "1024x1024:medium": 0.011,
            "1024x1536:medium": 0.016,
            "1536x1024:medium": 0.016,
            "1024x1024:auto": 0.011,
            "1024x1536:auto": 0.016,
            "1536x1024:auto": 0.016,
            "1024x1024:high": 0.036,
            "1024x1536:high": 0.052,
            "1536x1024:high": 0.052,
        },
    },
    "openai:tts-1": {"unit": "character", "unit_price_usd": 0.000015},
    "openai:tts-1-hd": {"unit": "character", "unit_price_usd": 0.00003},
    "openai:gpt-4o-mini-tts": {"unit": "character", "unit_price_usd": 0.000015},
    "elevenlabs:eleven_multilingual_v2": {"unit": "character", "unit_price_usd": 0.0003},
    "elevenlabs:eleven_flash_v2_5": {"unit": "character", "unit_price_usd": 0.00015},
    "elevenlabs:eleven_turbo_v2_5": {"unit": "character", "unit_price_usd": 0.00015},
    "deepgram:aura-2": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:s2.1-pro-free": {"unit": "character", "unit_price_usd": 0.0},
    "fish_audio:s3-pro-free": {"unit": "character", "unit_price_usd": 0.0},
    "fish_audio:s3-pro": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:s2-pro": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:s2.1-pro": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:drama-3": {"unit": "character", "unit_price_usd": 0.00005},
    "fish_audio:s1": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:speech-1.6": {"unit": "character", "unit_price_usd": 0.000015},
    "fish_audio:speech-1.5": {"unit": "character", "unit_price_usd": 0.000015},
    "fal:kokoro": {"unit": "character", "unit_price_usd": 0.00002},
    "fal:chatterbox": {"unit": "character", "unit_price_usd": 0.000025},
    "fal:minimax-speech": {"unit": "character", "unit_price_usd": 0.00005},
    "replicate:kokoro": {"unit": "character", "unit_price_usd": 0.00001},
    "replicate:chatterbox": {"unit": "character", "unit_price_usd": 0.000025},
    "replicate:parler-tts": {"unit": "character", "unit_price_usd": 0.000015},
    "replicate:speech-02-turbo": {"unit": "character", "unit_price_usd": 0.00005},
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class CostEstimate:
    """Pre-run cost estimate for a paid provider call; `estimated_usd` is None with `reason` when unknown."""

    estimated_usd: float | None
    provider: str
    model: str
    unit: str | None = None
    quantity: float | None = None
    unit_price_usd: float | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "estimated_usd": self.estimated_usd,
            "provider": self.provider,
            "model": self.model,
            "unit": self.unit,
            "quantity": self.quantity,
            "unit_price_usd": self.unit_price_usd,
            "reason": self.reason,
        }


def estimate_model_cost(
    provider: str,
    model: str,
    *,
    quantity: float | None,
    expected_unit: str,
    resolution: str | None = None,
    pricing_overrides: Mapping[str, dict[str, Any] | None] | None = None,
) -> CostEstimate:
    """Compute a pre-run cost estimate from canonical `MODEL_PRICING` (or optional explicit overrides)."""
    key = f"{provider}:{model}"
    table: dict[str, dict[str, Any] | None] = dict(MODEL_PRICING)
    if pricing_overrides:
        table.update(pricing_overrides)
    if key not in table or table[key] is None:
        return CostEstimate(
            estimated_usd=None,
            provider=provider,
            model=model,
            unit=expected_unit,
            quantity=quantity,
            unit_price_usd=None,
            reason=f"no pricing configured in providers.budget.MODEL_PRICING for {key!r}",
        )
    entry = table[key]
    assert entry is not None
    unit = str(entry.get("unit") or expected_unit)
    unit_price: Any = entry.get("unit_price_usd")
    by_res = entry.get("by_resolution")
    if resolution and isinstance(by_res, dict):
        if resolution in by_res:
            unit_price = by_res[resolution]
        else:
            return CostEstimate(
                estimated_usd=None,
                provider=provider,
                model=model,
                unit=unit,
                quantity=quantity,
                unit_price_usd=None,
                reason=f"no pricing configured for {key!r} at resolution {resolution!r}",
            )
    if isinstance(unit_price, bool) or not isinstance(unit_price, (int, float)) or not math.isfinite(unit_price):
        return CostEstimate(
            estimated_usd=None,
            provider=provider,
            model=model,
            unit=unit,
            quantity=quantity,
            unit_price_usd=None,
            reason=f"invalid pricing entry for {key!r}",
        )
    if unit_price < 0:
        return CostEstimate(
            estimated_usd=None,
            provider=provider,
            model=model,
            unit=unit,
            quantity=quantity,
            unit_price_usd=None,
            reason=f"negative unit price configured for {key!r}",
        )
    effective_qty = 1.0 if unit in ("run", "image") else quantity
    if effective_qty is None or not math.isfinite(effective_qty) or effective_qty < 0:
        return CostEstimate(
            estimated_usd=None,
            provider=provider,
            model=model,
            unit=unit,
            quantity=None,
            unit_price_usd=float(unit_price),
            reason=f"could not measure {unit} quantity before run for {key!r}",
        )
    estimated = round(float(effective_qty) * float(unit_price), 6)
    return CostEstimate(
        estimated_usd=estimated,
        provider=provider,
        model=model,
        unit=unit,
        quantity=round(float(effective_qty), 6),
        unit_price_usd=float(unit_price),
        reason=None,
    )


@dataclass
class GenerationRequest:
    """Persisted reservation / settlement record for a single paid provider call."""

    request_id: str
    what: str
    provider: str
    model: str
    reserved_usd: float
    status: RequestStatus = "reserved"
    settled_usd: float | None = None
    provider_request_id: str | None = None
    reason: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "what": self.what,
            "provider": self.provider,
            "model": self.model,
            "reserved_usd": self.reserved_usd,
            "settled_usd": self.settled_usd,
            "status": self.status,
            "provider_request_id": self.provider_request_id,
            "reason": self.reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GenerationRequest:
        return cls(
            request_id=str(data["request_id"]),
            what=str(data.get("what") or ""),
            provider=str(data.get("provider") or ""),
            model=str(data.get("model") or ""),
            reserved_usd=float(data.get("reserved_usd") or 0.0),
            status=data.get("status", "reserved"),
            settled_usd=float(data["settled_usd"]) if data.get("settled_usd") is not None else None,
            provider_request_id=data.get("provider_request_id"),
            reason=data.get("reason"),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )


class BudgetCapExceeded(ProviderError):
    """Aggregate per-job, per-tenant, or deployment USD cap would be exceeded."""

    def __init__(self, message: str, *, scope: str = "job") -> None:
        super().__init__(message, retryable=False)
        self.scope = scope


class BudgetConfigurationError(ProviderError):
    """Invalid persistence/locking configuration for enforced budget caps (e.g. caps enabled on SQLite)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ReservationNotFound(Exception):
    """Reservation does not exist or does not belong to this tenant."""


@dataclass(frozen=True)
class Reservation:
    """Snapshot of a persisted (or in-memory) budget reservation."""

    entry_id: uuid.UUID | None
    idempotency_key: str
    state: str
    reserved_micros: int
    actual_micros: int | None = None
    provider: str | None = None
    model: str | None = None
    operation: str | None = None
    provider_request_id: str | None = None
    provider_meta: dict[str, Any] | None = None
    attempts: int = 1
    note: str | None = None
    reused: bool = False

    @property
    def request_id(self) -> str:
        return self.idempotency_key

    @property
    def status(self) -> str:
        return self.state

    @property
    def reserved_usd(self) -> float:
        return self.reserved_micros / MICROS

    @property
    def actual_usd(self) -> float | None:
        return None if self.actual_micros is None else self.actual_micros / MICROS

    @property
    def settled_usd(self) -> float | None:
        return self.actual_usd

    @property
    def charged_micros(self) -> int:
        if self.state == "settled":
            return int(self.actual_micros or 0)
        if self.state == "released":
            return 0
        return self.reserved_micros

    @property
    def charged_usd(self) -> float:
        return self.charged_micros / MICROS

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.idempotency_key,
            "what": self.operation or "",
            "provider": self.provider or "",
            "model": self.model or "",
            "reserved_usd": self.reserved_usd,
            "settled_usd": self.actual_usd,
            "status": self.state,
            "provider_request_id": self.provider_request_id,
            "reason": self.note,
            "created_at": "",
            "updated_at": "",
        }


@dataclass(frozen=True)
class ReconcileOutcome:
    """Result of probing an external provider for an interrupted or uncertain reservation."""

    status: Literal["succeeded", "failed_unbilled", "in_progress", "unknown"]
    actual_usd: float | None = None
    provider_request_id: str | None = None
    provider_meta: dict[str, Any] | None = None
    payload: Any = None
    note: str = ""


def to_micros_ceil(usd: float | Decimal) -> int:
    """Convert non-negative USD to whole millionths of a dollar, rounding up so caps never drift under."""
    if isinstance(usd, bool):
        raise ValueError("USD amount must be numeric")
    if isinstance(usd, float) and (math.isnan(usd) or math.isinf(usd)):
        raise ValueError("USD amount must be finite")
    try:
        dec = usd if isinstance(usd, Decimal) else Decimal(str(usd))
    except InvalidOperation as exc:
        raise ValueError("invalid USD amount") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError("USD amount must be finite and non-negative")
    return int((dec * MICROS).to_integral_value(rounding=ROUND_CEILING))


def _tenant_lock_key(tenant_id: uuid.UUID) -> int:
    digest = hashlib.blake2b(b"vs-provider-budget:" + tenant_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _is_postgres(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _lock_scope(
    db: Session,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID | None,
    *,
    lock_deployment: bool,
    require_caps_lock: bool = False,
) -> None:
    """Serialize budget check+insert in deterministic order (deployment -> tenant -> job) so deadlocks cannot occur.

    Fails closed with `BudgetConfigurationError` whenever tenant or deployment caps are enabled on a non-PostgreSQL
    SQLAlchemy dialect (such as SQLite), allowing non-PostgreSQL dialects only when those caps are explicitly disabled
    for isolated unit tests.
    """
    if not _is_postgres(db):
        if require_caps_lock or lock_deployment:
            bind = db.get_bind()
            dialect = bind.dialect.name if bind is not None else "unknown"
            raise BudgetConfigurationError(
                f"persistent tenant/deployment caps require PostgreSQL advisory/row locks "
                f"(got SQLAlchemy dialect {dialect!r}); disable tenant/deployment caps for non-PostgreSQL unit tests"
            )
        return
    if lock_deployment:
        db.execute(select(func.pg_advisory_xact_lock(_PROVIDER_GLOBAL_LOCK_KEY)))
    db.execute(select(func.pg_advisory_xact_lock(_tenant_lock_key(tenant_id))))
    db.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()).scalar_one_or_none()
    if job_id is not None:
        db.execute(
            select(Job.id).where(Job.id == job_id, Job.tenant_id == tenant_id).with_for_update()
        ).scalar_one_or_none()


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


def job_charged_micros(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID) -> int:
    """Aggregate provider spend for one job (settled actuals + open/uncertain fail-closed reservations)."""
    return int(
        db.scalar(
            select(_charged_expr()).where(
                AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
                AgentLedgerEntry.tenant_id == tenant_id,
                AgentLedgerEntry.job_id == job_id,
            )
        )
        or 0
    )


def tenant_charged_micros(db: Session, tenant_id: uuid.UUID, now: datetime) -> int:
    """Aggregate provider spend for one tenant in the current UTC calendar month."""
    start, end = agent_costs.month_range(now.strftime("%Y-%m"), now)
    return int(
        db.scalar(
            select(_charged_expr()).where(
                AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
                AgentLedgerEntry.tenant_id == tenant_id,
                AgentLedgerEntry.created_at >= start,
                AgentLedgerEntry.created_at < end,
            )
        )
        or 0
    )


def deployment_charged_micros(db: Session, now: datetime) -> int:
    """Aggregate provider spend across the whole deployment in the UTC calendar month of `now`."""
    start, end = agent_costs.month_range(now.strftime("%Y-%m"), now)
    return int(
        db.scalar(
            select(_charged_expr()).where(
                AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
                AgentLedgerEntry.created_at >= start,
                AgentLedgerEntry.created_at < end,
            )
        )
        or 0
    )


def _to_reservation(entry: AgentLedgerEntry, *, reused: bool = False) -> Reservation:
    return Reservation(
        entry_id=entry.id,
        idempotency_key=entry.idempotency_key or str(entry.id),
        state=entry.state,
        reserved_micros=int(entry.reserved_micros),
        actual_micros=None if entry.actual_micros is None else int(entry.actual_micros),
        provider=entry.provider,
        model=entry.model,
        operation=entry.operation,
        provider_request_id=entry.provider_request_id or entry.provider_message_id,
        provider_meta=dict(entry.provider_meta) if isinstance(entry.provider_meta, dict) else None,
        attempts=int(entry.attempts or 1),
        note=entry.note,
        reused=reused,
    )


def _merge_meta(existing: dict[str, Any] | None, extra: dict[str, Any] | None) -> dict[str, Any] | None:
    if extra is None:
        return existing
    merged = dict(existing or {})
    merged.update(extra)
    return merged


def _stale_cutoff(now: datetime, stale_after_s: int) -> datetime:
    return now - timedelta(seconds=stale_after_s)


def _entry_is_stale(entry: AgentLedgerEntry, now: datetime, stale_after_s: int) -> bool:
    if entry.state != "reserved":
        return False
    ref = entry.updated_at or entry.created_at
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=now.tzinfo)
    return ref < _stale_cutoff(now, stale_after_s)


class CostBudget:
    """Running USD budget for paid provider requests (Replicate, fal, OpenRouter, director, generative tools).

    Supports three storage modes:
    1. Persistent PostgreSQL ledger (`tenant_id` supplied): every reservation, request ID, settlement, release, and
       reconciliation is persisted atomically in `agent_ledger` (`entry_kind="provider"`) under DB locks.
    2. File-backed JSON ledger (`ledger_path` supplied, used by standalone/local generative tools): persists
       `GenerationRequest` records atomically to disk and reloads them across process restarts.
    3. Lightweight in-memory mode (unit tests without DB or `ledger_path`).
    """

    def __init__(
        self,
        max_usd: float,
        *,
        tenant_id: uuid.UUID | None = None,
        job_id: uuid.UUID | None = None,
        tenant_max_usd: float | None = None,
        deployment_max_usd: float | None = None,
        provider: str = "provider",
        model: str = "unknown",
        price_version: str = "configured-v1",
        stale_after_s: int = 600,
        session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
        clock: Callable[[], datetime] = utcnow,
        ledger_path: Path | None = None,
    ) -> None:
        self._max_usd = float(max_usd)
        self._max_micros = to_micros_ceil(self._max_usd)
        self._tenant_id = tenant_id
        self._job_id = job_id
        self._tenant_max_usd = None if tenant_max_usd is None else float(tenant_max_usd)
        self._tenant_max_micros = None if tenant_max_usd is None else to_micros_ceil(tenant_max_usd)
        self._deployment_max_usd = None if deployment_max_usd is None else float(deployment_max_usd)
        self._deployment_max_micros = None if deployment_max_usd is None else to_micros_ceil(deployment_max_usd)
        self._provider = provider
        self._model = model
        self._price_version = price_version
        self._stale_after_s = stale_after_s
        self._session_factory = session_factory or session_scope
        self._clock = clock
        # In-memory fallback state ONLY used when tenant_id is None (standalone unit tests without DB).
        self._mem_lock = threading.Lock()
        self._mem_entries: dict[str, Reservation] = {}
        self._mem_exact: dict[str, Decimal] = {}
        self._mem_order: list[str] = []
        # File-ledger state used by standalone generative tools (ledger_path supplied).
        self._direct_spent_usd = 0.0
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._requests: dict[str, GenerationRequest] = {}
        if self._ledger_path is not None and self._ledger_path.is_file():
            self._load_ledger()

    @classmethod
    def for_job(
        cls,
        settings: Settings,
        max_usd: float,
        *,
        tenant_id: uuid.UUID | None,
        job_id: uuid.UUID | None,
        provider: str,
        model: str = "unknown",
        price_version: str = "configured-v1",
        session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
    ) -> CostBudget:
        return cls(
            max_usd,
            tenant_id=tenant_id,
            job_id=job_id,
            tenant_max_usd=settings.provider_tenant_monthly_budget_usd,
            deployment_max_usd=settings.provider_monthly_budget_usd,
            provider=provider,
            model=model,
            price_version=price_version,
            stale_after_s=settings.provider_reservation_stale_seconds,
            session_factory=session_factory,
        )

    @property
    def persistent(self) -> bool:
        return self._tenant_id is not None

    @property
    def tenant_id(self) -> uuid.UUID | None:
        return self._tenant_id

    @property
    def job_id(self) -> uuid.UUID | None:
        return self._job_id

    @property
    def ledger_path(self) -> Path | None:
        return self._ledger_path

    @property
    def requests(self) -> list[GenerationRequest]:
        return list(self._requests.values())

    @property
    def _use_file_ledger(self) -> bool:
        return self._ledger_path is not None or (not self.persistent and bool(self._requests) and not self._mem_entries)

    @property
    def max_usd(self) -> float:
        return self._max_usd

    @property
    def tenant_max_usd(self) -> float | None:
        return self._tenant_max_usd

    def make_key(self, *parts: object) -> str:
        """Build a deterministic idempotency key scoped to this job when present."""
        prefix = f"job:{self._job_id}" if self._job_id is not None else "run"
        raw = ":".join([prefix, *(str(p) for p in parts if p is not None)])
        if len(raw) <= 160:
            return raw
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        return f"{raw[:120]}:{digest}"

    @property
    def spent_usd(self) -> float:
        if self._use_file_ledger:
            settled = sum(
                req.settled_usd
                for req in self._requests.values()
                if req.status == "settled" and req.settled_usd is not None
            )
            return self._direct_spent_usd + settled
        if not self.persistent:
            with self._mem_lock:
                return float(sum(self._mem_exact.values(), Decimal(0)))
        assert self._tenant_id is not None
        with self._session_factory() as db:
            if self._job_id is not None:
                micros = job_charged_micros(db, self._tenant_id, self._job_id)
            else:
                micros = tenant_charged_micros(db, self._tenant_id, self._clock())
        return round(micros / MICROS, 6)

    @property
    def confirmed_spent_usd(self) -> float:
        """Confirmed settled spend only (excludes un-reconciled `reserved`/`uncertain` estimates)."""
        if self._use_file_ledger:
            settled = sum(
                req.settled_usd
                for req in self._requests.values()
                if req.status == "settled" and req.settled_usd is not None
            )
            return self._direct_spent_usd + settled
        if not self.persistent:
            with self._mem_lock:
                total = Decimal(0)
                for key, res in self._mem_entries.items():
                    if res.state == "settled":
                        total += self._mem_exact.get(key, Decimal(res.actual_micros or 0) / Decimal(MICROS))
                return float(total)
        assert self._tenant_id is not None
        with self._session_factory() as db:
            stmt = select(func.coalesce(func.sum(AgentLedgerEntry.actual_micros), 0)).where(
                AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
                AgentLedgerEntry.tenant_id == self._tenant_id,
                AgentLedgerEntry.state == "settled",
            )
            if self._job_id is not None:
                stmt = stmt.where(AgentLedgerEntry.job_id == self._job_id)
            else:
                start, end = agent_costs.month_range(self._clock().strftime("%Y-%m"), self._clock())
                stmt = stmt.where(AgentLedgerEntry.created_at >= start, AgentLedgerEntry.created_at < end)
            micros = int(db.scalar(stmt) or 0)
        return round(micros / MICROS, 6)

    @property
    def reserved_usd(self) -> float:
        """Outstanding funds held by active (`reserved`) or un-reconciled (`uncertain`) requests."""
        if self._use_file_ledger:
            return sum(req.reserved_usd for req in self._requests.values() if req.status in ("reserved", "uncertain"))
        if not self.persistent:
            with self._mem_lock:
                return sum(
                    res.reserved_usd for res in self._mem_entries.values() if res.state in ("reserved", "uncertain")
                )
        assert self._tenant_id is not None
        with self._session_factory() as db:
            stmt = select(func.coalesce(func.sum(AgentLedgerEntry.reserved_micros), 0)).where(
                AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
                AgentLedgerEntry.tenant_id == self._tenant_id,
                AgentLedgerEntry.state.in_(("reserved", "uncertain")),
            )
            if self._job_id is not None:
                stmt = stmt.where(AgentLedgerEntry.job_id == self._job_id)
            else:
                start, end = agent_costs.month_range(self._clock().strftime("%Y-%m"), self._clock())
                stmt = stmt.where(AgentLedgerEntry.created_at >= start, AgentLedgerEntry.created_at < end)
            micros = int(db.scalar(stmt) or 0)
        return round(micros / MICROS, 6)

    @property
    def committed_usd(self) -> float:
        """Total budget currently committed (`spent_usd + reserved_usd` for file ledger, or fail-closed `spent_usd`)."""
        if self._use_file_ledger:
            return self.spent_usd + self.reserved_usd
        return self.spent_usd

    def can_afford(self, usd: float) -> bool:
        if self._use_file_ledger:
            return self.committed_usd + usd <= self._max_usd + 1e-12
        amount = to_micros_ceil(usd)
        if not self.persistent:
            exact = Decimal(str(usd))
            with self._mem_lock:
                spent = sum(self._mem_exact.values(), Decimal(0))
                return spent + exact <= Decimal(str(self._max_usd))
        assert self._tenant_id is not None
        now = self._clock()
        with self._session_factory() as db:
            if self._job_id is not None:
                if job_charged_micros(db, self._tenant_id, self._job_id) + amount > self._max_micros:
                    return False
            if self._tenant_max_micros is not None:
                if tenant_charged_micros(db, self._tenant_id, now) + amount > self._tenant_max_micros:
                    return False
            if self._deployment_max_micros is not None:
                if deployment_charged_micros(db, now) + amount > self._deployment_max_micros:
                    return False
            from video_studio.config import get_settings
            from video_studio.spend import (
                TenantSpendCapExceeded,
                any_spend_cap_configured,
                check_unified_cap_in_session,
            )

            settings = get_settings()
            if any_spend_cap_configured(settings):
                try:
                    check_unified_cap_in_session(
                        db,
                        settings,
                        self._tenant_id,
                        requested_micros=amount,
                        operation="provider.can_afford",
                        now=now,
                        lock=False,
                    )
                except TenantSpendCapExceeded:
                    return False
        return True

    def _check_caps_locked(
        self,
        db: Session,
        amount_micros: int,
        what: str,
        now: datetime,
    ) -> None:
        assert self._tenant_id is not None
        if amount_micros <= 0:
            return
        if self._job_id is not None:
            job_used = job_charged_micros(db, self._tenant_id, self._job_id)
            if job_used + amount_micros > self._max_micros:
                raise BudgetCapExceeded(
                    f"cost budget exceeded for {what}: would spend {(job_used + amount_micros) / MICROS:.6f} USD"
                    f" of {self._max_usd:.6f} USD",
                    scope="job",
                )
        if self._tenant_max_micros is not None:
            tenant_used = tenant_charged_micros(db, self._tenant_id, now)
            if tenant_used + amount_micros > self._tenant_max_micros:
                raise BudgetCapExceeded(
                    f"tenant monthly cost budget exceeded for {what}: would spend "
                    f"{(tenant_used + amount_micros) / MICROS:.6f} USD of {self._tenant_max_usd:.6f} USD",
                    scope="tenant",
                )
        if self._deployment_max_micros is not None:
            dep_used = deployment_charged_micros(db, now)
            if dep_used + amount_micros > self._deployment_max_micros:
                raise BudgetCapExceeded(
                    f"deployment monthly cost budget exceeded for {what}: would spend "
                    f"{(dep_used + amount_micros) / MICROS:.6f} USD of {self._deployment_max_usd:.6f} USD",
                    scope="deployment",
                )
        from video_studio.config import get_settings
        from video_studio.spend import (
            TenantSpendCapExceeded,
            any_spend_cap_configured,
            check_unified_cap_in_session,
        )

        settings = get_settings()
        if any_spend_cap_configured(settings):
            try:
                check_unified_cap_in_session(
                    db,
                    settings,
                    self._tenant_id,
                    requested_micros=amount_micros,
                    operation=what,
                    now=now,
                    lock=False,
                )
            except TenantSpendCapExceeded as exc:
                raise BudgetCapExceeded(str(exc), scope="tenant") from exc

    def _reserve_file_ledger(
        self,
        usd: float,
        *,
        what: str,
        provider: str,
        model: str,
        request_id: str | None = None,
    ) -> GenerationRequest:
        amount = round(float(usd), 6)
        if amount < 0 or not math.isfinite(amount):
            raise ProviderError(f"invalid reservation amount {usd!r} for {what}", retryable=False)
        rid = request_id or f"gen_{uuid.uuid4().hex}"
        if rid in self._requests:
            return self._requests[rid]
        if not self.can_afford(amount):
            raise BudgetCapExceeded(
                f"cost budget exceeded for {what}: would spend {self.committed_usd + amount:.6f} USD"
                f" of {self._max_usd:.6f} USD",
                scope="job",
            )
        now = _now_iso()
        req = GenerationRequest(
            request_id=rid,
            what=what,
            provider=provider,
            model=model,
            reserved_usd=amount,
            status="reserved",
            created_at=now,
            updated_at=now,
        )
        self._requests[rid] = req
        self._persist()
        return req

    def _cap_breaches_locked(
        self,
        db: Session,
        delta_micros: int,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Return every cap scope (`job`, `tenant`, `deployment`) exceeded by `delta_micros` under `_lock_scope`."""
        assert self._tenant_id is not None
        if delta_micros <= 0:
            return []
        breaches: list[dict[str, Any]] = []
        if self._job_id is not None:
            job_used = job_charged_micros(db, self._tenant_id, self._job_id)
            projected = job_used + delta_micros
            if projected > self._max_micros:
                breaches.append(
                    {
                        "scope": "job",
                        "cap_micros": self._max_micros,
                        "projected_micros": projected,
                        "overage_micros": min(delta_micros, projected - self._max_micros),
                    }
                )
        if self._tenant_max_micros is not None:
            tenant_used = tenant_charged_micros(db, self._tenant_id, now)
            projected = tenant_used + delta_micros
            if projected > self._tenant_max_micros:
                breaches.append(
                    {
                        "scope": "tenant",
                        "cap_micros": self._tenant_max_micros,
                        "projected_micros": projected,
                        "overage_micros": min(delta_micros, projected - self._tenant_max_micros),
                    }
                )
        if self._deployment_max_micros is not None:
            dep_used = deployment_charged_micros(db, now)
            projected = dep_used + delta_micros
            if projected > self._deployment_max_micros:
                breaches.append(
                    {
                        "scope": "deployment",
                        "cap_micros": self._deployment_max_micros,
                        "projected_micros": projected,
                        "overage_micros": min(delta_micros, projected - self._deployment_max_micros),
                    }
                )
        return breaches

    def reserve(
        self,
        usd: float,
        what: str = "",
        *,
        idempotency_key: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        input_hash: str | None = None,
        request_id: str | None = None,
    ) -> Any:
        """Atomically reserve `usd` before a provider call, or reuse an existing reservation for `idempotency_key`."""
        if self._ledger_path is not None or request_id is not None:
            return self._reserve_file_ledger(
                usd,
                what=what,
                provider=provider or self._provider,
                model=model or self._model,
                request_id=request_id or idempotency_key,
            )

        amount_micros = to_micros_ceil(usd)
        prov = (provider or self._provider)[:48]
        mdl = (model or self._model)[:100]
        op_name = what[:128]
        if not self.persistent:
            return self._reserve_memory(Decimal(str(usd)), amount_micros, op_name, idempotency_key, prov, mdl)

        assert self._tenant_id is not None
        now = self._clock()
        key = idempotency_key[:160] if idempotency_key else None

        with self._session_factory() as db:
            _lock_scope(
                db,
                self._tenant_id,
                self._job_id,
                lock_deployment=self._deployment_max_micros is not None,
                require_caps_lock=self._tenant_max_micros is not None or self._deployment_max_micros is not None,
            )
            if key is not None:
                existing = db.execute(
                    select(AgentLedgerEntry)
                    .where(
                        AgentLedgerEntry.tenant_id == self._tenant_id,
                        AgentLedgerEntry.idempotency_key == key,
                    )
                    .with_for_update()
                ).scalar_one_or_none()
                if existing is not None:
                    if self._job_id is not None and existing.job_id is not None and existing.job_id != self._job_id:
                        raise ProviderError(
                            f"idempotency conflict for {what}: key belongs to another job",
                            retryable=False,
                        )
                    if input_hash is not None and existing.input_hash is not None and existing.input_hash != input_hash:
                        raise ProviderError(
                            f"idempotency conflict for {what}: request inputs changed",
                            retryable=False,
                        )
                    if existing.state == "settled":
                        return _to_reservation(existing, reused=True)
                    if existing.state == "uncertain":
                        return _to_reservation(existing, reused=True)
                    if existing.state == "reserved":
                        if existing.provider_request_id or existing.provider_message_id:
                            return _to_reservation(existing, reused=True)
                        delta = amount_micros - int(existing.reserved_micros)
                        if delta > 0:
                            self._check_caps_locked(db, delta, what, now)
                            existing.reserved_micros = amount_micros
                        existing.attempts = int(existing.attempts or 1) + 1
                        existing.updated_at = now
                        db.flush()
                        return _to_reservation(existing, reused=True)
                    if existing.state == "released":
                        self._check_caps_locked(db, amount_micros, what, now)
                        existing.state = "reserved"
                        existing.reserved_micros = amount_micros
                        existing.actual_micros = None
                        existing.settled_at = None
                        existing.note = None
                        existing.attempts = int(existing.attempts or 1) + 1
                        existing.updated_at = now
                        db.flush()
                        return _to_reservation(existing, reused=False)

            self._check_caps_locked(db, amount_micros, what, now)
            entry = AgentLedgerEntry(
                entry_kind=PROVIDER_ENTRY_KIND,
                tenant_id=self._tenant_id,
                job_id=self._job_id,
                state="reserved",
                provider=prov,
                operation=op_name,
                idempotency_key=key,
                input_hash=input_hash[:64] if input_hash else None,
                model=mdl,
                price_version=self._price_version[:64],
                reserved_micros=amount_micros,
                attempts=1,
                created_at=now,
                updated_at=now,
            )
            db.add(entry)
            db.flush()
            return _to_reservation(entry, reused=False)

    def _reserve_memory(
        self,
        exact_usd: Decimal,
        amount_micros: int,
        op_name: str,
        idempotency_key: str | None,
        prov: str,
        mdl: str,
    ) -> Reservation:
        key = idempotency_key or f"mem:{len(self._mem_order)}:{uuid.uuid4().hex[:8]}"
        max_dec = Decimal(str(self._max_usd))
        with self._mem_lock:
            existing = self._mem_entries.get(key)
            if existing is not None:
                if existing.state in ("settled", "uncertain"):
                    return Reservation(**{**existing.__dict__, "reused": True})
                if existing.state == "reserved":
                    if existing.provider_request_id:
                        return Reservation(**{**existing.__dict__, "reused": True})
                    prev_exact = self._mem_exact.get(key, Decimal(0))
                    delta = exact_usd - prev_exact
                    spent = sum(self._mem_exact.values(), Decimal(0))
                    if delta > 0 and spent + delta > max_dec:
                        raise BudgetCapExceeded(
                            f"cost budget exceeded for {op_name}: would spend {float(spent + delta):.6f} USD"
                            f" of {self._max_usd:.6f} USD",
                            scope="job",
                        )
                    updated = Reservation(
                        **{
                            **existing.__dict__,
                            "reserved_micros": max(existing.reserved_micros, amount_micros),
                            "attempts": existing.attempts + 1,
                            "reused": True,
                        }
                    )
                    self._mem_entries[key] = updated
                    self._mem_exact[key] = max(prev_exact, exact_usd)
                    return updated
                # released -> re-reserve
                spent = sum(self._mem_exact.values(), Decimal(0))
                if exact_usd > 0 and spent + exact_usd > max_dec:
                    raise BudgetCapExceeded(
                        f"cost budget exceeded for {op_name}: would spend {float(spent + exact_usd):.6f} USD"
                        f" of {self._max_usd:.6f} USD",
                        scope="job",
                    )
                updated = Reservation(
                    **{
                        **existing.__dict__,
                        "state": "reserved",
                        "reserved_micros": amount_micros,
                        "actual_micros": None,
                        "note": None,
                        "attempts": existing.attempts + 1,
                        "reused": True,
                    }
                )
                self._mem_entries[key] = updated
                self._mem_exact[key] = exact_usd
                return updated

            spent = sum(self._mem_exact.values(), Decimal(0))
            if exact_usd > 0 and spent + exact_usd > max_dec:
                raise BudgetCapExceeded(
                    f"cost budget exceeded for {op_name}: would spend {float(spent + exact_usd):.6f} USD"
                    f" of {self._max_usd:.6f} USD",
                    scope="job",
                )
            res = Reservation(
                entry_id=None,
                idempotency_key=key,
                state="reserved",
                reserved_micros=amount_micros,
                provider=prov,
                model=mdl,
                operation=op_name,
                attempts=1,
                reused=False,
            )
            self._mem_entries[key] = res
            self._mem_exact[key] = exact_usd
            self._mem_order.append(key)
            return res

    def charge(
        self,
        usd: float,
        what: str,
        *,
        idempotency_key: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> Any:
        """Reserve (and in legacy callers, account for) `usd` against the cap before sending a request."""
        if self._use_file_ledger:
            if not self.can_afford(usd):
                raise BudgetCapExceeded(
                    f"cost budget exceeded for {what}: would spend {self.committed_usd + usd:.6f} USD"
                    f" of {self._max_usd:.6f} USD",
                    scope="job",
                )
            self._direct_spent_usd += usd
            self._persist()
            return None
        return self.reserve(usd, what, idempotency_key=idempotency_key, provider=provider, model=model)

    def record_request(
        self,
        reservation: Reservation,
        provider_request_id: str,
        *,
        provider_meta: dict[str, Any] | None = None,
    ) -> Reservation:
        """Persist the external provider's request/prediction ID immediately upon dispatch."""
        req_id = provider_request_id[:160]
        if not self.persistent or reservation.entry_id is None:
            with self._mem_lock:
                cur = self._mem_entries.get(reservation.idempotency_key, reservation)
                updated = Reservation(
                    **{
                        **cur.__dict__,
                        "provider_request_id": req_id,
                        "provider_meta": _merge_meta(cur.provider_meta, provider_meta),
                    }
                )
                self._mem_entries[reservation.idempotency_key] = updated
                return updated

        assert self._tenant_id is not None
        now = self._clock()
        with self._session_factory() as db:
            entry = db.execute(
                select(AgentLedgerEntry)
                .where(
                    AgentLedgerEntry.id == reservation.entry_id,
                    AgentLedgerEntry.tenant_id == self._tenant_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if entry is None:
                raise ReservationNotFound("reservation not found for tenant")
            entry.provider_request_id = req_id
            entry.provider_message_id = req_id[:100]
            entry.provider_meta = _merge_meta(entry.provider_meta, provider_meta)
            entry.updated_at = now
            db.flush()
            return _to_reservation(entry, reused=reservation.reused)

    def settle(
        self,
        reservation: Reservation | str,
        actual_usd: float | None = None,
        *,
        provider_request_id: str | None = None,
        provider_meta: dict[str, Any] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        note: str | None = None,
    ) -> Any:
        """Record the confirmed charge for a reservation, replacing its worst-case hold."""
        if isinstance(reservation, str):
            if reservation in self._requests:
                req = self._get_request(reservation)
                settled = round(float(req.reserved_usd if actual_usd is None else actual_usd), 6)
                req.status = "settled"
                req.settled_usd = settled
                if provider_request_id is not None:
                    req.provider_request_id = provider_request_id
                req.updated_at = _now_iso()
                self._persist()
                return req
            with self._mem_lock:
                mem_res = self._mem_entries.get(reservation)
            if mem_res is None:
                raise KeyError(f"unknown generation request id: {reservation}")
            reservation = mem_res
            if actual_usd is None:
                actual_usd = reservation.reserved_usd

        assert actual_usd is not None
        actual_micros = to_micros_ceil(actual_usd)
        if not self.persistent or reservation.entry_id is None:
            with self._mem_lock:
                cur = self._mem_entries.get(reservation.idempotency_key, reservation)
                if cur.state == "settled":
                    return cur
                updated = Reservation(
                    **{
                        **cur.__dict__,
                        "state": "settled",
                        "actual_micros": actual_micros,
                        "provider_request_id": provider_request_id or cur.provider_request_id,
                        "provider_meta": _merge_meta(cur.provider_meta, provider_meta),
                        "note": note[:100] if note else cur.note,
                    }
                )
                self._mem_entries[reservation.idempotency_key] = updated
                self._mem_exact[reservation.idempotency_key] = Decimal(str(actual_usd))
                return updated

        assert self._tenant_id is not None
        now = self._clock()
        breaches: list[dict[str, Any]] = []
        entry_id_str = ""
        provider_label = self._provider
        model_label = self._model
        operation_label = "settlement"
        reserved_micros_val = 0
        delta = 0
        with self._session_factory() as db:
            _lock_scope(
                db,
                self._tenant_id,
                self._job_id,
                lock_deployment=self._deployment_max_micros is not None,
                require_caps_lock=self._tenant_max_micros is not None or self._deployment_max_micros is not None,
            )
            entry = db.execute(
                select(AgentLedgerEntry)
                .where(
                    AgentLedgerEntry.id == reservation.entry_id,
                    AgentLedgerEntry.tenant_id == self._tenant_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if entry is None:
                raise ReservationNotFound("reservation not found for tenant")
            if entry.state == "settled":
                return _to_reservation(entry, reused=reservation.reused)
            delta = actual_micros - _to_reservation(entry).charged_micros
            reserved_micros_val = int(entry.reserved_micros)
            provider_label = (entry.provider or self._provider or "provider")[:48]
            model_label = entry.model
            operation_label = entry.operation or "settlement"
            entry_id_str = str(entry.id)
            if delta > 0:
                breaches = self._cap_breaches_locked(db, delta, now)
            if provider_meta is not None:
                entry.provider_meta = _merge_meta(entry.provider_meta, provider_meta)
            if breaches:
                primary = breaches[0]
                overage_by_scope = {
                    b["scope"]: {
                        "cap_usd": round(b["cap_micros"] / MICROS, 6),
                        "projected_usd": round(b["projected_micros"] / MICROS, 6),
                        "overage_usd": round(b["overage_micros"] / MICROS, 6),
                    }
                    for b in breaches
                }
                scopes = [b["scope"] for b in breaches]
                primary_summary = (
                    f"{primary['scope']} cost budget exceeded for {operation_label}: "
                    f"settled to {primary['projected_micros'] / MICROS:.6f} USD "
                    f"of {primary['cap_micros'] / MICROS:.6f} USD"
                )
                overage_meta: dict[str, Any] = {
                    "cap_overage": primary_summary,
                    "cap_scope": primary["scope"],
                    "cap_scopes": scopes,
                    "overage_usd": round(primary["overage_micros"] / MICROS, 6),
                    "cap_overages": overage_by_scope,
                    "cap_exhausted": True,
                }
                if "tenant" in scopes:
                    overage_meta["tenant_cap_exhausted"] = True
                if "deployment" in scopes:
                    overage_meta["deployment_cap_exhausted"] = True
                entry.provider_meta = _merge_meta(entry.provider_meta, overage_meta)
            entry.state = "settled"
            entry.actual_micros = actual_micros
            entry.settled_at = now
            entry.updated_at = now
            if provider_request_id is not None:
                entry.provider_request_id = provider_request_id[:160]
                entry.provider_message_id = provider_request_id[:100]
            if input_tokens is not None:
                entry.input_tokens = input_tokens
            if output_tokens is not None:
                entry.output_tokens = output_tokens
            if note is not None:
                entry.note = note[:100]
            db.flush()
            settled_res = _to_reservation(entry, reused=reservation.reused)

        for breach in breaches:
            scope = breach["scope"]
            overage_usd = round(breach["overage_micros"] / MICROS, 6)
            cap_usd = round(breach["cap_micros"] / MICROS, 6)
            projected_usd = round(breach["projected_micros"] / MICROS, 6)
            provider_budget_overages_total.inc(scope=scope, provider=provider_label)
            provider_budget_overage_usd_total.inc(scope=scope, provider=provider_label, amount=overage_usd)
            logging.getLogger(__name__).error(
                "provider settlement exceeded %s cap for %s: projected=%.6f USD cap=%.6f USD overage=%.6f USD",
                scope,
                operation_label,
                projected_usd,
                cap_usd,
                overage_usd,
            )
            audit(
                "budget.settlement_overage",
                tenant_id=str(self._tenant_id),
                job_id=str(self._job_id) if self._job_id else None,
                entry_id=entry_id_str,
                provider=provider_label,
                model=model_label,
                operation=operation_label,
                scope=scope,
                reserved_usd=round(reserved_micros_val / MICROS, 6),
                actual_usd=round(actual_micros / MICROS, 6),
                delta_usd=round(delta / MICROS, 6),
                cap_usd=cap_usd,
                projected_usd=projected_usd,
                overage_usd=overage_usd,
                cap_exhausted=True,
            )
        return settled_res

    def release(self, reservation: Reservation | str, note: str = "", *, reason: str = "") -> Any:
        """Release a reservation when the provider definitively rejected the request without billing."""
        effective_note = note or reason
        if isinstance(reservation, str):
            if reservation in self._requests:
                req = self._get_request(reservation)
                req.status = "released"
                req.settled_usd = 0.0
                req.reason = effective_note or req.reason
                req.updated_at = _now_iso()
                self._persist()
                return req
            with self._mem_lock:
                mem_res = self._mem_entries.get(reservation)
            if mem_res is None:
                raise KeyError(f"unknown generation request id: {reservation}")
            reservation = mem_res

        if not self.persistent or reservation.entry_id is None:
            with self._mem_lock:
                cur = self._mem_entries.get(reservation.idempotency_key, reservation)
                if cur.state == "settled":
                    return cur
                updated = Reservation(
                    **{**cur.__dict__, "state": "released", "actual_micros": 0, "note": effective_note[:100]}
                )
                self._mem_entries[reservation.idempotency_key] = updated
                self._mem_exact[reservation.idempotency_key] = Decimal(0)
                return updated

        assert self._tenant_id is not None
        now = self._clock()
        with self._session_factory() as db:
            entry = db.execute(
                select(AgentLedgerEntry)
                .where(
                    AgentLedgerEntry.id == reservation.entry_id,
                    AgentLedgerEntry.tenant_id == self._tenant_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if entry is None:
                raise ReservationNotFound("reservation not found for tenant")
            if entry.state == "settled":
                return _to_reservation(entry, reused=reservation.reused)
            entry.state = "released"
            entry.actual_micros = 0
            entry.settled_at = now
            entry.updated_at = now
            entry.note = effective_note[:100]
            db.flush()
            return _to_reservation(entry, reused=reservation.reused)

    def mark_uncertain(
        self,
        reservation: Reservation | str,
        note: str = "",
        *,
        reason: str = "",
        provider_request_id: str | None = None,
        provider_meta: dict[str, Any] | None = None,
    ) -> Any:
        """Mark a reservation's outcome as unknown; it stays charged fail-closed until reconciled."""
        effective_note = note or reason
        if isinstance(reservation, str):
            if reservation in self._requests:
                req = self._get_request(reservation)
                req.status = "uncertain"
                req.reason = effective_note or req.reason
                if provider_request_id is not None:
                    req.provider_request_id = provider_request_id
                req.updated_at = _now_iso()
                self._persist()
                return req
            with self._mem_lock:
                mem_res = self._mem_entries.get(reservation)
            if mem_res is None:
                raise KeyError(f"unknown generation request id: {reservation}")
            reservation = mem_res

        if not self.persistent or reservation.entry_id is None:
            with self._mem_lock:
                cur = self._mem_entries.get(reservation.idempotency_key, reservation)
                if cur.state == "settled":
                    return cur
                updated = Reservation(
                    **{
                        **cur.__dict__,
                        "state": "uncertain",
                        "provider_request_id": provider_request_id or cur.provider_request_id,
                        "provider_meta": _merge_meta(cur.provider_meta, provider_meta),
                        "note": effective_note[:100],
                    }
                )
                self._mem_entries[reservation.idempotency_key] = updated
                return updated

        assert self._tenant_id is not None
        now = self._clock()
        with self._session_factory() as db:
            entry = db.execute(
                select(AgentLedgerEntry)
                .where(
                    AgentLedgerEntry.id == reservation.entry_id,
                    AgentLedgerEntry.tenant_id == self._tenant_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if entry is None:
                raise ReservationNotFound("reservation not found for tenant")
            if entry.state == "settled":
                return _to_reservation(entry, reused=reservation.reused)
            entry.state = "uncertain"
            entry.updated_at = now
            entry.note = effective_note[:100]
            if provider_request_id is not None:
                entry.provider_request_id = provider_request_id[:160]
                entry.provider_message_id = provider_request_id[:100]
            if provider_meta is not None:
                entry.provider_meta = _merge_meta(entry.provider_meta, provider_meta)
            db.flush()
            return _to_reservation(entry, reused=reservation.reused)

    def _get_request(self, request_id: str) -> GenerationRequest:
        if request_id not in self._requests:
            raise KeyError(f"unknown generation request id: {request_id}")
        return self._requests[request_id]

    def _load_ledger(self) -> None:
        assert self._ledger_path is not None
        raw = json.loads(self._ledger_path.read_text(encoding="utf-8"))
        self._direct_spent_usd = float(raw.get("direct_spent_usd") or 0.0)
        self._requests = {rid: GenerationRequest.from_dict(item) for rid, item in (raw.get("requests") or {}).items()}

    def _persist(self) -> None:
        if self._ledger_path is None:
            return
        _atomic_write_json(
            self._ledger_path,
            {
                "version": 1,
                "max_usd": self._max_usd,
                "direct_spent_usd": round(self._direct_spent_usd, 6),
                "spent_usd": self.spent_usd,
                "reserved_usd": self.reserved_usd,
                "committed_usd": self.committed_usd,
                "requests": {rid: req.to_dict() for rid, req in self._requests.items()},
            },
        )

    def reconcile_reservation(
        self,
        reservation: Reservation,
        probe: Callable[[Reservation], ReconcileOutcome],
    ) -> tuple[Reservation, Any]:
        """Reconcile an existing unresolved reservation against the external provider so crashes never double-bill."""
        if reservation.state == "settled":
            return reservation, None
        outcome = probe(reservation)
        if outcome.status == "succeeded":
            actual_usd = reservation.reserved_usd if outcome.actual_usd is None else outcome.actual_usd
            settled = self.settle(
                reservation,
                actual_usd,
                provider_request_id=outcome.provider_request_id or reservation.provider_request_id,
                provider_meta=outcome.provider_meta,
                note=outcome.note or "reconciled: provider confirmed",
            )
            return settled, outcome.payload
        if outcome.status == "failed_unbilled":
            released = self.release(reservation, outcome.note or "reconciled: failed without charge")
            return released, None
        if outcome.status == "in_progress":
            updated = (
                self.record_request(
                    reservation,
                    outcome.provider_request_id or reservation.provider_request_id or "",
                    provider_meta=outcome.provider_meta,
                )
                if (outcome.provider_request_id or reservation.provider_request_id)
                else reservation
            )
            return updated, None
        self.mark_uncertain(
            reservation,
            outcome.note or "reconciliation required: unknown provider outcome",
            provider_request_id=outcome.provider_request_id,
            provider_meta=outcome.provider_meta,
        )
        raise ProviderError(
            f"reconciliation required for {reservation.operation or reservation.idempotency_key}: "
            f"{outcome.note or 'unknown provider outcome'}",
            retryable=False,
        )


# ---------- Tenant-scoped query, summary, and operator/restart reconciliation helpers ----------


def list_reservations(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    job_id: uuid.UUID | None = None,
    state: str | None = None,
    provider: str | None = None,
    month: str | None = None,
    now: datetime | None = None,
    limit: int = 50,
) -> list[AgentLedgerEntry]:
    """List provider budget reservations owned by `tenant_id`, newest first."""
    query = select(AgentLedgerEntry).where(
        AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
        AgentLedgerEntry.tenant_id == tenant_id,
    )
    if job_id is not None:
        query = query.where(AgentLedgerEntry.job_id == job_id)
    if state is not None:
        query = query.where(AgentLedgerEntry.state == state)
    if provider is not None:
        query = query.where(AgentLedgerEntry.provider == provider)
    if month is not None:
        start, end = agent_costs.month_range(month, now or utcnow())
        query = query.where(AgentLedgerEntry.created_at >= start, AgentLedgerEntry.created_at < end)
    return list(db.execute(query.order_by(AgentLedgerEntry.created_at.desc()).limit(limit)).scalars())


def get_reservation(db: Session, tenant_id: uuid.UUID, entry_id: uuid.UUID) -> AgentLedgerEntry | None:
    """Return one provider ledger reservation owned by `tenant_id`, or None if missing / another tenant's."""
    return db.execute(
        select(AgentLedgerEntry).where(
            AgentLedgerEntry.id == entry_id,
            AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
            AgentLedgerEntry.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()


def unresolved_provider_entries(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    stale_after_s: int = 600,
    job_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> list[AgentLedgerEntry]:
    """Entries for `tenant_id` whose provider outcome is uncertain or stale-reserved, oldest first."""
    cur = now or utcnow()
    cutoff = _stale_cutoff(cur, stale_after_s)
    entry = AgentLedgerEntry
    query = select(entry).where(
        entry.entry_kind == PROVIDER_ENTRY_KIND,
        entry.tenant_id == tenant_id,
        or_(
            entry.state == "uncertain",
            and_(
                entry.state == "reserved",
                func.coalesce(entry.updated_at, entry.created_at) < cutoff,
            ),
        ),
    )
    if job_id is not None:
        query = query.where(entry.job_id == job_id)
    return list(db.execute(query.order_by(entry.created_at)).scalars())


def reconcile_entry(
    db: Session,
    tenant_id: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    actual_usd: float | None = None,
    release: bool = False,
    note: str = "",
    stale_after_s: int = 600,
    now: datetime | None = None,
) -> AgentLedgerEntry:
    """Reconcile a tenant's uncertain or stale reserved provider ledger entry inside an active DB session."""
    if release and actual_usd is not None:
        raise ReconcileRefused("specify either actual_usd or release, not both")
    if not release and actual_usd is None:
        raise ReconcileRefused("actual_usd is required unless release is true")
    if actual_usd is not None:
        try:
            actual_micros = to_micros_ceil(actual_usd)
        except ValueError as exc:
            raise ReconcileRefused(str(exc)) from exc
    else:
        actual_micros = 0

    cur = now or utcnow()
    entry = db.execute(
        select(AgentLedgerEntry)
        .where(
            AgentLedgerEntry.id == entry_id,
            AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
            AgentLedgerEntry.tenant_id == tenant_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if entry is None:
        raise ReservationNotFound("no such budget reservation")
    if entry.state not in ("uncertain", "reserved"):
        raise ReconcileRefused(f"this reservation is already {entry.state}")
    if entry.state == "reserved" and not _entry_is_stale(entry, cur, stale_after_s):
        raise ReconcileRefused("this provider call may still be running; try again later")

    entry.state = "released" if release else "settled"
    entry.actual_micros = 0 if release else actual_micros
    entry.settled_at = cur
    entry.updated_at = cur
    clean_note = note.strip() or ("released" if release else "settled")
    entry.note = f"reconciled: {clean_note}"[:100]
    db.flush()
    return entry


def serialize_reservation(entry: AgentLedgerEntry) -> dict[str, Any]:
    """Canonical JSON representation of a provider budget reservation."""
    known = entry.state in ("settled", "released")
    charged_micros = int(entry.actual_micros or 0) if known else int(entry.reserved_micros)
    return {
        "id": str(entry.id),
        "tenant_id": str(entry.tenant_id) if entry.tenant_id else None,
        "job_id": str(entry.job_id) if entry.job_id else None,
        "entry_kind": entry.entry_kind,
        "state": entry.state,
        "provider": entry.provider,
        "model": entry.model,
        "operation": entry.operation,
        "idempotency_key": entry.idempotency_key,
        "provider_request_id": entry.provider_request_id or entry.provider_message_id,
        "reserved_usd": round(int(entry.reserved_micros) / MICROS, 6),
        "actual_usd": None if entry.actual_micros is None else round(int(entry.actual_micros) / MICROS, 6),
        "charged_usd": round(charged_micros / MICROS, 6),
        "estimated": not known,
        "attempts": int(entry.attempts or 1),
        "note": entry.note,
        "created_at": entry.created_at.isoformat(),
        "updated_at": entry.updated_at.isoformat() if entry.updated_at else None,
        "settled_at": entry.settled_at.isoformat() if entry.settled_at else None,
    }


def budget_summary(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    *,
    month: str | None = None,
    job_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Tenant-scoped aggregate budget status for a month (and optional job)."""
    cur = now or utcnow()
    start, end = agent_costs.month_range(month, cur)
    query = select(AgentLedgerEntry).where(
        AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
        AgentLedgerEntry.tenant_id == tenant_id,
        AgentLedgerEntry.created_at >= start,
        AgentLedgerEntry.created_at < end,
    )
    if job_id is not None:
        query = query.where(AgentLedgerEntry.job_id == job_id)
    entries = list(db.execute(query).scalars())
    settled = [e for e in entries if e.state == "settled"]
    reserved = [e for e in entries if e.state == "reserved"]
    uncertain = [e for e in entries if e.state == "uncertain"]
    released = [e for e in entries if e.state == "released"]

    settled_micros = sum(int(e.actual_micros or 0) for e in settled)
    reserved_micros = sum(int(e.reserved_micros) for e in reserved)
    uncertain_micros = sum(int(e.reserved_micros) for e in uncertain)
    charged_micros = settled_micros + reserved_micros + uncertain_micros

    tenant_cap = settings.provider_tenant_monthly_budget_usd
    remaining_tenant = None
    if tenant_cap is not None:
        tenant_total = tenant_charged_micros(db, tenant_id, start) if job_id is not None else charged_micros
        remaining_tenant = round(max(0.0, tenant_cap - tenant_total / MICROS), 6)

    stale_s = settings.provider_reservation_stale_seconds
    open_entries = unresolved_provider_entries(db, tenant_id, stale_after_s=stale_s, job_id=job_id, now=cur)
    return {
        "month": start.strftime("%Y-%m"),
        "job_id": str(job_id) if job_id else None,
        "tenant_cap_usd": tenant_cap,
        "settled_usd": round(settled_micros / MICROS, 6),
        "reserved_usd": round(reserved_micros / MICROS, 6),
        "uncertain_usd": round(uncertain_micros / MICROS, 6),
        "charged_usd": round(charged_micros / MICROS, 6),
        "remaining_tenant_usd": remaining_tenant,
        "reservations": len(entries),
        "settled_count": len(settled),
        "reserved_count": len(reserved),
        "uncertain_count": len(uncertain),
        "released_count": len(released),
        "unresolved_count": len(open_entries),
        "to_reconcile": [serialize_reservation(e) for e in open_entries],
    }


def reconcile_job_entries(
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    probe: Callable[[Reservation], ReconcileOutcome],
    *,
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
    stale_after_s: int = 600,
    now: datetime | None = None,
) -> list[Reservation]:
    """Reconcile all unresolved (`reserved`/`uncertain`) provider reservations for one job on worker restart."""
    factory = session_factory or session_scope
    with factory() as db:
        entries = unresolved_provider_entries(db, tenant_id, job_id=job_id, stale_after_s=stale_after_s, now=now)
        reservations = [_to_reservation(e, reused=True) for e in entries]
    if not reservations:
        return []
    budget = CostBudget(
        max_usd=0.0,
        tenant_id=tenant_id,
        job_id=job_id,
        session_factory=factory,
    )
    results: list[Reservation] = []
    for res in reservations:
        updated, _payload = budget.reconcile_reservation(res, probe)
        results.append(updated)
    return results


class FallbackMediaProvider:
    """Tries the primary provider, then the secondary one with identical arguments."""

    def __init__(self, primary: Any, secondary: Any) -> None:
        self._primary = primary
        self._secondary = secondary
        self.name = f"{primary.name}+{secondary.name}"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        return self.fetch_with(lambda provider: provider.fetch(query, index, out_dir, width, height))

    def fetch_with(self, request: Callable[[MediaProvider], MediaResult]) -> MediaResult:
        """Try each provider with its own request, preserving the configured fallback order."""

        def attempt(provider):
            return provider.fetch_with(request) if isinstance(provider, FallbackMediaProvider) else request(provider)

        try:
            return attempt(self._primary)
        except ProviderError as exc:
            logging.getLogger(__name__).warning(
                "primary provider %s failed (%s); falling back to %s",
                self._primary.name,
                exc,
                self._secondary.name,
            )
            result = attempt(self._secondary)
            prov = getattr(result, "provenance", None)
            if prov is not None and prov.fallback_from is None:
                from dataclasses import replace as _dc_replace

                result = _dc_replace(
                    result,
                    provenance=prov.model_copy(
                        update={
                            "fallback_from": self._primary.name,
                            "fallback_reason": str(exc)[:300],
                        }
                    ),
                )
            return result
