"""Plan tier quotas and pure-stdlib HMAC-SHA256 Stripe billing webhook verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass

from .tenants import VALID_PLANS, PlanTier, validate_tenant_id

PLAN_QUOTAS_SECONDS: dict[PlanTier, int] = {
    "free": 600,
    "pro": 7200,
    "studio": 36000,
}

MAX_STRIPE_WEBHOOK_BYTES = 1024 * 1024  # 1 MiB hard cap
DEFAULT_STRIPE_TOLERANCE_SECONDS = 300  # 5-minute replay window
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


class QuotaExceededError(RuntimeError):
    """Raised when a non-admin tenant exceeds its monthly rendered clip seconds quota."""

    def __init__(
        self,
        message: str,
        *,
        tenant_id: str,
        plan: str,
        used_seconds: int,
        quota_seconds: int,
        status_code: int = 429,
    ) -> None:
        super().__init__(message)
        self.tenant_id = tenant_id
        self.plan = plan
        self.used_seconds = used_seconds
        self.quota_seconds = quota_seconds
        self.status_code = status_code


class StripeWebhookError(ValueError):
    """Raised when a Stripe webhook fails size, secret, signature, replay, or schema validation."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class StripePlanMutation:
    """Normalized idempotent plan transition extracted from a verified Stripe webhook event."""

    event_id: str
    event_type: str
    tenant_id: str | None
    stripe_customer_id: str | None
    stripe_subscription_id: str | None
    target_plan: PlanTier | None
    clear_subscription: bool = False


def get_plan_quota_seconds(plan: str) -> int:
    """Return monthly clip-second allowance for `plan` ('free'=600, 'pro'=7200, 'studio'=36000)."""
    key = (plan or "").strip().lower()
    if key not in PLAN_QUOTAS_SECONDS:
        raise ValueError(f"unknown plan tier: {plan!r}")
    return PLAN_QUOTAS_SECONDS[key]  # type: ignore[index]


def evaluate_tenant_quota(
    *,
    tenant_id: str,
    plan: str,
    used_seconds: int,
    requested_seconds: int = 0,
    is_admin: bool = False,
) -> dict:
    """Compute quota summary and raise `QuotaExceededError` (HTTP 429) if a non-admin exceeds quota."""
    quota = get_plan_quota_seconds(plan)
    used = max(0, int(used_seconds))
    req = max(0, int(requested_seconds))
    remaining = max(0, quota - used)
    if not is_admin and (used >= quota or (req > 0 and used + req > quota)):
        raise QuotaExceededError(
            f"monthly clip quota exceeded for plan '{plan}' ({used}s used of {quota}s/mo); upgrade plan to continue",
            tenant_id=tenant_id,
            plan=plan,
            used_seconds=used,
            quota_seconds=quota,
        )
    return {
        "tenant_id": tenant_id,
        "plan": plan,
        "monthly_clip_seconds_used": used,
        "monthly_clip_seconds_quota": quota,
        "remaining_clip_seconds": remaining,
        "unlimited": bool(is_admin),
    }


def sign_stripe_payload(payload: bytes, secret: str, *, timestamp: int | None = None) -> str:
    """Construct a valid `Stripe-Signature: t=<ts>,v1=<hex>` header using pure stdlib HMAC-SHA256."""
    clean_secret = (secret or "").strip()
    if not clean_secret:
        raise ValueError("secret must not be empty")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed_payload = f"{ts}.".encode("ascii") + payload
    digest = hmac.new(clean_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_stripe_webhook(
    payload: bytes,
    sig_header: str | None,
    secret: str | None,
    *,
    tolerance_s: int = DEFAULT_STRIPE_TOLERANCE_SECONDS,
    now: float | None = None,
) -> dict:
    """Verify `Stripe-Signature` (`t=...,v1=...`) in constant time with replay window & 1 MiB cap."""
    if len(payload) > MAX_STRIPE_WEBHOOK_BYTES:
        raise StripeWebhookError("Stripe webhook body exceeds 1 MiB limit", status_code=413)

    clean_secret = (secret or "").strip()
    if not clean_secret:
        raise StripeWebhookError("CLIPBOT_STRIPE_WEBHOOK_SECRET is not configured", status_code=503)

    raw_sig = (sig_header or "").strip()
    if not raw_sig:
        raise StripeWebhookError("missing Stripe-Signature header", status_code=400)

    timestamp_raw: str | None = None
    v1_signatures: list[str] = []
    for part in raw_sig.split(","):
        item = part.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        key = k.strip()
        val = v.strip()
        if key == "t":
            if timestamp_raw is not None:
                raise StripeWebhookError("duplicate timestamp in Stripe-Signature", status_code=400)
            timestamp_raw = val
        elif key == "v1" and val:
            if len(val) == 64 and all(ch in _HEX_CHARS for ch in val):
                v1_signatures.append(val.lower())

    if not timestamp_raw or not v1_signatures:
        raise StripeWebhookError("malformed Stripe-Signature header", status_code=400)

    try:
        ts_int = int(timestamp_raw, 10)
    except ValueError as exc:
        raise StripeWebhookError("invalid Stripe-Signature timestamp", status_code=400) from exc

    current_time = float(time.time()) if now is None else float(now)
    if abs(current_time - float(ts_int)) > float(max(1, tolerance_s)):
        raise StripeWebhookError("Stripe-Signature timestamp outside replay window", status_code=400)

    signed_payload = f"{ts_int}.".encode("ascii") + payload
    expected_hex = hmac.new(clean_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()

    matched = False
    for cand in v1_signatures:
        if hmac.compare_digest(expected_hex, cand):
            matched = True
    if not matched:
        raise StripeWebhookError("invalid Stripe-Signature digest", status_code=400)

    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StripeWebhookError("invalid UTF-8 JSON webhook payload", status_code=400) from exc

    if not isinstance(parsed, dict):
        raise StripeWebhookError("Stripe event payload must be a JSON object", status_code=400)

    event_id = str(parsed.get("id") or "").strip()
    event_type = str(parsed.get("type") or "").strip()
    if not event_id or len(event_id) > 255 or not event_type or len(event_type) > 160:
        raise StripeWebhookError("Stripe event missing valid id or type", status_code=400)

    return parsed


def _coerce_plan_hint(*candidates: object, default: PlanTier = "pro") -> PlanTier:
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip():
            continue
        low = raw.strip().lower()
        if low in VALID_PLANS:
            return low  # type: ignore[return-value]
        if "studio" in low:
            return "studio"
        if "pro" in low:
            return "pro"
        if "free" in low or "hobby" in low or "starter" in low:
            return "free"
    return default


def _extract_optional_str(val: object, max_len: int = 128) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or len(cleaned) > max_len:
        return None
    return cleaned


def _extract_valid_tenant_id(*candidates: object) -> str | None:
    for cand in candidates:
        if not isinstance(cand, str) or not cand.strip():
            continue
        try:
            return validate_tenant_id(cand)
        except ValueError:
            continue
    return None


def _extract_subscription_price_hint(obj: dict) -> str | None:
    items = obj.get("items")
    if isinstance(items, dict):
        data = items.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            price = data[0].get("price")
            if isinstance(price, dict):
                meta = price.get("metadata") if isinstance(price.get("metadata"), dict) else {}
                for k in (meta.get("plan"), price.get("lookup_key"), price.get("nickname"), price.get("id")):
                    if isinstance(k, str) and k.strip():
                        return k.strip()
    plan_obj = obj.get("plan")
    if isinstance(plan_obj, dict):
        for k in (plan_obj.get("nickname"), plan_obj.get("id")):
            if isinstance(k, str) and k.strip():
                return k.strip()
    elif isinstance(plan_obj, str) and plan_obj.strip():
        return plan_obj.strip()
    return None


def parse_stripe_plan_mutation(event: dict) -> StripePlanMutation:
    """Extract normalized tenant plan transition for supported Stripe lifecycle events."""
    event_id = str(event["id"]).strip()
    event_type = str(event["type"]).strip()
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    obj = data.get("object") if isinstance(data.get("object"), dict) else {}
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}

    if event_type == "checkout.session.completed":
        tenant_id = _extract_valid_tenant_id(meta.get("tenant_id"), obj.get("client_reference_id"))
        customer_id = _extract_optional_str(obj.get("customer"))
        subscription_id = _extract_optional_str(obj.get("subscription"))
        target_plan = _coerce_plan_hint(meta.get("plan"), obj.get("plan"), default="pro")
        return StripePlanMutation(
            event_id=event_id,
            event_type=event_type,
            tenant_id=tenant_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            target_plan=target_plan,
        )

    if event_type == "customer.subscription.updated":
        tenant_id = _extract_valid_tenant_id(meta.get("tenant_id"))
        customer_id = _extract_optional_str(obj.get("customer"))
        subscription_id = _extract_optional_str(obj.get("id"))
        sub_status = str(obj.get("status") or "active").strip().lower()
        if sub_status in ("canceled", "unpaid", "incomplete_expired"):
            target_plan = "free"
        else:
            target_plan = _coerce_plan_hint(
                meta.get("plan"),
                _extract_subscription_price_hint(obj),
                default="pro",
            )
        return StripePlanMutation(
            event_id=event_id,
            event_type=event_type,
            tenant_id=tenant_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            target_plan=target_plan,
        )

    if event_type == "customer.subscription.deleted":
        tenant_id = _extract_valid_tenant_id(meta.get("tenant_id"))
        customer_id = _extract_optional_str(obj.get("customer"))
        subscription_id = _extract_optional_str(obj.get("id"))
        return StripePlanMutation(
            event_id=event_id,
            event_type=event_type,
            tenant_id=tenant_id,
            stripe_customer_id=customer_id,
            stripe_subscription_id=subscription_id,
            target_plan="free",
            clear_subscription=True,
        )

    return StripePlanMutation(
        event_id=event_id,
        event_type=event_type,
        tenant_id=_extract_valid_tenant_id(meta.get("tenant_id"), obj.get("client_reference_id")),
        stripe_customer_id=_extract_optional_str(obj.get("customer")),
        stripe_subscription_id=_extract_optional_str(obj.get("subscription") or obj.get("id")),
        target_plan=None,
    )
