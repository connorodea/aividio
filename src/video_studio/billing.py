"""Stripe subscription billing core via the Stripe REST API (httpx, no SDK).

Webhook verification follows Stripe's v1 signing scheme: the timestamp and
each candidate signature are HMAC-SHA256'd over "{t}.{payload}"; a signature
mismatch and timestamp skew are handled separately (constant-time compare).
"""

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

import httpx

STRIPE_VERSION: str = "2024-06-20"
DEFAULT_BASE: str = "https://api.stripe.com/v1"

# Stripe price lookup_key -> internal plan name.
PLAN_LOOKUP_KEYS: dict[str, str] = {
    "vs_pro_monthly": "pro",
    "vs_business_monthly": "business",
}


def stripe_key_is_live(api_key: str) -> bool | None:
    """Return True for live Stripe keys (sk_live_/rk_live_), False for test keys, or None if unset/unknown."""
    key = api_key.strip()
    if key.startswith(("sk_live_", "rk_live_")):
        return True
    if key.startswith(("sk_test_", "rk_test_")):
        return False
    return None


class BillingError(Exception):
    """A billing failure; `status` is the HTTP status to surface to callers."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _form_encode(data: Mapping[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Flatten a nested mapping into Stripe's form-encoded bracket syntax."""
    pairs: list[tuple[str, str]] = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, Mapping):
            pairs.extend(_form_encode(value, name))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                item_name = f"{name}[{index}]"
                if isinstance(item, Mapping):
                    pairs.extend(_form_encode(item, item_name))
                else:
                    pairs.append((item_name, str(item)))
        else:
            pairs.append((name, str(value)))
    return pairs


class StripeClient:
    """Thin REST client for the subset of Stripe endpoints video_studio needs."""

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        base: str = DEFAULT_BASE,
    ) -> None:
        self._api_key = api_key
        self._base = base
        self._client = client if client is not None else httpx.Client()

    def _request(
        self,
        method: str,
        path: str,
        data: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Stripe-Version": STRIPE_VERSION,
        }
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        kwargs: dict[str, Any] = {"headers": headers}
        if data is not None:
            pairs = _form_encode(data)
            if method == "GET":
                kwargs["params"] = pairs  # Stripe reads GET parameters from the query string
            else:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                kwargs["content"] = urlencode(pairs).encode()
        try:
            response = self._client.request(
                method,
                f"{self._base}{path}",
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise BillingError(f"stripe unreachable: {exc}", status=503) from exc
        if response.status_code >= 500:
            raise BillingError(f"stripe server error: {response.status_code}", status=503)
        try:
            body = response.json()
        except ValueError as exc:
            raise BillingError(f"stripe returned non-JSON ({response.status_code})", status=502) from exc
        if response.status_code >= 400:
            message = body.get("error", {}).get("message", "stripe request failed")
            raise BillingError(f"stripe error: {message}", status=502)
        return body

    def price_for_lookup_key(self, key: str) -> str:
        """Resolve an active price by lookup_key; raises BillingError(500) if none."""
        body = self._request("GET", "/prices", data={"lookup_keys[]": key, "active": "true"})
        prices = body.get("data", [])
        if not prices:
            raise BillingError(f"no active price for lookup_key {key!r}", status=500)
        return str(prices[0]["id"])

    def create_customer(self, tenant_id: str, name: str, idempotency_key: str) -> str:
        body = self._request(
            "POST",
            "/customers",
            data={"metadata[tenant_id]": tenant_id, "name": name},
            idempotency_key=idempotency_key,
        )
        return str(body["id"])

    def create_checkout_session(
        self,
        customer_id: str,
        price_id: str,
        success_url: str,
        cancel_url: str,
        tenant_id: str,
        idempotency_key: str,
        *,
        plan: str | None = None,
    ) -> str:
        data: dict[str, Any] = {
            "mode": "subscription",
            "customer": customer_id,
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": tenant_id,
            "metadata[tenant_id]": tenant_id,
            "subscription_data[metadata][tenant_id]": tenant_id,
        }
        if plan:
            data["metadata[plan]"] = plan
        body = self._request(
            "POST",
            "/checkout/sessions",
            data=data,
            idempotency_key=idempotency_key,
        )
        return str(body["url"])

    def create_portal_session(self, customer_id: str, return_url: str) -> str:
        body = self._request(
            "POST",
            "/billing_portal/sessions",
            data={"customer": customer_id, "return_url": return_url},
        )
        return str(body["url"])


def _parse_sig_header(sig_header: str) -> tuple[int | None, list[str]]:
    timestamp: int | None = None
    signatures: list[str] = []
    for part in sig_header.split(","):
        name, _, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if name == "t":
            try:
                timestamp = int(value)
            except ValueError:
                return None, []
        elif name == "v1":
            signatures.append(value)
    return timestamp, signatures


def verify_webhook(
    payload: bytes,
    sig_header: str,
    secret: str,
    tolerance_s: int = 300,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify a Stripe webhook signature header and return the parsed event."""
    if now is None:
        now = time.time()
    timestamp, signatures = _parse_sig_header(sig_header)
    if timestamp is None:
        raise BillingError("malformed signature header", status=400)
    if not signatures:
        raise BillingError("missing signature", status=400)
    try:
        skew = abs(now - timestamp)
    except OverflowError as exc:
        raise BillingError("signature timestamp outside tolerance", status=400) from exc
    if skew > tolerance_s:
        raise BillingError("signature timestamp outside tolerance", status=400)
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest().encode("ascii")
    if not any(hmac.compare_digest(expected, sig.encode("utf-8", "surrogatepass")) for sig in signatures):
        raise BillingError("signature mismatch", status=400)
    try:
        return json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise BillingError("invalid payload", status=400) from exc


def _as_map(value: Any) -> Mapping[str, Any]:
    """A signed-but-odd payload can carry JSON null (or a list) where an object belongs; treat it as empty."""
    return value if isinstance(value, Mapping) else {}


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def event_object(event: Mapping[str, Any]) -> Mapping[str, Any]:
    return _as_map(_as_map(event.get("data")).get("object"))


def subscription_ref(event: Mapping[str, Any]) -> tuple[str | None, int | None]:
    """Return (subscription id, event `created` unix time) for ordering subscription events."""
    sub_id = event_object(event).get("id")
    return (sub_id if isinstance(sub_id, str) and sub_id else None, _as_int(event.get("created")))


def subscription_created(event: Mapping[str, Any]) -> int | None:
    """When the subscription itself was created (Stripe's object `created`). Decides which subscription is newer."""
    return _as_int(event_object(event).get("created"))


def subscription_customer(event: Mapping[str, Any]) -> str | None:
    """The Stripe customer id on the subscription. Unexpanded only: an expanded object is not trusted."""
    customer = event_object(event).get("customer")
    return customer if isinstance(customer, str) and customer else None


def is_terminal_subscription_event(event: Mapping[str, Any]) -> bool:
    """True when the subscription has reached a permanently dead Stripe state (never `unpaid`)."""
    event_type = event.get("type")
    if event_type == "customer.subscription.deleted":
        return True
    if event_type in ("customer.subscription.created", "customer.subscription.updated"):
        return event_object(event).get("status") in ("canceled", "incomplete_expired")
    return False


def configured_lookup_keys(settings: Any | None = None) -> dict[str, str]:
    """Map configured Stripe lookup keys -> internal plan name."""
    mapping = dict(PLAN_LOOKUP_KEYS)
    if settings is not None:
        pro_lk = getattr(settings, "stripe_lookup_pro", "").strip()
        biz_lk = getattr(settings, "stripe_lookup_business", "").strip()
        if pro_lk:
            mapping[pro_lk] = "pro"
        if biz_lk:
            mapping[biz_lk] = "business"
    return mapping


def configured_price_ids(settings: Any | None = None) -> dict[str, str]:
    """Map explicitly configured Stripe Price IDs -> internal plan name."""
    if settings is None:
        return {}
    out: dict[str, str] = {}
    pro_id = getattr(settings, "stripe_price_pro", "").strip()
    biz_id = getattr(settings, "stripe_price_business", "").strip()
    if pro_id:
        out[pro_id] = "pro"
    if biz_id:
        out[biz_id] = "business"
    return out


def resolve_plan_price_id(stripe: StripeClient, plan: str, settings: Any) -> str:
    """Resolve the Stripe price id for `plan` from config (explicit price id first, else lookup key)."""
    if plan == "pro":
        explicit = getattr(settings, "stripe_price_pro", "").strip()
        lookup = getattr(settings, "stripe_lookup_pro", "").strip() or "vs_pro_monthly"
    elif plan == "business":
        explicit = getattr(settings, "stripe_price_business", "").strip()
        lookup = getattr(settings, "stripe_lookup_business", "").strip() or "vs_business_monthly"
    else:
        raise BillingError(f"unknown billing plan {plan!r}", status=422)
    return explicit or stripe.price_for_lookup_key(lookup)


def billing_plans_catalog(settings: Any) -> list[dict[str, Any]]:
    """Build the public subscription plan catalog from config and quota definitions (no hard-coded prices)."""
    from video_studio.quotas import PLANS

    configured_overrides: dict[str, dict[str, Any]] = {}
    raw_json = getattr(settings, "stripe_plans_json", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        configured_overrides[item["id"]] = item
        except ValueError:
            pass

    from video_studio.quotas import allowed_resolutions_for_plan

    checkout_enabled = bool(getattr(settings, "stripe_secret_key", "").strip())
    entries: list[dict[str, Any]] = []
    for plan_id, default_name, price_attr, lookup_attr, default_lookup in (
        ("pro", "Pro", "stripe_price_pro", "stripe_lookup_pro", "vs_pro_monthly"),
        ("business", "Business", "stripe_price_business", "stripe_lookup_business", "vs_business_monthly"),
    ):
        plan_obj = PLANS[plan_id]
        extra = configured_overrides.get(plan_id, {})
        entries.append(
            {
                "id": plan_id,
                "name": str(extra.get("name") or default_name),
                "description": str(extra.get("description") or ""),
                "price_display": extra.get("price_display"),
                "interval": str(extra.get("interval") or "month"),
                "price_id": getattr(settings, price_attr, "").strip() or None,
                "lookup_key": getattr(settings, lookup_attr, "").strip() or default_lookup,
                "checkout_enabled": checkout_enabled,
                "limits": {
                    "monthly_render_seconds": plan_obj.monthly_render_seconds,
                    "max_concurrent_jobs": plan_obj.max_concurrent_jobs,
                    "max_video_seconds": plan_obj.max_video_seconds,
                    "max_upload_bytes": plan_obj.max_upload_bytes,
                    "max_upload_seconds": plan_obj.max_upload_seconds,
                    "max_upload_storage_bytes": plan_obj.max_upload_storage_bytes,
                    "max_export_resolution": plan_obj.max_export_resolution,
                    "allowed_export_resolutions": list(allowed_resolutions_for_plan(plan_obj)),
                },
            }
        )
    return entries


def checkout_session_from_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract subscription activation data from a `checkout.session.completed` event, or None if N/A."""
    if event.get("type") != "checkout.session.completed":
        return None
    obj = event_object(event)
    if not obj or obj.get("mode") != "subscription":
        return None
    if obj.get("payment_status") not in ("paid", "no_payment_required"):
        return None
    meta = _as_map(obj.get("metadata"))
    tenant_id = obj.get("client_reference_id") or meta.get("tenant_id")
    customer = obj.get("customer")
    subscription = obj.get("subscription")
    plan = meta.get("plan")
    return {
        "tenant_id": tenant_id if isinstance(tenant_id, str) and tenant_id else None,
        "customer": customer if isinstance(customer, str) and customer else None,
        "subscription": subscription if isinstance(subscription, str) and subscription else None,
        "plan": plan if isinstance(plan, str) and plan in ("pro", "business") else None,
    }


def invoice_payment_failed_from_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract tenant/customer/subscription info from an `invoice.payment_failed` event, or None if N/A."""
    if event.get("type") != "invoice.payment_failed":
        return None
    obj = event_object(event)
    if not obj:
        return None
    customer = obj.get("customer")
    subscription = obj.get("subscription")
    sub_details_meta = _as_map(_as_map(obj.get("subscription_details")).get("metadata"))
    meta = _as_map(obj.get("metadata"))
    tenant_id = sub_details_meta.get("tenant_id") or meta.get("tenant_id")
    return {
        "tenant_id": tenant_id if isinstance(tenant_id, str) and tenant_id else None,
        "customer": customer if isinstance(customer, str) and customer else None,
        "subscription": subscription if isinstance(subscription, str) and subscription else None,
    }


def billing_status_from_subscription_event(event: Mapping[str, Any]) -> str | None:
    """Map a Stripe subscription event to the tenant's billing_status (`active` | `past_due` | `cancelled`)."""
    event_type = event.get("type")
    if event_type == "customer.subscription.deleted":
        return "cancelled"
    if event_type not in ("customer.subscription.created", "customer.subscription.updated"):
        return None
    status = event_object(event).get("status")
    if status in ("active", "trialing"):
        return "active"
    if status in ("past_due", "unpaid"):
        return "past_due"
    if status in ("canceled", "incomplete_expired"):
        return "cancelled"
    return None


def plan_change_from_event(
    event: Mapping[str, Any], *, settings: Any | None = None
) -> tuple[str | str | None, ...] | None:
    """Map a webhook event to a (tenant_id, plan) change, or None if N/A.

    `past_due` subscriptions keep their current plan (no change returned).
    """
    event_type = event.get("type")
    subscription = event_object(event)
    if not subscription:
        return None
    tenant_id = _as_map(subscription.get("metadata")).get("tenant_id")
    if event_type == "customer.subscription.deleted":
        return (tenant_id, "free")
    if event_type not in ("customer.subscription.created", "customer.subscription.updated"):
        return None
    status = subscription.get("status")
    if status in ("canceled", "unpaid", "incomplete_expired"):
        return (tenant_id, "free")
    if status == "past_due":
        return None
    if status not in ("active", "trialing"):
        return None
    items = _as_map(subscription.get("items")).get("data")
    if not isinstance(items, list) or not items:
        return None
    price = _as_map(_as_map(items[0]).get("price"))
    price_id = price.get("id")
    lookup_key = price.get("lookup_key")
    plan: str | None = None
    if isinstance(price_id, str):
        plan = configured_price_ids(settings).get(price_id)
    if plan is None and isinstance(lookup_key, str):
        plan = configured_lookup_keys(settings).get(lookup_key)
    if plan is None:
        return None
    return (tenant_id, plan)
