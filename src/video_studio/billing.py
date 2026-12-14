"""Subscription and merchant-of-record billing core (Polar + Stripe REST APIs via httpx).

Polar uses Polar REST API v1 (sandbox-api.polar.sh / api.polar.sh) and Standard Webhooks
HMAC-SHA256 signatures (`webhook-id`, `webhook-timestamp`, `webhook-signature`).
Stripe stays fully supported via Stripe REST API v1 and v1 HMAC-SHA256 signatures.
"""

import base64
import binascii
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import httpx

STRIPE_VERSION: str = "2024-06-20"
DEFAULT_BASE: str = "https://api.stripe.com/v1"
POLAR_SANDBOX_BASE: str = "https://sandbox-api.polar.sh/v1"
POLAR_PRODUCTION_BASE: str = "https://api.polar.sh/v1"
POLAR_PRODUCT_CACHE_TTL_S: float = 300.0

# Stripe price lookup_key -> internal plan name.
PLAN_LOOKUP_KEYS: dict[str, str] = {
    "vs_pro_monthly": "pro",
    "vs_business_monthly": "business",
}

_CURRENCY_SYMBOLS: dict[str, str] = {
    "usd": "$",
    "eur": "€",
    "gbp": "£",
    "cad": "CA$",
    "aud": "A$",
}

_POLAR_PRODUCT_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_POLAR_PRODUCT_CACHE_LOCK = threading.Lock()


def clear_polar_product_cache() -> None:
    """Clear the in-memory Polar product metadata/price cache (used by tests)."""
    with _POLAR_PRODUCT_CACHE_LOCK:
        _POLAR_PRODUCT_CACHE.clear()


def polar_api_base(polar_env: str = "sandbox") -> str:
    """Return Polar REST API base URL; defaults to sandbox unless explicitly production."""
    return POLAR_PRODUCTION_BASE if polar_env == "production" else POLAR_SANDBOX_BASE


def parse_polar_product_ids(raw: str) -> dict[str, str]:
    """Parse `VS_POLAR_PRODUCT_IDS` / `POLAR_PRODUCT_IDS` into `{plan: product_id}`.

    Supports JSON object (`{"pro":"prod_1","business":"prod_2"}`), comma-separated
    `plan=product_id` pairs (`pro=prod_1,business=prod_2`), or a single product ID
    (mapped to `pro`).
    """
    text = (raw or "").strip()
    if not text:
        return {}
    out: dict[str, str] = {}
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            return {}
        if isinstance(parsed, Mapping):
            for k, v in parsed.items():
                plan = str(k).strip().lower()
                pid = str(v).strip() if isinstance(v, str) else ""
                if plan in ("pro", "business") and pid:
                    out[plan] = pid
        return out
    if "=" in text or ":" in text:
        for part in text.split(","):
            item = part.strip()
            if not item:
                continue
            sep = "=" if "=" in item else ":"
            k, _, v = item.partition(sep)
            plan, pid = k.strip().lower(), v.strip()
            if plan in ("pro", "business") and pid:
                out[plan] = pid
        return out
    return {"pro": text}


def polar_plan_for_product_id(product_id: str | None, settings: Any | None = None) -> str | None:
    """Resolve a Polar product ID to an internal plan name (`pro` or `business`)."""
    if not product_id or settings is None:
        return None
    mapping = parse_polar_product_ids(getattr(settings, "polar_product_ids", ""))
    for plan, pid in mapping.items():
        if pid == product_id:
            return plan
    return None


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


class PolarClient:
    """Thin REST client for Polar.sh API v1 (MIT/Apache-clean stdlib + httpx, no extra SDK)."""

    def __init__(
        self,
        access_token: str,
        client: httpx.Client | None = None,
        base: str = POLAR_SANDBOX_BASE,
    ) -> None:
        self._access_token = access_token
        self._base = base.rstrip("/")
        self._client = client if client is not None else httpx.Client(timeout=15.0)

    @property
    def base(self) -> str:
        return self._base

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "User-Agent": "aividio-video-studio/1.0 (+https://aividio.com)",
        }
        kwargs: dict[str, Any] = {"headers": headers}
        if params is not None:
            kwargs["params"] = dict(params)
        if json_body is not None:
            kwargs["json"] = dict(json_body)
        try:
            response = self._client.request(method, f"{self._base}{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise BillingError(f"polar unreachable: {exc}", status=503) from exc
        if response.status_code >= 500:
            raise BillingError(f"polar server error: {response.status_code}", status=503)
        if response.status_code == 404:
            raise BillingError("polar resource not found", status=404)
        try:
            body = response.json()
        except ValueError as exc:
            raise BillingError(f"polar returned non-JSON ({response.status_code})", status=502) from exc
        if response.status_code >= 400:
            detail = body.get("detail") if isinstance(body, Mapping) else None
            msg = detail if isinstance(detail, str) else "polar request failed"
            raise BillingError(f"polar error: {msg}", status=502)
        if not isinstance(body, dict):
            raise BillingError("polar returned unexpected payload", status=502)
        return body

    def get_product(self, product_id: str) -> dict[str, Any]:
        """Fetch a Polar product including its active prices."""
        return self._request("GET", f"/products/{product_id}")

    def create_checkout(
        self,
        product_id: str,
        success_url: str,
        *,
        customer_email: str | None = None,
        metadata: Mapping[str, str] | None = None,
        external_customer_id: str | None = None,
        return_url: str | None = None,
    ) -> dict[str, Any]:
        """Create a Polar hosted checkout session."""
        payload: dict[str, Any] = {
            "products": [product_id],
            "success_url": success_url,
        }
        if customer_email:
            payload["customer_email"] = customer_email
        if metadata:
            payload["metadata"] = dict(metadata)
        if external_customer_id:
            payload["external_customer_id"] = external_customer_id
        if return_url:
            payload["return_url"] = return_url
        return self._request("POST", "/checkouts/", json_body=payload)

    def get_checkout(self, checkout_id: str) -> dict[str, Any]:
        """Retrieve a Polar checkout session for server-side verification."""
        return self._request("GET", f"/checkouts/{checkout_id}")

    def create_customer_portal_session(self, customer_id: str, *, return_url: str | None = None) -> str:
        """Create a Polar customer portal session for managing/canceling subscriptions."""
        payload: dict[str, Any] = {"customer_id": customer_id}
        if return_url:
            payload["return_url"] = return_url
        body = self._request("POST", "/customer-sessions/", json_body=payload)
        url = body.get("customer_portal_url") or body.get("url")
        if not isinstance(url, str) or not url:
            raise BillingError("polar portal response missing url", status=502)
        return url


def format_polar_price(product: Mapping[str, Any]) -> tuple[str | None, str]:
    """Extract (price_display, interval) from a Polar Product API payload."""
    prices = product.get("prices")
    chosen: Mapping[str, Any] = {}
    if isinstance(prices, list):
        active_prices = [p for p in prices if isinstance(p, Mapping) and not p.get("is_archived")]
        candidates = active_prices or [p for p in prices if isinstance(p, Mapping)]
        if candidates:
            chosen = candidates[0]

    interval = chosen.get("recurring_interval") or product.get("recurring_interval")
    interval_str = str(interval).strip().lower() if isinstance(interval, str) and interval.strip() else "one_time"

    amount_type = str(chosen.get("amount_type") or "").strip().lower()
    if amount_type == "free":
        return "$0", interval_str

    raw_amount = chosen.get("price_amount")
    if not isinstance(raw_amount, int) or isinstance(raw_amount, bool) or raw_amount < 0:
        return None, interval_str

    currency = str(chosen.get("price_currency") or "usd").strip().lower()
    symbol = _CURRENCY_SYMBOLS.get(currency)
    whole, cents = divmod(raw_amount, 100)
    num = f"{whole:,}" if cents == 0 else f"{whole:,}.{cents:02d}"
    if symbol:
        return f"{symbol}{num}", interval_str
    return f"{num} {currency.upper()}", interval_str


def get_cached_polar_product(
    product_id: str,
    settings: Any,
    *,
    client: PolarClient | None = None,
    ttl_s: float = POLAR_PRODUCT_CACHE_TTL_S,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Fetch a Polar product from the Polar Product API with TTL caching."""
    token = getattr(settings, "polar_access_token", "").strip()
    base = polar_api_base(getattr(settings, "polar_env", "sandbox"))
    if client is None and not token:
        return None
    cache_key = (client.base if client is not None else base, product_id)
    ts = time.monotonic() if now is None else now
    with _POLAR_PRODUCT_CACHE_LOCK:
        cached = _POLAR_PRODUCT_CACHE.get(cache_key)
        if cached is not None and (ts - cached[0]) < ttl_s:
            return cached[1]
    polar = client if client is not None else PolarClient(token, base=base)
    try:
        product = polar.get_product(product_id)
    except BillingError:
        return cached[1] if cached is not None else None
    with _POLAR_PRODUCT_CACHE_LOCK:
        _POLAR_PRODUCT_CACHE[cache_key] = (ts, product)
    return product


def _decode_standard_webhook_secret(secret: str) -> bytes:
    """Decode Standard Webhooks signing secret (`whsec_<base64>` or raw Polar secret bytes)."""
    cleaned = secret.strip()
    if cleaned.startswith("whsec_"):
        raw_b64 = cleaned[6:]
        try:
            return base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BillingError("malformed polar webhook secret", status=500) from exc
    return cleaned.encode("utf-8")


def sign_polar_webhook(payload: bytes, webhook_id: str, timestamp: int, secret: str) -> str:
    """Compute a Standard Webhooks `v1,<base64>` signature (used by tests and verification)."""
    key = _decode_standard_webhook_secret(secret)
    signed = f"{webhook_id}.{timestamp}.".encode() + payload
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def verify_polar_webhook(
    payload: bytes,
    webhook_id: str,
    webhook_timestamp: str,
    webhook_signature: str,
    secret: str,
    *,
    tolerance_s: int = 300,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify Polar's Standard Webhooks headers and return the parsed JSON event.

    Raises `BillingError(..., status=401)` on missing, expired, or forged signatures,
    and `BillingError(..., status=400)` on non-JSON payloads.
    """
    if now is None:
        now = time.time()
    wid = (webhook_id or "").strip()
    wts = (webhook_timestamp or "").strip()
    wsig = (webhook_signature or "").strip()
    if not wid or not wts or not wsig:
        raise BillingError("missing polar webhook signature headers", status=401)
    try:
        timestamp = int(wts)
    except ValueError as exc:
        raise BillingError("malformed polar webhook timestamp", status=401) from exc
    try:
        skew = abs(now - timestamp)
    except OverflowError as exc:
        raise BillingError("polar webhook timestamp outside tolerance", status=401) from exc
    if skew > tolerance_s:
        raise BillingError("polar webhook timestamp outside tolerance", status=401)

    expected = sign_polar_webhook(payload, wid, timestamp, secret).split(",", 1)[1].encode("ascii")
    candidates: list[bytes] = []
    for token in wsig.split():
        version, sep, sig_b64 = token.partition(",")
        if sep and version == "v1" and sig_b64:
            candidates.append(sig_b64.encode("utf-8", "surrogatepass"))
    if not candidates or not any(hmac.compare_digest(expected, cand) for cand in candidates):
        raise BillingError("invalid polar webhook signature", status=401)
    try:
        parsed = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise BillingError("invalid polar webhook payload", status=400) from exc
    if not isinstance(parsed, dict):
        raise BillingError("invalid polar webhook payload", status=400)
    return parsed


def _parse_iso_unix(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(raw).timestamp())
    except ValueError:
        return None


def extract_polar_event_info(event: Mapping[str, Any], *, settings: Any | None = None) -> dict[str, Any]:
    """Normalize a verified Polar webhook event into tenant, customer, subscription, and plan fields."""
    event_type = str(event.get("type") or "").strip()
    data = _as_map(event.get("data"))
    customer = _as_map(data.get("customer"))
    metadata = _as_map(data.get("metadata"))
    customer_meta = _as_map(customer.get("metadata"))

    customer_id = data.get("customer_id") or customer.get("id")
    customer_email = data.get("customer_email") or customer.get("email")
    customer_name = data.get("customer_name") or customer.get("name")
    external_customer_id = customer.get("external_id") or data.get("external_customer_id")
    tenant_id = metadata.get("tenant_id") or customer_meta.get("tenant_id") or external_customer_id

    product = _as_map(data.get("product"))
    product_id = data.get("product_id") or product.get("id")

    subscription_id: str | None = None
    if event_type.startswith("subscription."):
        raw_sub = data.get("id")
        if isinstance(raw_sub, str) and raw_sub:
            subscription_id = raw_sub
    else:
        raw_sub = data.get("subscription_id") or _as_map(data.get("subscription")).get("id")
        if isinstance(raw_sub, str) and raw_sub:
            subscription_id = raw_sub

    plan = polar_plan_for_product_id(product_id if isinstance(product_id, str) else None, settings)
    if plan is None:
        meta_plan = metadata.get("plan")
        if isinstance(meta_plan, str) and meta_plan in ("pro", "business"):
            plan = meta_plan

    event_ts = (
        _parse_iso_unix(event.get("timestamp"))
        or _parse_iso_unix(data.get("modified_at"))
        or _parse_iso_unix(data.get("created_at"))
        or int(time.time())
    )

    total_amount = _as_int(data.get("total_amount"))
    refunded_amount = _as_int(data.get("refunded_amount"))
    refund_full = True
    if event_type == "order.refunded" and total_amount is not None and refunded_amount is not None and total_amount > 0:
        refund_full = refunded_amount >= total_amount

    return {
        "type": event_type,
        "status": str(data.get("status") or "").strip().lower(),
        "customer_id": customer_id if isinstance(customer_id, str) and customer_id else None,
        "customer_email": customer_email.strip().lower()
        if isinstance(customer_email, str) and customer_email.strip()
        else None,
        "customer_name": customer_name.strip() if isinstance(customer_name, str) and customer_name.strip() else None,
        "tenant_id": tenant_id if isinstance(tenant_id, str) and tenant_id.strip() else None,
        "product_id": product_id if isinstance(product_id, str) and product_id else None,
        "subscription_id": subscription_id,
        "plan": plan,
        "event_ts": event_ts,
        "refund_full": refund_full,
    }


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


def billing_plans_catalog(settings: Any, *, polar_client: PolarClient | None = None) -> list[dict[str, Any]]:
    """Build the public subscription plan catalog from config, Polar Product API cache, and quotas.

    Never hard-codes dollar prices: Polar display prices are fetched live from Polar's
    product API and cached, while Stripe keeps reading configured `VS_STRIPE_PLANS_JSON`.
    """
    from video_studio.quotas import PLANS, allowed_resolutions_for_plan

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

    provider = getattr(settings, "payments_provider", "polar")
    polar_products = parse_polar_product_ids(getattr(settings, "polar_product_ids", ""))
    polar_token_set = bool(getattr(settings, "polar_access_token", "").strip()) or polar_client is not None
    stripe_enabled = bool(getattr(settings, "stripe_secret_key", "").strip())

    entries: list[dict[str, Any]] = []
    for plan_id, default_name, price_attr, lookup_attr, default_lookup in (
        ("pro", "Pro", "stripe_price_pro", "stripe_lookup_pro", "vs_pro_monthly"),
        ("business", "Business", "stripe_price_business", "stripe_lookup_business", "vs_business_monthly"),
    ):
        plan_obj = PLANS[plan_id]
        extra = configured_overrides.get(plan_id, {})
        price_display: str | None = extra.get("price_display")
        interval = str(extra.get("interval") or "month")
        name = str(extra.get("name") or default_name)
        description = str(extra.get("description") or "")
        polar_product_id = polar_products.get(plan_id)

        if provider == "polar":
            checkout_enabled = bool(polar_token_set and polar_product_id)
            if polar_product_id and polar_token_set:
                product = get_cached_polar_product(polar_product_id, settings, client=polar_client)
                if product:
                    live_price, live_interval = format_polar_price(product)
                    if live_price is not None:
                        price_display = live_price
                    interval = live_interval
                    if not extra.get("name") and isinstance(product.get("name"), str) and product["name"].strip():
                        name = product["name"].strip()
                    if (
                        not extra.get("description")
                        and isinstance(product.get("description"), str)
                        and product["description"].strip()
                    ):
                        description = product["description"].strip()
        else:
            checkout_enabled = stripe_enabled

        entries.append(
            {
                "id": plan_id,
                "provider": provider,
                "name": name,
                "description": description,
                "price_display": price_display,
                "interval": interval,
                "product_id": polar_product_id if provider == "polar" else None,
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
