"""Billing webhook replay defense, out-of-order subscription state machine, and drift reconciler.

Implements production-hardened Stripe-compatible billing reconciliation using Python 3.13 stdlib
and Pydantic only:
1. ``verify_billing_webhook_signature``: parses ``t=<ts>,v1=<sig>[,v1=<sig_prev>]`` headers over
   exact raw payload bytes, enforces bounded replay and future clock-skew windows (`401` on
   failure), and verifies active + previous rotated signing secrets via ``hmac.compare_digest``.
2. ``apply_subscription_webhook_event``: monotonic high-water-mark ``(provider_created_ts,
   event_sequence_rank)`` subscription state machine across checkout, invoice, subscription,
   refund, and chargeback dispute events, preventing stale webhooks from regressing newer state
   and locking ``disputed_frozen`` until explicit operator dispute resolution.
3. Exact-integer credit grant & clawback ledger: deduplicates webhook retries by
   ``provider_event_id`` (`409` on payload SHA-256 mutation), deduplicates cycle grants by
   ``(provider_subscription_id, period_start_ts, invoice_id)``, and claws back unspent credits
   without negative ``available_credits`` underflow (recording already-spent credits in
   ``negative_clawback_deficit``).
4. ``reconcile_subscription_snapshots`` & ``BillingReconcilerStore``: daily DB-vs-provider drift
   classification, deterministic heal actions, HMAC-SHA256 ``ReconciliationReceipt``, and SQLite
   WAL ``BEGIN IMMEDIATE`` storage with ``404`` tenant isolation and ``O_NOFOLLOW`` symlink guards.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REDACTED_REPR = "<redacted>"

WebhookEventType = Literal[
    "checkout.session.completed",
    "invoice.paid",
    "invoice.payment_failed",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "charge.dispute.created",
    "charge.refunded",
]

SubscriptionStatus = Literal[
    "incomplete",
    "trialing",
    "active",
    "past_due",
    "unpaid",
    "canceled",
    "disputed_frozen",
]

WebhookDisposition = Literal[
    "applied",
    "duplicate_noop",
    "ignored_stale_out_of_order",
]

DriftCategory = Literal[
    "in_sync",
    "status_mismatch",
    "missing_locally",
    "missing_in_provider",
    "period_end_drift",
    "credit_grant_missing",
]

HealActionKind = Literal[
    "noop",
    "backfill_local_subscription",
    "flag_orphaned_local_subscription",
    "sync_local_status",
    "freeze_disputed_entitlement",
    "sync_period_bounds",
    "grant_missing_cycle_credits",
]

_INTRINSIC_EVENT_RANK: dict[str, int] = {
    "checkout.session.completed": 10,
    "invoice.paid": 20,
    "invoice.payment_failed": 25,
    "customer.subscription.updated": 30,
    "charge.refunded": 40,
    "customer.subscription.deleted": 50,
    "charge.dispute.created": 60,
}


class BillingReconcilerError(Exception):
    """Base error for billing webhook auth, conflict, tenant isolation, and validation."""

    status_code: int = 400

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code


class BillingWebhookAuthError(BillingReconcilerError):
    """Raised with HTTP 401 semantics when webhook signature or timestamp verification fails."""

    status_code: int = 401

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=401)


class BillingTenantNotFoundError(BillingReconcilerError):
    """Raised with HTTP 404 semantics when a tenant-scoped billing resource does not exist."""

    status_code: int = 404

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=404)


class BillingEventConflictError(BillingReconcilerError):
    """Raised with HTTP 409 semantics when an event or usage key collides with mutated payload."""

    status_code: int = 409

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=409)


class BillingValidationError(BillingReconcilerError):
    """Raised with HTTP 422 semantics on schema, integer-credit, receipt tamper, or path errors."""

    status_code: int = 422

    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=422)


def _require_strict_int(value: object, *, field_name: str, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BillingValidationError(f"{field_name} must be an exact integer (not float or bool)")
    if value < min_value:
        raise BillingValidationError(f"{field_name} must be >= {min_value}")
    return value


def _validate_safe_id(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise BillingValidationError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not _SAFE_ID_RE.fullmatch(cleaned):
        raise BillingValidationError(f"Invalid {field_name}: must match ^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,127}}$")
    return cleaned


def _normalize_key_bytes(
    primary: bytes | str | None,
    alias: bytes | str | None,
    *,
    error_cls: type[BillingReconcilerError] = BillingValidationError,
    label: str = "signing material",
) -> bytes:
    chosen = primary if primary is not None else alias
    if chosen is None:
        raise error_cls(f"{label} is required")
    raw = chosen.encode("utf-8") if isinstance(chosen, str) else bytes(chosen)
    if len(raw) < 16:
        raise error_cls(f"{label} must be at least 16 bytes")
    return raw


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _canonical_json_sha256(obj: object) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


class VerifiedWebhookEnvelope(BaseModel):
    """Result of ``verify_billing_webhook_signature``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timestamp_s: int
    matched_key_slot: Literal["active", "previous"]
    payload_sha256: str
    signature_count: int


def build_stripe_signature_header(
    raw_payload: bytes | str,
    *,
    timestamp_s: int,
    signing_material: bytes | str,
    extra_signing_materials: Sequence[bytes | str] = (),
) -> str:
    """Construct a deterministic ``t=<unix_ts>,v1=<hex_sig>[,v1=...]`` webhook header."""
    ts = _require_strict_int(timestamp_s, field_name="timestamp_s", min_value=1)
    body_bytes = raw_payload.encode("utf-8") if isinstance(raw_payload, str) else bytes(raw_payload)
    signed_message = str(ts).encode("ascii") + b"." + body_bytes

    all_keys = [signing_material, *extra_signing_materials]
    v1_parts: list[str] = []
    for mat in all_keys:
        k_bytes = _normalize_key_bytes(mat, None, label="webhook signing material")
        digest = hmac.new(k_bytes, signed_message, hashlib.sha256).hexdigest()
        v1_parts.append(f"v1={digest}")
    return f"t={ts}," + ",".join(v1_parts)


def verify_billing_webhook_signature(
    raw_payload: bytes | bytearray | memoryview,
    signature_header: str,
    *,
    now_unix_s: int,
    active_signing_material: bytes | str | None = None,
    active_secret: bytes | str | None = None,
    previous_signing_material: bytes | str | None = None,
    previous_secret: bytes | str | None = None,
    tolerance_s: int = 300,
    max_future_skew_s: int = 60,
) -> VerifiedWebhookEnvelope:
    """Verify ``Stripe-Signature`` ``t=...,v1=...`` over exact raw payload bytes (`401` on fail)."""
    if isinstance(raw_payload, str) or not isinstance(raw_payload, (bytes, bytearray, memoryview)):
        raise BillingWebhookAuthError("Webhook verification requires exact raw payload bytes before JSON parsing")
    raw_bytes = bytes(raw_payload)
    if not raw_bytes:
        raise BillingWebhookAuthError("Webhook raw payload is empty")

    if not isinstance(signature_header, str) or not signature_header.strip():
        raise BillingWebhookAuthError("Missing Stripe-Signature header")

    if isinstance(now_unix_s, bool) or not isinstance(now_unix_s, int):
        raise BillingWebhookAuthError("now_unix_s must be an integer Unix timestamp")
    if tolerance_s < 0 or max_future_skew_s < 0:
        raise BillingValidationError("tolerance_s and max_future_skew_s must be >= 0")

    active_bytes = _normalize_key_bytes(
        active_signing_material,
        active_secret,
        error_cls=BillingWebhookAuthError,
        label="active webhook signing material",
    )
    prev_raw = previous_signing_material if previous_signing_material is not None else previous_secret
    prev_bytes = (
        _normalize_key_bytes(
            prev_raw,
            None,
            error_cls=BillingWebhookAuthError,
            label="previous webhook signing material",
        )
        if prev_raw is not None
        else None
    )

    parsed_ts: int | None = None
    v1_signatures: list[str] = []

    for token in signature_header.split(","):
        piece = token.strip()
        if not piece or "=" not in piece:
            raise BillingWebhookAuthError("Malformed Stripe-Signature header segment")
        k, v = piece.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            if parsed_ts is not None:
                raise BillingWebhookAuthError("Duplicate timestamp tag in Stripe-Signature header")
            if not v.isdigit():
                raise BillingWebhookAuthError("Non-integer timestamp in Stripe-Signature header")
            parsed_ts = int(v)
        elif k == "v1":
            v_low = v.lower()
            if not _HEX64_RE.fullmatch(v_low):
                raise BillingWebhookAuthError("Malformed v1 hex digest in Stripe-Signature header")
            v1_signatures.append(v_low)

    if parsed_ts is None or not v1_signatures:
        raise BillingWebhookAuthError("Stripe-Signature header must include t= and at least one v1=")

    age_s = now_unix_s - parsed_ts
    if age_s > tolerance_s:
        raise BillingWebhookAuthError(f"Stale webhook timestamp outside replay tolerance ({age_s}s > {tolerance_s}s)")
    future_delta_s = parsed_ts - now_unix_s
    if future_delta_s > max_future_skew_s:
        raise BillingWebhookAuthError(
            f"Future webhook timestamp exceeds clock-skew bound ({future_delta_s}s > {max_future_skew_s}s)"
        )

    signed_payload = str(parsed_ts).encode("ascii") + b"." + raw_bytes
    expected_active = hmac.new(active_bytes, signed_payload, hashlib.sha256).hexdigest()
    expected_prev = hmac.new(prev_bytes, signed_payload, hashlib.sha256).hexdigest() if prev_bytes is not None else None

    matched_active = False
    matched_prev = False
    for candidate_sig in v1_signatures:
        if hmac.compare_digest(candidate_sig, expected_active):
            matched_active = True
        if expected_prev is not None and hmac.compare_digest(candidate_sig, expected_prev):
            matched_prev = True

    if matched_active:
        slot: Literal["active", "previous"] = "active"
    elif matched_prev:
        slot = "previous"
    else:
        raise BillingWebhookAuthError("No v1 signature matched active or previous signing secret")

    return VerifiedWebhookEnvelope(
        timestamp_s=parsed_ts,
        matched_key_slot=slot,
        payload_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        signature_count=len(v1_signatures),
    )


class BillingWebhookEvent(BaseModel):
    """Normalized provider billing webhook event with strict integer credit amounts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_event_id: str
    event_type: WebhookEventType
    tenant_id: str
    provider_customer_id: str
    provider_subscription_id: str
    provider_created_ts: int
    event_sequence_rank: int | None = None
    subscription_status: SubscriptionStatus | None = None
    plan_code: str = "pro_monthly"
    period_start_ts: int | None = None
    period_end_ts: int | None = None
    invoice_id: str | None = None
    charge_id: str | None = None
    dispute_id: str | None = None
    cycle_credits: int = 0
    clawback_credits: int = 0
    raw_payload_sha256: str | None = None

    @field_validator("provider_created_ts", mode="before")
    @classmethod
    def _check_created_ts(cls, v: object) -> int:
        return _require_strict_int(v, field_name="provider_created_ts", min_value=1)

    @field_validator("cycle_credits", "clawback_credits", mode="before")
    @classmethod
    def _check_int_credits(cls, v: object) -> int:
        return _require_strict_int(v, field_name="credits", min_value=0)

    @field_validator("event_sequence_rank", "period_start_ts", "period_end_ts", mode="before")
    @classmethod
    def _check_optional_ints(cls, v: object) -> int | None:
        if v is None:
            return None
        return _require_strict_int(v, field_name="timestamp_or_rank", min_value=0)

    @model_validator(mode="after")
    def _validate_event(self) -> BillingWebhookEvent:
        _validate_safe_id(self.provider_event_id, field_name="provider_event_id")
        _validate_safe_id(self.tenant_id, field_name="tenant_id")
        _validate_safe_id(self.provider_customer_id, field_name="provider_customer_id")
        _validate_safe_id(self.provider_subscription_id, field_name="provider_subscription_id")
        _validate_safe_id(self.plan_code, field_name="plan_code")
        for opt_name, opt_val in (
            ("invoice_id", self.invoice_id),
            ("charge_id", self.charge_id),
            ("dispute_id", self.dispute_id),
        ):
            if opt_val is not None:
                _validate_safe_id(opt_val, field_name=opt_name)
        if (
            self.period_start_ts is not None
            and self.period_end_ts is not None
            and self.period_end_ts < self.period_start_ts
        ):
            raise BillingValidationError("period_end_ts must be >= period_start_ts")
        if self.raw_payload_sha256 is not None and not _HEX64_RE.fullmatch(self.raw_payload_sha256.lower()):
            raise BillingValidationError("raw_payload_sha256 must be a 64-char lowercase hex SHA-256")
        return self

    def effective_rank(self) -> int:
        if self.event_sequence_rank is not None:
            return self.event_sequence_rank
        return _INTRINSIC_EVENT_RANK[self.event_type]

    def compute_payload_sha256(self, raw_payload: bytes | None = None) -> str:
        if raw_payload is not None:
            return hashlib.sha256(raw_payload).hexdigest()
        if self.raw_payload_sha256 is not None:
            return self.raw_payload_sha256.lower()
        dump = self.model_dump(mode="json", exclude={"raw_payload_sha256"})
        return _canonical_json_sha256(dump)


class LocalSubscriptionState(BaseModel):
    """Current tenant-isolated subscription state persisted in SQLite."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    provider_subscription_id: str
    provider_customer_id: str
    status: SubscriptionStatus
    plan_code: str
    period_start_ts: int
    period_end_ts: int
    entitlement_frozen: bool
    active_dispute_id: str | None = None
    last_applied_created_ts: int
    last_applied_seq_rank: int
    last_event_id: str


class CreditLedgerSnapshot(BaseModel):
    """Exact-integer credit balance and clawback deficit ledger for a subscription."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    provider_subscription_id: str
    available_credits: int
    reserved_credits: int
    negative_clawback_deficit: int
    lifetime_granted_credits: int
    lifetime_clawed_back_credits: int


class WebhookApplyOutcome(BaseModel):
    """Deterministic result of applying or deduplicating a billing webhook event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_event_id: str
    disposition: WebhookDisposition
    subscription: LocalSubscriptionState
    ledger: CreditLedgerSnapshot
    credits_granted: int
    credits_clawed_back_from_available: int
    deficit_recorded: int
    event_receipt_signature: str


class ProviderSubscriptionSnapshot(BaseModel):
    """Authoritative daily provider subscription row for drift reconciliation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_subscription_id: str
    provider_customer_id: str
    status: SubscriptionStatus
    plan_code: str
    period_start_ts: int
    period_end_ts: int
    latest_paid_invoice_id: str | None = None
    expected_cycle_credits: int = 0
    has_open_dispute: bool = False

    @field_validator("period_start_ts", "period_end_ts", "expected_cycle_credits", mode="before")
    @classmethod
    def _check_ints(cls, v: object) -> int:
        return _require_strict_int(v, field_name="snapshot_integer", min_value=0)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> ProviderSubscriptionSnapshot:
        _validate_safe_id(self.provider_subscription_id, field_name="provider_subscription_id")
        _validate_safe_id(self.provider_customer_id, field_name="provider_customer_id")
        _validate_safe_id(self.plan_code, field_name="plan_code")
        if self.latest_paid_invoice_id is not None:
            _validate_safe_id(self.latest_paid_invoice_id, field_name="latest_paid_invoice_id")
        if self.period_end_ts < self.period_start_ts:
            raise BillingValidationError("snapshot period_end_ts must be >= period_start_ts")
        return self


class HealActionSpec(BaseModel):
    """Deterministic remediation action emitted for a subscription drift finding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_subscription_id: str
    action_kind: HealActionKind
    detail: str
    credits_delta: int = 0


class SubscriptionDriftFinding(BaseModel):
    """Per-subscription reconciliation verdict comparing local DB vs provider snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_subscription_id: str
    drift_category: DriftCategory
    all_drift_categories: tuple[DriftCategory, ...]
    local_status: SubscriptionStatus | None = None
    provider_status: SubscriptionStatus | None = None
    heal_actions: tuple[HealActionSpec, ...]


class ReconciliationReceipt(BaseModel):
    """HMAC-SHA256 tamper-evident receipt over a daily subscription drift reconciliation run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_id: str
    run_id: str
    tenant_id: str
    reconciled_at_utc: str
    checked_count: int
    drift_counts: dict[str, int]
    findings_digest: str
    heal_actions_digest: str
    algorithm: Literal["hmac-sha256"] = "hmac-sha256"
    signature_hex: str

    def canonical_signing_bytes(self) -> bytes:
        payload = {
            "algorithm": self.algorithm,
            "checked_count": self.checked_count,
            "drift_counts": self.drift_counts,
            "findings_digest": self.findings_digest,
            "heal_actions_digest": self.heal_actions_digest,
            "receipt_id": self.receipt_id,
            "reconciled_at_utc": self.reconciled_at_utc,
            "run_id": self.run_id,
            "tenant_id": self.tenant_id,
        }
        return _canonical_json_bytes(payload)


class ReconciliationRunReport(BaseModel):
    """Full output of ``reconcile_subscription_snapshots``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    tenant_id: str
    checked_count: int
    findings: tuple[SubscriptionDriftFinding, ...]
    heal_actions: tuple[HealActionSpec, ...]
    receipt: ReconciliationReceipt


def verify_reconciliation_receipt(
    receipt: ReconciliationReceipt,
    signing_material: bytes | str | None = None,
    *,
    signing_secret: bytes | str | None = None,
) -> bool:
    """Verify ``ReconciliationReceipt`` HMAC-SHA256 signature (`422` on tamper)."""
    key_bytes = _normalize_key_bytes(
        signing_material,
        signing_secret,
        error_cls=BillingValidationError,
        label="reconciliation signing material",
    )
    expected = hmac.new(key_bytes, receipt.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, receipt.signature_hex):
        raise BillingValidationError("ReconciliationReceipt HMAC signature verification failed")
    return True


def reconcile_subscription_snapshots(
    *,
    tenant_id: str,
    local_subscriptions: Sequence[LocalSubscriptionState],
    provider_snapshots: Sequence[ProviderSubscriptionSnapshot],
    granted_invoice_keys: frozenset[tuple[str, int, str]] | set[tuple[str, int, str]] = frozenset(),
    signing_material: bytes | str | None = None,
    signing_secret: bytes | str | None = None,
    run_id: str | None = None,
    reconciled_at_utc: str | None = None,
) -> ReconciliationRunReport:
    """Compare local tenant subscriptions against provider snapshots and emit signed heal plan."""
    clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
    key_bytes = _normalize_key_bytes(
        signing_material,
        signing_secret,
        error_cls=BillingValidationError,
        label="reconciliation signing material",
    )

    local_map: dict[str, LocalSubscriptionState] = {}
    for loc in local_subscriptions:
        if loc.tenant_id != clean_tenant:
            raise BillingValidationError("local_subscriptions contained cross-tenant record")
        if loc.provider_subscription_id in local_map:
            raise BillingValidationError(f"Duplicate local subscription id: {loc.provider_subscription_id}")
        local_map[loc.provider_subscription_id] = loc

    provider_map: dict[str, ProviderSubscriptionSnapshot] = {}
    for snap in provider_snapshots:
        if snap.provider_subscription_id in provider_map:
            raise BillingValidationError(
                f"Duplicate provider snapshot subscription id: {snap.provider_subscription_id}"
            )
        provider_map[snap.provider_subscription_id] = snap

    all_sub_ids = sorted(set(local_map) | set(provider_map))
    findings: list[SubscriptionDriftFinding] = []
    all_heals: list[HealActionSpec] = []
    drift_counts: dict[str, int] = {
        "in_sync": 0,
        "status_mismatch": 0,
        "missing_locally": 0,
        "missing_in_provider": 0,
        "period_end_drift": 0,
        "credit_grant_missing": 0,
    }

    for sub_id in all_sub_ids:
        loc = local_map.get(sub_id)
        prov = provider_map.get(sub_id)

        if loc is None and prov is not None:
            heals: list[HealActionSpec] = [
                HealActionSpec(
                    provider_subscription_id=sub_id,
                    action_kind="backfill_local_subscription",
                    detail=(
                        f"Backfill missing local subscription '{sub_id}' "
                        f"with status='{prov.status}' and period=[{prov.period_start_ts}, {prov.period_end_ts}]"
                    ),
                )
            ]
            if (
                prov.latest_paid_invoice_id is not None
                and prov.expected_cycle_credits > 0
                and not prov.has_open_dispute
            ):
                heals.append(
                    HealActionSpec(
                        provider_subscription_id=sub_id,
                        action_kind="grant_missing_cycle_credits",
                        detail=(
                            f"Grant {prov.expected_cycle_credits} cycle credits "
                            f"for invoice '{prov.latest_paid_invoice_id}'"
                        ),
                        credits_delta=prov.expected_cycle_credits,
                    )
                )
            finding = SubscriptionDriftFinding(
                provider_subscription_id=sub_id,
                drift_category="missing_locally",
                all_drift_categories=("missing_locally",),
                local_status=None,
                provider_status=prov.status,
                heal_actions=tuple(heals),
            )
            drift_counts["missing_locally"] += 1
            findings.append(finding)
            all_heals.extend(heals)
            continue

        if loc is not None and prov is None:
            heal = HealActionSpec(
                provider_subscription_id=sub_id,
                action_kind="flag_orphaned_local_subscription",
                detail=(
                    f"Local subscription '{sub_id}' (status='{loc.status}') is absent from "
                    "provider snapshot; freeze renewals and queue operator audit"
                ),
            )
            finding = SubscriptionDriftFinding(
                provider_subscription_id=sub_id,
                drift_category="missing_in_provider",
                all_drift_categories=("missing_in_provider",),
                local_status=loc.status,
                provider_status=None,
                heal_actions=(heal,),
            )
            drift_counts["missing_in_provider"] += 1
            findings.append(finding)
            all_heals.append(heal)
            continue

        assert loc is not None and prov is not None
        expected_status: SubscriptionStatus = "disputed_frozen" if prov.has_open_dispute else prov.status
        cats: list[DriftCategory] = []
        sub_heals: list[HealActionSpec] = []

        if loc.status != expected_status:
            cats.append("status_mismatch")
            if expected_status == "disputed_frozen":
                sub_heals.append(
                    HealActionSpec(
                        provider_subscription_id=sub_id,
                        action_kind="freeze_disputed_entitlement",
                        detail=f"Freeze '{sub_id}' due to open provider dispute",
                    )
                )
            else:
                sub_heals.append(
                    HealActionSpec(
                        provider_subscription_id=sub_id,
                        action_kind="sync_local_status",
                        detail=f"Update local status '{loc.status}' -> '{expected_status}'",
                    )
                )

        if loc.period_end_ts != prov.period_end_ts or loc.period_start_ts != prov.period_start_ts:
            cats.append("period_end_drift")
            sub_heals.append(
                HealActionSpec(
                    provider_subscription_id=sub_id,
                    action_kind="sync_period_bounds",
                    detail=(
                        f"Sync period [{loc.period_start_ts}, {loc.period_end_ts}] -> "
                        f"[{prov.period_start_ts}, {prov.period_end_ts}]"
                    ),
                )
            )

        if (
            prov.latest_paid_invoice_id is not None
            and prov.expected_cycle_credits > 0
            and not prov.has_open_dispute
            and (sub_id, prov.period_start_ts, prov.latest_paid_invoice_id) not in granted_invoice_keys
        ):
            cats.append("credit_grant_missing")
            sub_heals.append(
                HealActionSpec(
                    provider_subscription_id=sub_id,
                    action_kind="grant_missing_cycle_credits",
                    detail=(
                        f"Grant missing {prov.expected_cycle_credits} credits "
                        f"for paid invoice '{prov.latest_paid_invoice_id}'"
                    ),
                    credits_delta=prov.expected_cycle_credits,
                )
            )

        if not cats:
            primary: DriftCategory = "in_sync"
            cats = ["in_sync"]
            sub_heals = [
                HealActionSpec(
                    provider_subscription_id=sub_id,
                    action_kind="noop",
                    detail="Local subscription and credit grants match provider snapshot",
                )
            ]
        else:
            primary = cats[0]

        drift_counts[primary] += 1
        findings.append(
            SubscriptionDriftFinding(
                provider_subscription_id=sub_id,
                drift_category=primary,
                all_drift_categories=tuple(cats),
                local_status=loc.status,
                provider_status=expected_status,
                heal_actions=tuple(sub_heals),
            )
        )
        all_heals.extend(h for h in sub_heals if h.action_kind != "noop")

    rid = run_id or f"recrun_{uuid.uuid4().hex}"
    rcpt_id = f"recrcpt_{uuid.uuid4().hex}"
    ts_utc = reconciled_at_utc or datetime.now(UTC).isoformat()

    findings_digest = _canonical_json_sha256([f.model_dump(mode="json") for f in findings])
    heals_digest = _canonical_json_sha256([h.model_dump(mode="json") for h in all_heals])

    unsigned = ReconciliationReceipt(
        receipt_id=rcpt_id,
        run_id=rid,
        tenant_id=clean_tenant,
        reconciled_at_utc=ts_utc,
        checked_count=len(all_sub_ids),
        drift_counts=drift_counts,
        findings_digest=findings_digest,
        heal_actions_digest=heals_digest,
        signature_hex="0" * 64,
    )
    sig = hmac.new(key_bytes, unsigned.canonical_signing_bytes(), hashlib.sha256).hexdigest()
    signed_receipt = unsigned.model_copy(update={"signature_hex": sig})

    return ReconciliationRunReport(
        run_id=rid,
        tenant_id=clean_tenant,
        checked_count=len(all_sub_ids),
        findings=tuple(findings),
        heal_actions=tuple(all_heals),
        receipt=signed_receipt,
    )


def _is_allowed_platform_root_symlink(candidate: Path) -> bool:
    if sys.platform != "darwin":
        return False
    if candidate.parent != Path(candidate.anchor):
        return False
    try:
        target = str(os.readlink(candidate))
    except OSError:
        return False
    return target.startswith("private/")


def _validate_safe_sqlite_path(db_path: Path | str) -> Path:
    expanded = Path(db_path).expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded

    current = Path(expanded.anchor)
    for part in expanded.parts[1:]:
        current = current / part
        if current.is_symlink() and not _is_allowed_platform_root_symlink(current):
            raise BillingValidationError(f"Symlink component prohibited for SQLite path: {current}")

    parent = expanded.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() and not _is_allowed_platform_root_symlink(parent):
        raise BillingValidationError(f"Symlink parent directory prohibited: {parent}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(expanded), flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EPERM, errno.EACCES}:
            raise BillingValidationError(f"Refusing unsafe or symlinked SQLite file path: {expanded}") from exc
        raise
    else:
        os.close(fd)

    return expanded


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS billing_subscriptions (
    provider_subscription_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    plan_code TEXT NOT NULL,
    period_start_ts INTEGER NOT NULL,
    period_end_ts INTEGER NOT NULL,
    entitlement_frozen INTEGER NOT NULL DEFAULT 0,
    active_dispute_id TEXT,
    last_applied_created_ts INTEGER NOT NULL,
    last_applied_seq_rank INTEGER NOT NULL,
    last_event_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_billing_subs_tenant
    ON billing_subscriptions (tenant_id, provider_subscription_id);

CREATE TABLE IF NOT EXISTS billing_credit_balances (
    provider_subscription_id TEXT PRIMARY KEY
        REFERENCES billing_subscriptions(provider_subscription_id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    available_credits INTEGER NOT NULL CHECK (available_credits >= 0),
    reserved_credits INTEGER NOT NULL CHECK (reserved_credits >= 0),
    negative_clawback_deficit INTEGER NOT NULL CHECK (negative_clawback_deficit >= 0),
    lifetime_granted_credits INTEGER NOT NULL CHECK (lifetime_granted_credits >= 0),
    lifetime_clawed_back_credits INTEGER NOT NULL CHECK (lifetime_clawed_back_credits >= 0)
);

CREATE TABLE IF NOT EXISTS billing_credit_grants (
    grant_key TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_subscription_id TEXT NOT NULL
        REFERENCES billing_subscriptions(provider_subscription_id) ON DELETE CASCADE,
    period_start_ts INTEGER NOT NULL,
    invoice_id TEXT NOT NULL,
    credits_granted INTEGER NOT NULL CHECK (credits_granted >= 0),
    source_event_id TEXT NOT NULL,
    UNIQUE (provider_subscription_id, period_start_ts, invoice_id)
);

CREATE TABLE IF NOT EXISTS billing_credit_clawbacks (
    clawback_key TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_subscription_id TEXT NOT NULL
        REFERENCES billing_subscriptions(provider_subscription_id) ON DELETE CASCADE,
    deducted_available INTEGER NOT NULL CHECK (deducted_available >= 0),
    deficit_recorded INTEGER NOT NULL CHECK (deficit_recorded >= 0),
    source_event_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_credit_usages (
    usage_key TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_subscription_id TEXT NOT NULL
        REFERENCES billing_subscriptions(provider_subscription_id) ON DELETE CASCADE,
    usage_id TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    UNIQUE (tenant_id, usage_id)
);

CREATE TABLE IF NOT EXISTS billing_webhook_events (
    provider_event_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_subscription_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    provider_created_ts INTEGER NOT NULL,
    effective_seq_rank INTEGER NOT NULL,
    payload_sha256 TEXT NOT NULL,
    disposition TEXT NOT NULL,
    credits_granted INTEGER NOT NULL,
    credits_clawed_back INTEGER NOT NULL,
    deficit_recorded INTEGER NOT NULL,
    receipt_signature_hex TEXT NOT NULL,
    processed_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_dispute_resolutions (
    resolution_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_subscription_id TEXT NOT NULL
        REFERENCES billing_subscriptions(provider_subscription_id) ON DELETE CASCADE,
    dispute_id TEXT NOT NULL,
    resolution TEXT NOT NULL,
    restored_status TEXT NOT NULL,
    operator_note TEXT NOT NULL,
    resolved_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS billing_reconciliation_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    checked_count INTEGER NOT NULL,
    findings_json TEXT NOT NULL,
    heal_actions_json TEXT NOT NULL,
    drift_counts_json TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    reconciled_at_utc TEXT NOT NULL,
    findings_digest TEXT NOT NULL,
    heal_actions_digest TEXT NOT NULL,
    receipt_signature_hex TEXT NOT NULL
);
"""


def _derive_target_status(
    event: BillingWebhookEvent,
    current_status: SubscriptionStatus | None,
) -> SubscriptionStatus:
    if event.event_type == "charge.dispute.created":
        return "disputed_frozen"
    if current_status == "disputed_frozen":
        return "disputed_frozen"
    if event.event_type == "customer.subscription.deleted":
        return "canceled"
    if event.subscription_status is not None:
        return event.subscription_status
    if event.event_type in ("checkout.session.completed", "invoice.paid"):
        return "active"
    if event.event_type == "invoice.payment_failed":
        return "past_due"
    return current_status or "active"


class BillingReconcilerStore:
    """Tenant-isolated SQLite WAL store for atomic webhook reconciliation and credit custody."""

    def __init__(
        self,
        db_path: Path | str,
        signing_material: bytes | str | None = None,
        *,
        signing_secret: bytes | str | None = None,
    ) -> None:
        self._db_path = _validate_safe_sqlite_path(db_path)
        self._key_bytes = _normalize_key_bytes(
            signing_material,
            signing_secret,
            error_cls=BillingValidationError,
            label="store signing material",
        )
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def __repr__(self) -> str:
        return f"BillingReconcilerStore(db_path={str(self._db_path)!r}, signing_key={_REDACTED_REPR})"

    def __str__(self) -> str:
        return self.__repr__()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink():
            raise BillingValidationError(f"Refusing symlinked SQLite file path: {self._db_path}")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @contextlib.contextmanager
    def _immediate_tx(self, conn: sqlite3.Connection) -> Iterator[None]:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def inspect_pragmas(self) -> dict[str, int | str]:
        """Return active SQLite ``journal_mode``, ``busy_timeout``, and ``foreign_keys`` pragmas."""
        conn = self._connect()
        try:
            jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0])
            bt = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            fk = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        finally:
            conn.close()
        return {"journal_mode": jm, "busy_timeout": bt, "foreign_keys": fk}

    def _sign_event_audit(
        self,
        *,
        provider_event_id: str,
        tenant_id: str,
        provider_subscription_id: str,
        payload_sha256: str,
        disposition: WebhookDisposition,
        credits_granted: int,
        credits_clawed_back: int,
        deficit_recorded: int,
    ) -> str:
        msg = _canonical_json_bytes(
            {
                "credits_clawed_back": credits_clawed_back,
                "credits_granted": credits_granted,
                "deficit_recorded": deficit_recorded,
                "disposition": disposition,
                "payload_sha256": payload_sha256,
                "provider_event_id": provider_event_id,
                "provider_subscription_id": provider_subscription_id,
                "tenant_id": tenant_id,
            }
        )
        return hmac.new(self._key_bytes, msg, hashlib.sha256).hexdigest()

    def apply_subscription_webhook_event(
        self,
        event: BillingWebhookEvent,
        *,
        raw_payload: bytes | None = None,
    ) -> WebhookApplyOutcome:
        """Atomically process a provider webhook with idempotency, ordering, and credit custody."""
        payload_hash = event.compute_payload_sha256(raw_payload)
        eff_rank = event.effective_rank()
        now_utc = datetime.now(UTC).isoformat()

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                existing_evt = conn.execute(
                    "SELECT * FROM billing_webhook_events WHERE provider_event_id = ?",
                    (event.provider_event_id,),
                ).fetchone()
                if existing_evt is not None:
                    if (
                        str(existing_evt["payload_sha256"]) != payload_hash
                        or str(existing_evt["tenant_id"]) != event.tenant_id
                    ):
                        raise BillingEventConflictError(
                            f"provider_event_id '{event.provider_event_id}' collided with mutated payload"
                        )
                    sub_state = self._fetch_subscription_row(
                        conn,
                        tenant_id=event.tenant_id,
                        provider_subscription_id=event.provider_subscription_id,
                    )
                    ledger_state = self._fetch_ledger_row(
                        conn,
                        tenant_id=event.tenant_id,
                        provider_subscription_id=event.provider_subscription_id,
                    )
                    return WebhookApplyOutcome(
                        provider_event_id=event.provider_event_id,
                        disposition="duplicate_noop",
                        subscription=sub_state,
                        ledger=ledger_state,
                        credits_granted=0,
                        credits_clawed_back_from_available=0,
                        deficit_recorded=0,
                        event_receipt_signature=str(existing_evt["receipt_signature_hex"]),
                    )

                sub_row = conn.execute(
                    "SELECT * FROM billing_subscriptions WHERE provider_subscription_id = ?",
                    (event.provider_subscription_id,),
                ).fetchone()
                if sub_row is not None and str(sub_row["tenant_id"]) != event.tenant_id:
                    raise BillingEventConflictError(
                        f"provider_subscription_id '{event.provider_subscription_id}' belongs to another tenant"
                    )

                credits_granted = 0
                deducted_avail = 0
                deficit_added = 0

                if sub_row is not None:
                    hwm_key = (
                        int(sub_row["last_applied_created_ts"]),
                        int(sub_row["last_applied_seq_rank"]),
                    )
                    incoming_key = (event.provider_created_ts, eff_rank)
                    if incoming_key < hwm_key:
                        sig = self._sign_event_audit(
                            provider_event_id=event.provider_event_id,
                            tenant_id=event.tenant_id,
                            provider_subscription_id=event.provider_subscription_id,
                            payload_sha256=payload_hash,
                            disposition="ignored_stale_out_of_order",
                            credits_granted=0,
                            credits_clawed_back=0,
                            deficit_recorded=0,
                        )
                        conn.execute(
                            """
                            INSERT INTO billing_webhook_events (
                                provider_event_id, tenant_id, provider_subscription_id, event_type,
                                provider_created_ts, effective_seq_rank, payload_sha256, disposition,
                                credits_granted, credits_clawed_back, deficit_recorded,
                                receipt_signature_hex, processed_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?)
                            """,
                            (
                                event.provider_event_id,
                                event.tenant_id,
                                event.provider_subscription_id,
                                event.event_type,
                                event.provider_created_ts,
                                eff_rank,
                                payload_hash,
                                "ignored_stale_out_of_order",
                                sig,
                                now_utc,
                            ),
                        )
                        sub_state = self._row_to_subscription(sub_row)
                        ledger_state = self._fetch_ledger_row(
                            conn,
                            tenant_id=event.tenant_id,
                            provider_subscription_id=event.provider_subscription_id,
                        )
                        return WebhookApplyOutcome(
                            provider_event_id=event.provider_event_id,
                            disposition="ignored_stale_out_of_order",
                            subscription=sub_state,
                            ledger=ledger_state,
                            credits_granted=0,
                            credits_clawed_back_from_available=0,
                            deficit_recorded=0,
                            event_receipt_signature=sig,
                        )

                if sub_row is None:
                    p_start = event.period_start_ts if event.period_start_ts is not None else event.provider_created_ts
                    p_end = event.period_end_ts if event.period_end_ts is not None else p_start
                    new_status = _derive_target_status(event, None)
                    frozen_flag = 1 if new_status == "disputed_frozen" else 0
                    active_disp = event.dispute_id if event.event_type == "charge.dispute.created" else None
                    conn.execute(
                        """
                        INSERT INTO billing_subscriptions (
                            provider_subscription_id, tenant_id, provider_customer_id, status,
                            plan_code, period_start_ts, period_end_ts, entitlement_frozen,
                            active_dispute_id, last_applied_created_ts, last_applied_seq_rank,
                            last_event_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event.provider_subscription_id,
                            event.tenant_id,
                            event.provider_customer_id,
                            new_status,
                            event.plan_code,
                            p_start,
                            p_end,
                            frozen_flag,
                            active_disp,
                            event.provider_created_ts,
                            eff_rank,
                            event.provider_event_id,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO billing_credit_balances (
                            provider_subscription_id, tenant_id, available_credits,
                            reserved_credits, negative_clawback_deficit,
                            lifetime_granted_credits, lifetime_clawed_back_credits
                        ) VALUES (?, ?, 0, 0, 0, 0, 0)
                        """,
                        (event.provider_subscription_id, event.tenant_id),
                    )
                else:
                    cur_status: SubscriptionStatus = sub_row["status"]
                    new_status = _derive_target_status(event, cur_status)
                    frozen_flag = (
                        1 if (new_status == "disputed_frozen" or int(sub_row["entitlement_frozen"]) == 1) else 0
                    )
                    if frozen_flag == 1:
                        new_status = "disputed_frozen"
                    active_disp = (
                        event.dispute_id
                        if event.event_type == "charge.dispute.created"
                        else sub_row["active_dispute_id"]
                    )
                    p_start = (
                        event.period_start_ts if event.period_start_ts is not None else int(sub_row["period_start_ts"])
                    )
                    p_end = (
                        max(int(sub_row["period_end_ts"]), event.period_end_ts)
                        if event.period_end_ts is not None
                        else int(sub_row["period_end_ts"])
                    )
                    p_end = max(p_start, p_end)
                    conn.execute(
                        """
                        UPDATE billing_subscriptions
                        SET status = ?,
                            plan_code = ?,
                            period_start_ts = ?,
                            period_end_ts = ?,
                            entitlement_frozen = ?,
                            active_dispute_id = ?,
                            last_applied_created_ts = ?,
                            last_applied_seq_rank = ?,
                            last_event_id = ?
                        WHERE provider_subscription_id = ? AND tenant_id = ?
                        """,
                        (
                            new_status,
                            event.plan_code,
                            p_start,
                            p_end,
                            frozen_flag,
                            active_disp,
                            event.provider_created_ts,
                            eff_rank,
                            event.provider_event_id,
                            event.provider_subscription_id,
                            event.tenant_id,
                        ),
                    )

                if event.event_type == "invoice.paid" and event.cycle_credits > 0:
                    inv_id = event.invoice_id or f"inv_evt_{event.provider_event_id}"
                    eff_period_start = (
                        event.period_start_ts if event.period_start_ts is not None else event.provider_created_ts
                    )
                    grant_row = conn.execute(
                        """
                        SELECT grant_key FROM billing_credit_grants
                        WHERE provider_subscription_id = ? AND period_start_ts = ? AND invoice_id = ?
                        """,
                        (event.provider_subscription_id, eff_period_start, inv_id),
                    ).fetchone()
                    if grant_row is None:
                        g_key = f"{event.provider_subscription_id}:{eff_period_start}:{inv_id}"
                        conn.execute(
                            """
                            INSERT INTO billing_credit_grants (
                                grant_key, tenant_id, provider_subscription_id, period_start_ts,
                                invoice_id, credits_granted, source_event_id
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                g_key,
                                event.tenant_id,
                                event.provider_subscription_id,
                                eff_period_start,
                                inv_id,
                                event.cycle_credits,
                                event.provider_event_id,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE billing_credit_balances
                            SET available_credits = available_credits + ?,
                                lifetime_granted_credits = lifetime_granted_credits + ?
                            WHERE provider_subscription_id = ? AND tenant_id = ?
                            """,
                            (
                                event.cycle_credits,
                                event.cycle_credits,
                                event.provider_subscription_id,
                                event.tenant_id,
                            ),
                        )
                        credits_granted = event.cycle_credits

                if event.event_type in ("charge.refunded", "charge.dispute.created") and event.clawback_credits > 0:
                    ref_anchor = event.dispute_id or event.charge_id or f"evt_{event.provider_event_id}"
                    cb_key = f"{event.provider_subscription_id}:{event.event_type}:{ref_anchor}"
                    existing_cb = conn.execute(
                        "SELECT clawback_key FROM billing_credit_clawbacks WHERE clawback_key = ?",
                        (cb_key,),
                    ).fetchone()
                    if existing_cb is None:
                        bal_row = conn.execute(
                            """
                            SELECT available_credits FROM billing_credit_balances
                            WHERE provider_subscription_id = ? AND tenant_id = ?
                            """,
                            (event.provider_subscription_id, event.tenant_id),
                        ).fetchone()
                        assert bal_row is not None
                        cur_avail = int(bal_row["available_credits"])
                        deducted_avail = min(cur_avail, event.clawback_credits)
                        deficit_added = event.clawback_credits - deducted_avail
                        new_avail = cur_avail - deducted_avail

                        conn.execute(
                            """
                            INSERT INTO billing_credit_clawbacks (
                                clawback_key, tenant_id, provider_subscription_id,
                                deducted_available, deficit_recorded, source_event_id
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                cb_key,
                                event.tenant_id,
                                event.provider_subscription_id,
                                deducted_avail,
                                deficit_added,
                                event.provider_event_id,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE billing_credit_balances
                            SET available_credits = ?,
                                negative_clawback_deficit = negative_clawback_deficit + ?,
                                lifetime_clawed_back_credits = lifetime_clawed_back_credits + ?
                            WHERE provider_subscription_id = ? AND tenant_id = ?
                            """,
                            (
                                new_avail,
                                deficit_added,
                                event.clawback_credits,
                                event.provider_subscription_id,
                                event.tenant_id,
                            ),
                        )

                sig = self._sign_event_audit(
                    provider_event_id=event.provider_event_id,
                    tenant_id=event.tenant_id,
                    provider_subscription_id=event.provider_subscription_id,
                    payload_sha256=payload_hash,
                    disposition="applied",
                    credits_granted=credits_granted,
                    credits_clawed_back=deducted_avail,
                    deficit_recorded=deficit_added,
                )
                conn.execute(
                    """
                    INSERT INTO billing_webhook_events (
                        provider_event_id, tenant_id, provider_subscription_id, event_type,
                        provider_created_ts, effective_seq_rank, payload_sha256, disposition,
                        credits_granted, credits_clawed_back, deficit_recorded,
                        receipt_signature_hex, processed_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?, ?)
                    """,
                    (
                        event.provider_event_id,
                        event.tenant_id,
                        event.provider_subscription_id,
                        event.event_type,
                        event.provider_created_ts,
                        eff_rank,
                        payload_hash,
                        credits_granted,
                        deducted_avail,
                        deficit_added,
                        sig,
                        now_utc,
                    ),
                )

                final_sub = self._fetch_subscription_row(
                    conn,
                    tenant_id=event.tenant_id,
                    provider_subscription_id=event.provider_subscription_id,
                )
                final_ledger = self._fetch_ledger_row(
                    conn,
                    tenant_id=event.tenant_id,
                    provider_subscription_id=event.provider_subscription_id,
                )
                return WebhookApplyOutcome(
                    provider_event_id=event.provider_event_id,
                    disposition="applied",
                    subscription=final_sub,
                    ledger=final_ledger,
                    credits_granted=credits_granted,
                    credits_clawed_back_from_available=deducted_avail,
                    deficit_recorded=deficit_added,
                    event_receipt_signature=sig,
                )
        finally:
            conn.close()

    def consume_credits(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
        amount: int,
        usage_id: str,
    ) -> CreditLedgerSnapshot:
        """Atomically deduct exact integer credits (`422` if frozen or insufficient, idempotent by `usage_id`)."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        clean_usage = _validate_safe_id(usage_id, field_name="usage_id")
        strict_amt = _require_strict_int(amount, field_name="amount", min_value=1)

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                sub = self._fetch_subscription_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if sub.entitlement_frozen:
                    raise BillingValidationError(
                        f"Subscription '{clean_sub}' entitlement is frozen due to active dispute"
                    )

                existing_usage = conn.execute(
                    "SELECT * FROM billing_credit_usages WHERE tenant_id = ? AND usage_id = ?",
                    (clean_tenant, clean_usage),
                ).fetchone()
                if existing_usage is not None:
                    if (
                        str(existing_usage["provider_subscription_id"]) != clean_sub
                        or int(existing_usage["amount"]) != strict_amt
                    ):
                        raise BillingEventConflictError(
                            f"usage_id '{clean_usage}' already committed with different parameters"
                        )
                    return self._fetch_ledger_row(
                        conn,
                        tenant_id=clean_tenant,
                        provider_subscription_id=clean_sub,
                    )

                ledger = self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if ledger.available_credits < strict_amt:
                    raise BillingValidationError(
                        f"Insufficient available credits ({ledger.available_credits} < {strict_amt})"
                    )

                conn.execute(
                    """
                    INSERT INTO billing_credit_usages (
                        usage_key, tenant_id, provider_subscription_id, usage_id, amount
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        f"{clean_tenant}:{clean_usage}",
                        clean_tenant,
                        clean_sub,
                        clean_usage,
                        strict_amt,
                    ),
                )
                conn.execute(
                    """
                    UPDATE billing_credit_balances
                    SET available_credits = available_credits - ?
                    WHERE provider_subscription_id = ? AND tenant_id = ?
                    """,
                    (strict_amt, clean_sub, clean_tenant),
                )
                return self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
        finally:
            conn.close()

    def reserve_credits(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
        amount: int,
    ) -> CreditLedgerSnapshot:
        """Move exact integer credits from ``available_credits`` into ``reserved_credits``."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        strict_amt = _require_strict_int(amount, field_name="amount", min_value=1)

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                sub = self._fetch_subscription_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if sub.entitlement_frozen:
                    raise BillingValidationError(
                        f"Subscription '{clean_sub}' entitlement is frozen due to active dispute"
                    )
                ledger = self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if ledger.available_credits < strict_amt:
                    raise BillingValidationError(
                        f"Insufficient available credits to reserve ({ledger.available_credits} < {strict_amt})"
                    )
                conn.execute(
                    """
                    UPDATE billing_credit_balances
                    SET available_credits = available_credits - ?,
                        reserved_credits = reserved_credits + ?
                    WHERE provider_subscription_id = ? AND tenant_id = ?
                    """,
                    (strict_amt, strict_amt, clean_sub, clean_tenant),
                )
                return self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
        finally:
            conn.close()

    def settle_reserved_credits(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
        reserved_amount: int,
        consumed_amount: int,
    ) -> CreditLedgerSnapshot:
        """Settle ``reserved_amount`` by finalizing ``consumed_amount`` and returning remainder."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        strict_res = _require_strict_int(reserved_amount, field_name="reserved_amount", min_value=1)
        strict_con = _require_strict_int(consumed_amount, field_name="consumed_amount", min_value=0)
        if strict_con > strict_res:
            raise BillingValidationError("consumed_amount cannot exceed reserved_amount")
        refund_to_avail = strict_res - strict_con

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                ledger = self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if ledger.reserved_credits < strict_res:
                    raise BillingValidationError(
                        f"Insufficient reserved_credits ({ledger.reserved_credits} < {strict_res})"
                    )
                conn.execute(
                    """
                    UPDATE billing_credit_balances
                    SET reserved_credits = reserved_credits - ?,
                        available_credits = available_credits + ?
                    WHERE provider_subscription_id = ? AND tenant_id = ?
                    """,
                    (strict_res, refund_to_avail, clean_sub, clean_tenant),
                )
                return self._fetch_ledger_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
        finally:
            conn.close()

    def resolve_dispute_operator(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
        dispute_id: str,
        resolution: Literal["won_unfreeze", "lost_cancel"],
        restored_status: Literal["active", "past_due", "canceled"] = "active",
        operator_note: str,
    ) -> LocalSubscriptionState:
        """Explicit operator dispute resolution required to clear ``disputed_frozen`` state."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        clean_disp = _validate_safe_id(dispute_id, field_name="dispute_id")
        note = operator_note.strip()
        if not note or len(note) > 500:
            raise BillingValidationError("operator_note must be 1..500 characters")
        if resolution not in ("won_unfreeze", "lost_cancel"):
            raise BillingValidationError("resolution must be 'won_unfreeze' or 'lost_cancel'")

        final_status: SubscriptionStatus = "canceled" if resolution == "lost_cancel" else restored_status
        final_frozen = 0 if resolution == "won_unfreeze" else 1

        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                current = self._fetch_subscription_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
                if current.status != "disputed_frozen":
                    raise BillingValidationError(f"Subscription '{clean_sub}' is not in disputed_frozen state")
                if current.active_dispute_id is not None and current.active_dispute_id != clean_disp:
                    raise BillingValidationError(
                        f"Active dispute_id '{current.active_dispute_id}' does not match '{clean_disp}'"
                    )

                conn.execute(
                    """
                    INSERT INTO billing_dispute_resolutions (
                        resolution_id, tenant_id, provider_subscription_id, dispute_id,
                        resolution, restored_status, operator_note, resolved_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"dpres_{uuid.uuid4().hex}",
                        clean_tenant,
                        clean_sub,
                        clean_disp,
                        resolution,
                        final_status,
                        note,
                        datetime.now(UTC).isoformat(),
                    ),
                )
                conn.execute(
                    """
                    UPDATE billing_subscriptions
                    SET status = ?,
                        entitlement_frozen = ?,
                        active_dispute_id = NULL
                    WHERE provider_subscription_id = ? AND tenant_id = ?
                    """,
                    (final_status, final_frozen, clean_sub, clean_tenant),
                )
                return self._fetch_subscription_row(
                    conn,
                    tenant_id=clean_tenant,
                    provider_subscription_id=clean_sub,
                )
        finally:
            conn.close()

    def get_subscription(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
    ) -> LocalSubscriptionState:
        """Fetch tenant-isolated subscription state (`404` on missing or cross-tenant)."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        conn = self._connect()
        try:
            return self._fetch_subscription_row(
                conn,
                tenant_id=clean_tenant,
                provider_subscription_id=clean_sub,
            )
        finally:
            conn.close()

    def get_credit_balance(
        self,
        *,
        tenant_id: str,
        provider_subscription_id: str,
    ) -> CreditLedgerSnapshot:
        """Fetch tenant-isolated integer credit balance (`404` on missing or cross-tenant)."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_sub = _validate_safe_id(
            provider_subscription_id,
            field_name="provider_subscription_id",
        )
        conn = self._connect()
        try:
            return self._fetch_ledger_row(
                conn,
                tenant_id=clean_tenant,
                provider_subscription_id=clean_sub,
            )
        finally:
            conn.close()

    def list_subscriptions(self, *, tenant_id: str) -> tuple[LocalSubscriptionState, ...]:
        """List all local subscription records belonging to ``tenant_id``."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM billing_subscriptions
                WHERE tenant_id = ?
                ORDER BY provider_subscription_id ASC
                """,
                (clean_tenant,),
            ).fetchall()
        finally:
            conn.close()
        return tuple(self._row_to_subscription(r) for r in rows)

    def list_granted_invoice_keys(self, *, tenant_id: str) -> frozenset[tuple[str, int, str]]:
        """List all granted ``(provider_subscription_id, period_start_ts, invoice_id)`` keys."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT provider_subscription_id, period_start_ts, invoice_id
                FROM billing_credit_grants
                WHERE tenant_id = ?
                """,
                (clean_tenant,),
            ).fetchall()
        finally:
            conn.close()
        return frozenset(
            (str(r["provider_subscription_id"]), int(r["period_start_ts"]), str(r["invoice_id"])) for r in rows
        )

    def reconcile_tenant_subscriptions(
        self,
        *,
        tenant_id: str,
        provider_snapshots: Sequence[ProviderSubscriptionSnapshot],
    ) -> ReconciliationRunReport:
        """Run DB-vs-provider drift reconciliation for ``tenant_id`` and persist signed receipt."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        conn = self._connect()
        try:
            with self._immediate_tx(conn):
                sub_rows = conn.execute(
                    """
                    SELECT * FROM billing_subscriptions
                    WHERE tenant_id = ?
                    ORDER BY provider_subscription_id ASC
                    """,
                    (clean_tenant,),
                ).fetchall()
                grant_rows = conn.execute(
                    """
                    SELECT provider_subscription_id, period_start_ts, invoice_id
                    FROM billing_credit_grants
                    WHERE tenant_id = ?
                    """,
                    (clean_tenant,),
                ).fetchall()
                local_subs = [self._row_to_subscription(r) for r in sub_rows]
                grant_keys = frozenset(
                    (
                        str(r["provider_subscription_id"]),
                        int(r["period_start_ts"]),
                        str(r["invoice_id"]),
                    )
                    for r in grant_rows
                )
                report = reconcile_subscription_snapshots(
                    tenant_id=clean_tenant,
                    local_subscriptions=local_subs,
                    provider_snapshots=provider_snapshots,
                    granted_invoice_keys=grant_keys,
                    signing_material=self._key_bytes,
                )
                conn.execute(
                    """
                    INSERT INTO billing_reconciliation_runs (
                        run_id, tenant_id, checked_count, findings_json, heal_actions_json,
                        drift_counts_json, receipt_id, reconciled_at_utc, findings_digest,
                        heal_actions_digest, receipt_signature_hex
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report.run_id,
                        clean_tenant,
                        report.checked_count,
                        json.dumps([f.model_dump(mode="json") for f in report.findings], sort_keys=True),
                        json.dumps(
                            [h.model_dump(mode="json") for h in report.heal_actions],
                            sort_keys=True,
                        ),
                        json.dumps(report.receipt.drift_counts, sort_keys=True),
                        report.receipt.receipt_id,
                        report.receipt.reconciled_at_utc,
                        report.receipt.findings_digest,
                        report.receipt.heal_actions_digest,
                        report.receipt.signature_hex,
                    ),
                )
                return report
        finally:
            conn.close()

    def get_reconciliation_run(
        self,
        *,
        tenant_id: str,
        run_id: str,
    ) -> ReconciliationRunReport:
        """Fetch a persisted reconciliation run (`404` cross-tenant, `422` on HMAC tamper)."""
        clean_tenant = _validate_safe_id(tenant_id, field_name="tenant_id")
        clean_run = _validate_safe_id(run_id, field_name="run_id")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM billing_reconciliation_runs WHERE run_id = ? AND tenant_id = ?",
                (clean_run, clean_tenant),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise BillingTenantNotFoundError(f"Reconciliation run '{clean_run}' not found")

        raw_findings = json.loads(str(row["findings_json"]))
        raw_heals = json.loads(str(row["heal_actions_json"]))
        drift_counts = json.loads(str(row["drift_counts_json"]))

        findings = tuple(SubscriptionDriftFinding.model_validate(item) for item in raw_findings)
        heals = tuple(HealActionSpec.model_validate(item) for item in raw_heals)

        computed_findings_digest = _canonical_json_sha256([f.model_dump(mode="json") for f in findings])
        computed_heals_digest = _canonical_json_sha256([h.model_dump(mode="json") for h in heals])
        if computed_findings_digest != str(row["findings_digest"]) or computed_heals_digest != str(
            row["heal_actions_digest"]
        ):
            raise BillingValidationError("Stored reconciliation run payload digest mismatch")

        receipt = ReconciliationReceipt(
            receipt_id=str(row["receipt_id"]),
            run_id=str(row["run_id"]),
            tenant_id=str(row["tenant_id"]),
            reconciled_at_utc=str(row["reconciled_at_utc"]),
            checked_count=int(row["checked_count"]),
            drift_counts=drift_counts,
            findings_digest=str(row["findings_digest"]),
            heal_actions_digest=str(row["heal_actions_digest"]),
            signature_hex=str(row["receipt_signature_hex"]),
        )
        verify_reconciliation_receipt(receipt, signing_material=self._key_bytes)

        return ReconciliationRunReport(
            run_id=receipt.run_id,
            tenant_id=receipt.tenant_id,
            checked_count=receipt.checked_count,
            findings=findings,
            heal_actions=heals,
            receipt=receipt,
        )

    def _fetch_subscription_row(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        provider_subscription_id: str,
    ) -> LocalSubscriptionState:
        row = conn.execute(
            """
            SELECT * FROM billing_subscriptions
            WHERE provider_subscription_id = ? AND tenant_id = ?
            """,
            (provider_subscription_id, tenant_id),
        ).fetchone()
        if row is None:
            raise BillingTenantNotFoundError(f"Subscription '{provider_subscription_id}' not found for tenant")
        return self._row_to_subscription(row)

    def _fetch_ledger_row(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        provider_subscription_id: str,
    ) -> CreditLedgerSnapshot:
        row = conn.execute(
            """
            SELECT * FROM billing_credit_balances
            WHERE provider_subscription_id = ? AND tenant_id = ?
            """,
            (provider_subscription_id, tenant_id),
        ).fetchone()
        if row is None:
            raise BillingTenantNotFoundError(f"Credit ledger '{provider_subscription_id}' not found for tenant")
        return CreditLedgerSnapshot(
            tenant_id=str(row["tenant_id"]),
            provider_subscription_id=str(row["provider_subscription_id"]),
            available_credits=int(row["available_credits"]),
            reserved_credits=int(row["reserved_credits"]),
            negative_clawback_deficit=int(row["negative_clawback_deficit"]),
            lifetime_granted_credits=int(row["lifetime_granted_credits"]),
            lifetime_clawed_back_credits=int(row["lifetime_clawed_back_credits"]),
        )

    @staticmethod
    def _row_to_subscription(row: sqlite3.Row) -> LocalSubscriptionState:
        return LocalSubscriptionState(
            tenant_id=str(row["tenant_id"]),
            provider_subscription_id=str(row["provider_subscription_id"]),
            provider_customer_id=str(row["provider_customer_id"]),
            status=row["status"],
            plan_code=str(row["plan_code"]),
            period_start_ts=int(row["period_start_ts"]),
            period_end_ts=int(row["period_end_ts"]),
            entitlement_frozen=bool(int(row["entitlement_frozen"])),
            active_dispute_id=(str(row["active_dispute_id"]) if row["active_dispute_id"] is not None else None),
            last_applied_created_ts=int(row["last_applied_created_ts"]),
            last_applied_seq_rank=int(row["last_applied_seq_rank"]),
            last_event_id=str(row["last_event_id"]),
        )


def apply_subscription_webhook_event(
    store: BillingReconcilerStore,
    event: BillingWebhookEvent,
    *,
    raw_payload: bytes | None = None,
) -> WebhookApplyOutcome:
    """Module-level entrypoint delegating atomic webhook application to ``BillingReconcilerStore``."""
    return store.apply_subscription_webhook_event(event, raw_payload=raw_payload)


__all__ = [
    "BillingEventConflictError",
    "BillingReconcilerError",
    "BillingReconcilerStore",
    "BillingTenantNotFoundError",
    "BillingValidationError",
    "BillingWebhookAuthError",
    "BillingWebhookEvent",
    "CreditLedgerSnapshot",
    "DriftCategory",
    "HealActionKind",
    "HealActionSpec",
    "LocalSubscriptionState",
    "ProviderSubscriptionSnapshot",
    "ReconciliationReceipt",
    "ReconciliationRunReport",
    "SubscriptionDriftFinding",
    "SubscriptionStatus",
    "VerifiedWebhookEnvelope",
    "WebhookApplyOutcome",
    "WebhookDisposition",
    "WebhookEventType",
    "apply_subscription_webhook_event",
    "build_stripe_signature_header",
    "reconcile_subscription_snapshots",
    "verify_billing_webhook_signature",
    "verify_reconciliation_receipt",
]
