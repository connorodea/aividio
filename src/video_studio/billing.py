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
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn
from urllib.parse import urlencode

import httpx

STRIPE_VERSION: str = "2024-06-20"
DEFAULT_BASE: str = "https://api.stripe.com/v1"
POLAR_SANDBOX_BASE: str = "https://sandbox-api.polar.sh/v1"
POLAR_PRODUCTION_BASE: str = "https://api.polar.sh/v1"
POLAR_PRODUCT_CACHE_TTL_S: float = 300.0
TOPUP_ROLLOVER_DAYS: int = 365

# Paid subscription / license internal plan names.
PAID_PLANS: tuple[str, ...] = ("creator", "pro", "business", "self_hosted")

# Stripe price lookup_key -> internal plan name (monthly + annual + self-hosted).
PLAN_LOOKUP_KEYS: dict[str, str] = {
    "vs_creator_monthly": "creator",
    "vs_creator_annual": "creator",
    "vs_pro_monthly": "pro",
    "vs_pro_annual": "pro",
    "vs_business_monthly": "business",
    "vs_business_annual": "business",
    "vs_self_hosted_annual": "self_hosted",
}


@dataclass(frozen=True, slots=True)
class TopupPack:
    """One-time credit top-up pack entitlements (VS-10-002; retail prices come strictly from Polar/config)."""

    id: str
    name: str
    description: str
    credits: int
    bonus_render_seconds: int
    rollover_months: int = 12

    @property
    def ai_allowance_usd(self) -> float:
        return round(self.credits * 0.01, 2)

    @property
    def ai_allowance_micros(self) -> int:
        return self.credits * 10_000


TOPUP_PACKS: dict[str, TopupPack] = {
    "topup_s": TopupPack(
        id="topup_s",
        name="Top-Up S (Starter)",
        description="400 AI credits ($4.00 AI allowance) + 30 bonus render minutes (12-month rollover)",
        credits=400,
        bonus_render_seconds=1800,
    ),
    "topup_m": TopupPack(
        id="topup_m",
        name="Top-Up M (Studio)",
        description="1,100 AI credits ($11.00 AI allowance) + 90 bonus render minutes (12-month rollover)",
        credits=1100,
        bonus_render_seconds=5400,
    ),
    "topup_l": TopupPack(
        id="topup_l",
        name="Top-Up L (Agency)",
        description="2,900 AI credits ($29.00 AI allowance) + 250 bonus render minutes (12-month rollover)",
        credits=2900,
        bonus_render_seconds=15000,
    ),
}

_TOPUP_ALIASES: dict[str, str] = {
    "topup_s": "topup_s",
    "topup-s": "topup_s",
    "s": "topup_s",
    "starter": "topup_s",
    "topup_m": "topup_m",
    "topup-m": "topup_m",
    "m": "topup_m",
    "studio": "topup_m",
    "topup_l": "topup_l",
    "topup-l": "topup_l",
    "l": "topup_l",
    "agency": "topup_l",
}

# Canonical Polar product ID keys -> (kind, internal_plan, default_interval, pack_id).
POLAR_CATALOG_SPEC: dict[str, tuple[str, str | None, str, str | None]] = {
    "creator": ("subscription", "creator", "month", None),
    "creator_annual": ("subscription", "creator", "year", None),
    "pro": ("subscription", "pro", "month", None),
    "pro_annual": ("subscription", "pro", "year", None),
    "business": ("subscription", "business", "month", None),
    "business_annual": ("subscription", "business", "year", None),
    "topup_s": ("topup", None, "one_time", "topup_s"),
    "topup_m": ("topup", None, "one_time", "topup_m"),
    "topup_l": ("topup", None, "one_time", "topup_l"),
    "self_hosted": ("license", "self_hosted", "year", None),
}

_POLAR_KEY_ALIASES: dict[str, str] = {
    "creator": "creator",
    "creator_monthly": "creator",
    "creator-monthly": "creator",
    "creator_annual": "creator_annual",
    "creator-annual": "creator_annual",
    "creator_yearly": "creator_annual",
    "pro": "pro",
    "pro_monthly": "pro",
    "pro-monthly": "pro",
    "pro_annual": "pro_annual",
    "pro-annual": "pro_annual",
    "pro_yearly": "pro_annual",
    "business": "business",
    "business_monthly": "business",
    "business-monthly": "business",
    "business_annual": "business_annual",
    "business-annual": "business_annual",
    "business_yearly": "business_annual",
    "topup_s": "topup_s",
    "topup-s": "topup_s",
    "topup_m": "topup_m",
    "topup-m": "topup_m",
    "topup_l": "topup_l",
    "topup-l": "topup_l",
    "self_hosted": "self_hosted",
    "self-hosted": "self_hosted",
    "self_hosted_annual": "self_hosted",
    "self-hosted-annual": "self_hosted",
}


def normalize_topup_pack(pack: str | None) -> str | None:
    """Normalize a top-up pack slug or alias (s/m/l/starter/studio/agency/topup_s/...) to canonical pack id."""
    if not isinstance(pack, str):
        return None
    return _TOPUP_ALIASES.get(pack.strip().lower())


def normalize_checkout_plan(plan: str, interval: str | None = None) -> tuple[str, str, str]:
    """Normalize a checkout plan + optional interval into `(catalog_key, internal_plan, interval)`.

    Raises `ValueError` for unknown plans or invalid intervals.
    """
    raw = (plan or "").strip().lower().replace("-", "_")
    norm_interval = (interval or "").strip().lower() or None
    if norm_interval is not None and norm_interval not in ("month", "year", "monthly", "annual"):
        raise ValueError("interval must be month or year")
    if norm_interval == "monthly":
        norm_interval = "month"
    elif norm_interval == "annual":
        norm_interval = "year"

    if raw in ("self_hosted", "self_hosted_annual"):
        if norm_interval == "month":
            raise ValueError("self_hosted license is billed annually")
        return ("self_hosted", "self_hosted", "year")

    if raw in ("creator_annual", "creator_yearly"):
        return ("creator_annual", "creator", "year")
    if raw in ("pro_annual", "pro_yearly"):
        return ("pro_annual", "pro", "year")
    if raw in ("business_annual", "business_yearly"):
        return ("business_annual", "business", "year")

    if raw in ("creator", "creator_monthly"):
        if norm_interval == "year":
            return ("creator_annual", "creator", "year")
        return ("creator", "creator", "month")
    if raw in ("pro", "pro_monthly"):
        if norm_interval == "year":
            return ("pro_annual", "pro", "year")
        return ("pro", "pro", "month")
    if raw in ("business", "business_monthly"):
        if norm_interval == "year":
            return ("business_annual", "business", "year")
        return ("business", "business", "month")

    raise ValueError(
        "plan must be one of creator, creator_annual, pro, pro_annual, business, business_annual, or self_hosted"
    )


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
    """Parse `VS_POLAR_PRODUCT_IDS` / `POLAR_PRODUCT_IDS` into `{catalog_key: product_id}`.

    Supports JSON object (`{"creator":"...","creator_annual":"...","pro":"...","pro_annual":"...",
    "business":"...","business_annual":"...","topup_s":"...","topup_m":"...","topup_l":"...",
    "self_hosted":"..."}`), comma-separated `key=product_id` pairs, or a single product ID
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
                canonical = _POLAR_KEY_ALIASES.get(str(k).strip().lower())
                pid = str(v).strip() if isinstance(v, str) else ""
                if canonical and pid:
                    out[canonical] = pid
        return out
    if "=" in text or ":" in text:
        for part in text.split(","):
            item = part.strip()
            if not item:
                continue
            sep = "=" if "=" in item else ":"
            k, _, v = item.partition(sep)
            canonical = _POLAR_KEY_ALIASES.get(k.strip().lower())
            pid = v.strip()
            if canonical and pid:
                out[canonical] = pid
        return out
    return {"pro": text}


def polar_catalog_item_for_product_id(product_id: str | None, settings: Any | None = None) -> dict[str, Any] | None:
    """Resolve a Polar product ID to its canonical catalog descriptor (subscription, topup, or license)."""
    if not product_id or settings is None:
        return None
    mapping = parse_polar_product_ids(getattr(settings, "polar_product_ids", ""))
    for catalog_key, pid in mapping.items():
        if pid == product_id:
            spec = POLAR_CATALOG_SPEC.get(catalog_key)
            if spec is None:
                return None
            kind, plan_name, interval, pack_id = spec
            return {
                "catalog_key": catalog_key,
                "kind": kind,
                "plan": plan_name,
                "interval": interval,
                "pack_id": pack_id,
            }
    return None


def polar_plan_for_product_id(product_id: str | None, settings: Any | None = None) -> str | None:
    """Resolve a Polar product ID to an internal plan name (`creator`, `pro`, `business`, or `self_hosted`).

    Returns None for top-up credit packs so one-time top-up orders never overwrite a tenant's subscription plan.
    """
    item = polar_catalog_item_for_product_id(product_id, settings)
    if item is None or item["kind"] == "topup":
        return None
    return item["plan"]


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


def format_polar_price_details(product: Mapping[str, Any]) -> tuple[str | None, int | None, str | None, str]:
    """Extract `(price_display, price_amount_cents, currency, interval)` from a Polar Product API payload."""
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
        return "$0", 0, "usd", interval_str

    raw_amount = chosen.get("price_amount")
    if not isinstance(raw_amount, int) or isinstance(raw_amount, bool) or raw_amount < 0:
        return None, None, None, interval_str

    currency = str(chosen.get("price_currency") or "usd").strip().lower()
    symbol = _CURRENCY_SYMBOLS.get(currency)
    whole, cents = divmod(raw_amount, 100)
    num = f"{whole:,}" if cents == 0 else f"{whole:,}.{cents:02d}"
    display = f"{symbol}{num}" if symbol else f"{num} {currency.upper()}"
    return display, raw_amount, currency, interval_str


def format_polar_price(product: Mapping[str, Any]) -> tuple[str | None, str]:
    """Extract `(price_display, interval)` from a Polar Product API payload."""
    display, _amount, _currency, interval_str = format_polar_price_details(product)
    return display, interval_str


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

    order_id: str | None = None
    if event_type.startswith("order."):
        raw_order = data.get("id")
        if isinstance(raw_order, str) and raw_order.strip():
            order_id = raw_order.strip()
    elif event_type.startswith("refund."):
        raw_order = data.get("order_id") or _as_map(data.get("order")).get("id")
        if isinstance(raw_order, str) and raw_order.strip():
            order_id = raw_order.strip()

    subscription_id: str | None = None
    if event_type.startswith("subscription."):
        raw_sub = data.get("id")
        if isinstance(raw_sub, str) and raw_sub:
            subscription_id = raw_sub
    else:
        raw_sub = data.get("subscription_id") or _as_map(data.get("subscription")).get("id")
        if isinstance(raw_sub, str) and raw_sub:
            subscription_id = raw_sub

    catalog_item = polar_catalog_item_for_product_id(
        product_id if isinstance(product_id, str) else None,
        settings,
    )
    kind = catalog_item["kind"] if catalog_item is not None else "subscription"
    catalog_key = catalog_item["catalog_key"] if catalog_item is not None else None
    pack_id = catalog_item["pack_id"] if catalog_item is not None else None
    plan = catalog_item["plan"] if (catalog_item is not None and catalog_item["kind"] != "topup") else None

    if pack_id is None:
        meta_pack = normalize_topup_pack(
            metadata.get("pack_id")
            if isinstance(metadata.get("pack_id"), str)
            else (metadata.get("pack") if isinstance(metadata.get("pack"), str) else None)
        )
        if meta_pack is not None:
            pack_id = meta_pack
            kind = "topup"
            catalog_key = meta_pack
            plan = None

    if kind != "topup" and plan is None:
        meta_plan = metadata.get("plan")
        if isinstance(meta_plan, str):
            try:
                ck, resolved_plan, _iv = normalize_checkout_plan(meta_plan)
                plan = resolved_plan
                catalog_key = catalog_key or ck
                if resolved_plan == "self_hosted":
                    kind = "license"
            except ValueError:
                pass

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
        "order_id": order_id,
        "kind": kind,
        "catalog_key": catalog_key,
        "pack_id": pack_id,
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


def resolve_plan_price_id(stripe: StripeClient, plan: str, settings: Any, *, interval: str | None = None) -> str:
    """Resolve the Stripe price id for `plan` from config (explicit price id first, else lookup key)."""
    try:
        catalog_key, internal_plan, resolved_interval = normalize_checkout_plan(plan, interval=interval)
    except ValueError as exc:
        raise BillingError(f"unknown billing plan {plan!r}", status=422) from exc
    if internal_plan == "pro" and resolved_interval == "month":
        explicit = getattr(settings, "stripe_price_pro", "").strip()
        lookup = getattr(settings, "stripe_lookup_pro", "").strip() or "vs_pro_monthly"
        return explicit or stripe.price_for_lookup_key(lookup)
    if internal_plan == "business" and resolved_interval == "month":
        explicit = getattr(settings, "stripe_price_business", "").strip()
        lookup = getattr(settings, "stripe_lookup_business", "").strip() or "vs_business_monthly"
        return explicit or stripe.price_for_lookup_key(lookup)
    default_lookups = {
        "creator": "vs_creator_monthly",
        "creator_annual": "vs_creator_annual",
        "pro_annual": "vs_pro_annual",
        "business_annual": "vs_business_annual",
        "self_hosted": "vs_self_hosted_annual",
    }
    lookup = default_lookups.get(catalog_key)
    if not lookup:
        raise BillingError(f"unknown billing plan {plan!r}", status=422)
    return stripe.price_for_lookup_key(lookup)


def _plan_limits_dict(plan_obj: Any) -> dict[str, Any]:
    from video_studio.quotas import allowed_resolutions_for_plan

    return {
        "monthly_render_seconds": plan_obj.monthly_render_seconds,
        "max_concurrent_jobs": plan_obj.max_concurrent_jobs,
        "max_video_seconds": plan_obj.max_video_seconds,
        "max_upload_bytes": plan_obj.max_upload_bytes,
        "max_upload_seconds": plan_obj.max_upload_seconds,
        "max_upload_storage_bytes": plan_obj.max_upload_storage_bytes,
        "max_export_resolution": plan_obj.max_export_resolution,
        "allowed_export_resolutions": list(allowed_resolutions_for_plan(plan_obj)),
    }


def _plan_entitlements_dict(plan_obj: Any, settings: Any) -> dict[str, Any]:
    from video_studio.quotas import CREDIT_USD_VALUE
    from video_studio.spend import plan_spend_cap_usd

    configured_cap_usd, _ = plan_spend_cap_usd(settings, plan_obj.name)
    included_usd = (
        None
        if plan_obj.byok
        else round(
            configured_cap_usd if configured_cap_usd is not None else plan_obj.included_ai_credits * CREDIT_USD_VALUE,
            2,
        )
    )
    included_credits = (
        0
        if plan_obj.byok
        else (
            int(round(configured_cap_usd / CREDIT_USD_VALUE))
            if configured_cap_usd is not None
            else plan_obj.included_ai_credits
        )
    )
    return {
        "included_ai_credits": included_credits,
        "included_ai_allowance_usd": included_usd,
        "credit_usd_value": CREDIT_USD_VALUE,
        "monthly_render_minutes": None if plan_obj.unlimited_renders else plan_obj.monthly_render_seconds // 60,
        "max_video_seconds": plan_obj.max_video_seconds,
        "max_export_resolution": plan_obj.max_export_resolution,
        "unlimited_renders": plan_obj.unlimited_renders,
        "byok": plan_obj.byok,
    }


def billing_plans_catalog(
    settings: Any,
    *,
    polar_client: PolarClient | None = None,
    kind: str | None = None,
    interval: str | None = None,
) -> list[dict[str, Any]]:
    """Build the public billing catalog from config, Polar Product API cache, and quotas (VS-10-002).

    Includes Free, Creator (monthly + annual), Pro (monthly + annual), Business (monthly + annual),
    one-time Top-Up credit packs (S/M/L), and the Self-Hosted Commercial License.
    Never hard-codes retail dollar prices: paid prices are fetched live from Polar's Products API
    and cached, or supplied via config (`VS_STRIPE_PLANS_JSON`).
    """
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

    provider = getattr(settings, "payments_provider", "polar")
    polar_products = parse_polar_product_ids(getattr(settings, "polar_product_ids", ""))
    polar_token_set = bool(getattr(settings, "polar_access_token", "").strip()) or polar_client is not None
    stripe_enabled = bool(getattr(settings, "stripe_secret_key", "").strip())

    def _hydrate_polar(
        catalog_id: str,
        default_name: str,
        default_desc: str,
        default_interval: str,
        extra: dict[str, Any],
    ) -> tuple[str, str, str | None, int | None, str | None, str, str | None, bool]:
        name = str(extra.get("name") or default_name)
        description = str(extra.get("description") or default_desc)
        price_display: str | None = extra.get("price_display")
        price_amount_cents: int | None = (
            extra.get("price_amount_cents")
            if isinstance(extra.get("price_amount_cents"), int)
            and not isinstance(extra.get("price_amount_cents"), bool)
            else None
        )
        currency: str | None = str(extra.get("currency")).lower() if isinstance(extra.get("currency"), str) else None
        resolved_interval = str(extra.get("interval") or default_interval)
        polar_product_id = polar_products.get(catalog_id)

        if provider == "polar":
            checkout_enabled = bool(polar_token_set and polar_product_id)
            if polar_product_id and polar_token_set:
                product = get_cached_polar_product(polar_product_id, settings, client=polar_client)
                if product:
                    live_price, live_cents, live_currency, live_interval = format_polar_price_details(product)
                    if live_price is not None:
                        price_display = live_price
                    if live_cents is not None:
                        price_amount_cents = live_cents
                    if live_currency is not None:
                        currency = live_currency
                    resolved_interval = live_interval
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
        return (
            name,
            description,
            price_display,
            price_amount_cents,
            currency,
            resolved_interval,
            polar_product_id if provider == "polar" else None,
            checkout_enabled,
        )

    entries: list[dict[str, Any]] = []

    # 1. Free tier (no paid checkout)
    free_plan = PLANS["free"]
    free_extra = configured_overrides.get("free", {})
    entries.append(
        {
            "id": "free",
            "kind": "subscription",
            "plan": "free",
            "provider": provider,
            "name": str(free_extra.get("name") or "Free"),
            "description": str(
                free_extra.get("description")
                or "5 render min/mo, 1080p up to 60 s, offline/stock drafts + 10 AI credits"
            ),
            "price_display": "$0",
            "price_amount_cents": 0,
            "currency": "usd",
            "interval": "month",
            "product_id": None,
            "price_id": None,
            "lookup_key": None,
            "checkout_enabled": False,
            "limits": _plan_limits_dict(free_plan),
            "entitlements": _plan_entitlements_dict(free_plan, settings),
        }
    )

    # 2. Hosted subscription tiers (monthly + annual) & Self-Hosted Commercial License
    catalog_rows = (
        (
            "creator",
            "subscription",
            "creator",
            "Creator",
            "60 render min/mo, 1080p up to 3 min, 450 AI credits",
            "month",
            "",
            "",
            "vs_creator_monthly",
        ),
        (
            "creator_annual",
            "subscription",
            "creator",
            "Creator (Annual)",
            "60 render min/mo, 1080p up to 3 min, 450 AI credits (annual billing)",
            "year",
            "",
            "",
            "vs_creator_annual",
        ),
        (
            "pro",
            "subscription",
            "pro",
            "Pro",
            "200 render min/mo, 1440p (2K) up to 10 min, 1,300 AI credits",
            "month",
            "stripe_price_pro",
            "stripe_lookup_pro",
            "vs_pro_monthly",
        ),
        (
            "pro_annual",
            "subscription",
            "pro",
            "Pro (Annual)",
            "200 render min/mo, 1440p (2K) up to 10 min, 1,300 AI credits (annual billing)",
            "year",
            "",
            "",
            "vs_pro_annual",
        ),
        (
            "business",
            "subscription",
            "business",
            "Business",
            "600 render min/mo, 2160p (4K) up to 30 min, 3,200 AI credits",
            "month",
            "stripe_price_business",
            "stripe_lookup_business",
            "vs_business_monthly",
        ),
        (
            "business_annual",
            "subscription",
            "business",
            "Business (Annual)",
            "600 render min/mo, 2160p (4K) up to 30 min, 3,200 AI credits (annual billing)",
            "year",
            "",
            "",
            "vs_business_annual",
        ),
        (
            "self_hosted",
            "license",
            "self_hosted",
            "Self-Hosted Commercial License",
            "Annual per-server commercial license, unlimited render minutes, bring your own provider keys (BYOK)",
            "year",
            "",
            "",
            "vs_self_hosted_annual",
        ),
    )

    for (
        catalog_id,
        item_kind,
        plan_id,
        default_name,
        default_desc,
        default_interval,
        price_attr,
        lookup_attr,
        default_lookup,
    ) in catalog_rows:
        plan_obj = PLANS[plan_id]
        extra = configured_overrides.get(catalog_id, {})
        (
            name,
            description,
            price_display,
            price_amount_cents,
            currency,
            resolved_interval,
            product_id,
            checkout_enabled,
        ) = _hydrate_polar(catalog_id, default_name, default_desc, default_interval, extra)
        price_id = getattr(settings, price_attr, "").strip() or None if price_attr else None
        lookup_key = (getattr(settings, lookup_attr, "").strip() or default_lookup) if lookup_attr else default_lookup

        entries.append(
            {
                "id": catalog_id,
                "kind": item_kind,
                "plan": plan_id,
                "provider": provider,
                "name": name,
                "description": description,
                "price_display": price_display,
                "price_amount_cents": price_amount_cents,
                "currency": currency,
                "interval": resolved_interval,
                "product_id": product_id,
                "price_id": price_id,
                "lookup_key": lookup_key,
                "checkout_enabled": checkout_enabled,
                "limits": _plan_limits_dict(plan_obj),
                "entitlements": _plan_entitlements_dict(plan_obj, settings),
            }
        )

    # 3. Optional one-time Top-Up Credit Packs (12-month rollover)
    for pack_id, pack in TOPUP_PACKS.items():
        extra = configured_overrides.get(pack_id, {})
        (
            name,
            description,
            price_display,
            price_amount_cents,
            currency,
            resolved_interval,
            product_id,
            checkout_enabled,
        ) = _hydrate_polar(pack_id, pack.name, pack.description, "one_time", extra)
        entries.append(
            {
                "id": pack.id,
                "kind": "topup",
                "plan": None,
                "pack_id": pack.id,
                "provider": provider,
                "name": name,
                "description": description,
                "price_display": price_display,
                "price_amount_cents": price_amount_cents,
                "currency": currency,
                "interval": resolved_interval,
                "product_id": product_id,
                "price_id": None,
                "lookup_key": f"vs_{pack.id}",
                "checkout_enabled": checkout_enabled,
                "credits": pack.credits,
                "ai_allowance_usd": pack.ai_allowance_usd,
                "bonus_render_seconds": pack.bonus_render_seconds,
                "bonus_render_minutes": pack.bonus_render_seconds // 60,
                "rollover_months": pack.rollover_months,
                "limits": {
                    "monthly_render_seconds": pack.bonus_render_seconds,
                    "max_concurrent_jobs": 0,
                    "max_video_seconds": 0,
                    "max_upload_bytes": 0,
                    "max_upload_seconds": 0,
                    "max_upload_storage_bytes": 0,
                    "max_export_resolution": "2160p",
                    "allowed_export_resolutions": ["1080p", "1440p", "2160p"],
                },
                "entitlements": {
                    "included_ai_credits": pack.credits,
                    "included_ai_allowance_usd": pack.ai_allowance_usd,
                    "credit_usd_value": 0.01,
                    "bonus_render_minutes": pack.bonus_render_seconds // 60,
                    "rollover_months": pack.rollover_months,
                },
            }
        )

    if kind:
        want_kind = kind.strip().lower()
        entries = [e for e in entries if e["kind"] == want_kind]
    if interval:
        want_iv = interval.strip().lower()
        entries = [e for e in entries if e["interval"] == want_iv]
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
        "plan": plan if isinstance(plan, str) and plan in PAID_PLANS else None,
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


# ---------- Credit top-ups ledger, usage summary, and 402 plan entitlement gates (VS-10-002) ----------


def _dialect_insert(db: Any, model: Any):
    bind = db.get_bind()
    dialect = bind.dialect.name if bind is not None else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(model)
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    return pg_insert(model)


def record_credit_topup_grant(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    provider: str,
    external_order_id: str,
    pack_id: str,
    product_id: str | None = None,
    webhook_event_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[Any | None, bool]:
    """Idempotently record a credit top-up grant keyed by `(provider, external_order_id, 'topup_grant')`.

    Returns `(entry, True)` on first insert or `(existing_entry, False)` when replayed.
    """
    from sqlalchemy import select

    from video_studio.db import BillingCreditLedger, utcnow

    norm_pack = normalize_topup_pack(pack_id)
    if norm_pack is None or norm_pack not in TOPUP_PACKS:
        raise ValueError(f"unknown top-up pack {pack_id!r}")
    order_id = (external_order_id or "").strip()
    if not order_id:
        raise ValueError("external_order_id is required for top-up credit grant")
    pack = TOPUP_PACKS[norm_pack]
    cur = now or utcnow()
    expires_at = cur + timedelta(days=TOPUP_ROLLOVER_DAYS)
    row_id = uuid.uuid4()

    stmt = (
        _dialect_insert(db, BillingCreditLedger)
        .values(
            id=row_id,
            tenant_id=tenant_id,
            provider=provider,
            external_order_id=order_id,
            entry_type="topup_grant",
            pack_id=pack.id,
            product_id=product_id,
            credits_delta=pack.credits,
            ai_allowance_micros=pack.ai_allowance_micros,
            bonus_render_seconds=pack.bonus_render_seconds,
            expires_at=expires_at,
            webhook_event_id=webhook_event_id,
            meta=dict(meta or {}),
            created_at=cur,
        )
        .on_conflict_do_nothing(index_elements=["provider", "external_order_id", "entry_type"])
        .returning(BillingCreditLedger.id)
    )
    inserted_id = db.execute(stmt).scalar_one_or_none()
    if inserted_id is None:
        existing = db.execute(
            select(BillingCreditLedger).where(
                BillingCreditLedger.provider == provider,
                BillingCreditLedger.external_order_id == order_id,
                BillingCreditLedger.entry_type == "topup_grant",
            )
        ).scalar_one_or_none()
        return existing, False
    row = db.get(BillingCreditLedger, inserted_id)
    return row, True


def record_credit_topup_refund(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    provider: str,
    external_order_id: str,
    webhook_event_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[Any | None, bool]:
    """Idempotently claw back a previously granted top-up order on full refund."""
    from sqlalchemy import select

    from video_studio.db import BillingCreditLedger, utcnow

    order_id = (external_order_id or "").strip()
    if not order_id:
        return None, False
    grant = db.execute(
        select(BillingCreditLedger).where(
            BillingCreditLedger.tenant_id == tenant_id,
            BillingCreditLedger.provider == provider,
            BillingCreditLedger.external_order_id == order_id,
            BillingCreditLedger.entry_type == "topup_grant",
        )
    ).scalar_one_or_none()
    if grant is None:
        return None, False

    cur = now or utcnow()
    row_id = uuid.uuid4()
    stmt = (
        _dialect_insert(db, BillingCreditLedger)
        .values(
            id=row_id,
            tenant_id=tenant_id,
            provider=provider,
            external_order_id=order_id,
            entry_type="refund_clawback",
            pack_id=grant.pack_id,
            product_id=grant.product_id,
            credits_delta=-abs(int(grant.credits_delta)),
            ai_allowance_micros=-abs(int(grant.ai_allowance_micros)),
            bonus_render_seconds=-abs(int(grant.bonus_render_seconds)),
            expires_at=grant.expires_at,
            webhook_event_id=webhook_event_id,
            meta=dict(meta or {}),
            created_at=cur,
        )
        .on_conflict_do_nothing(index_elements=["provider", "external_order_id", "entry_type"])
        .returning(BillingCreditLedger.id)
    )
    inserted_id = db.execute(stmt).scalar_one_or_none()
    if inserted_id is None:
        existing = db.execute(
            select(BillingCreditLedger).where(
                BillingCreditLedger.provider == provider,
                BillingCreditLedger.external_order_id == order_id,
                BillingCreditLedger.entry_type == "refund_clawback",
            )
        ).scalar_one_or_none()
        return existing, False
    row = db.get(BillingCreditLedger, inserted_id)
    return row, True


def active_credit_balance(
    db: Any,
    tenant_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sum unexpired credit top-up balances (AI credits, micro-USD allowance, bonus render seconds)."""
    from sqlalchemy import func, or_, select

    from video_studio.db import BillingCreditLedger, utcnow

    cur = now or utcnow()
    row = db.execute(
        select(
            func.coalesce(func.sum(BillingCreditLedger.credits_delta), 0),
            func.coalesce(func.sum(BillingCreditLedger.ai_allowance_micros), 0),
            func.coalesce(func.sum(BillingCreditLedger.bonus_render_seconds), 0),
            func.count(BillingCreditLedger.id),
        ).where(
            BillingCreditLedger.tenant_id == tenant_id,
            or_(BillingCreditLedger.expires_at.is_(None), BillingCreditLedger.expires_at > cur),
        )
    ).one()
    credits = max(0, int(row[0] or 0))
    ai_micros = max(0, int(row[1] or 0))
    bonus_render_seconds = max(0, int(row[2] or 0))
    entries_count = int(row[3] or 0)
    return {
        "credits": credits,
        "ai_allowance_micros": ai_micros,
        "ai_allowance_usd": round(ai_micros / 1_000_000, 6),
        "bonus_render_seconds": bonus_render_seconds,
        "entries_count": entries_count,
    }


def recommended_upgrade_plan(
    current_plan: str,
    *,
    required_video_seconds: int | None = None,
    required_resolution: str | None = None,
) -> str:
    """Return the lowest hosted plan tier that satisfies the requested limits or upgrades past `current_plan`."""
    from video_studio.quotas import PLANS, plan_allows_resolution

    order = ("free", "creator", "pro", "business")
    if required_video_seconds is not None or required_resolution is not None:
        for candidate in order:
            p = PLANS[candidate]
            if required_video_seconds is not None and p.max_video_seconds < required_video_seconds:
                continue
            if required_resolution is not None and not plan_allows_resolution(p, required_resolution):
                continue
            return candidate
        return "business"
    if current_plan == "free":
        return "creator"
    if current_plan == "creator":
        return "pro"
    return "business"


def raise_upgrade_required(
    settings: Any,
    *,
    code: str,
    message: str,
    plan: str,
    required_plan: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> NoReturn:
    """Raise HTTP 402 Payment Required with structured upgrade & top-up links."""
    from fastapi import HTTPException, status

    pricing_url = f"{settings.web_origin}/pricing"
    upgrade_url = f"{pricing_url}?upgrade={required_plan}" if required_plan else pricing_url
    topup_url = f"{pricing_url}#topups"
    payload: dict[str, Any] = {
        "code": code,
        "message": message,
        "plan": plan,
        "pricing_url": pricing_url,
        "upgrade_url": upgrade_url,
        "topup_url": topup_url,
    }
    if required_plan:
        payload["required_plan"] = required_plan
    if details:
        payload.update(dict(details))
    raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, payload)


def check_ai_credit_entitlement(
    db: Any,
    settings: Any,
    tenant_id: uuid.UUID,
    *,
    operation: str = "",
    requested_usd: float = 0.0,
    now: datetime | None = None,
    rollback_on_deny: bool = False,
) -> dict[str, Any]:
    """Enforce effective monthly AI credit allowance (plan allowance + unexpired top-up credits).

    Self-hosted BYOK tenants are exempt. Raises HTTP 402 with upgrade/top-up links when exhausted.
    """
    from video_studio.db import Tenant, utcnow
    from video_studio.observability import audit
    from video_studio.providers.budget import MICROS, to_micros_ceil
    from video_studio.quotas import CREDIT_MICROS, CREDIT_USD_VALUE
    from video_studio.spend import plan_spend_cap_usd, tenant_unified_charged_micros
    from video_studio.usage import plan_for

    cur = now or utcnow()
    tenant = db.get(Tenant, tenant_id)
    plan = plan_for(tenant, settings)
    if plan.byok:
        return {"allowed": True, "byok": True, "plan": plan.name}

    configured_cap_usd, _ = plan_spend_cap_usd(settings, plan.name)
    base_micros = (
        to_micros_ceil(configured_cap_usd)
        if configured_cap_usd is not None
        else int(plan.included_ai_credits) * CREDIT_MICROS
    )
    topup = active_credit_balance(db, tenant_id, now=cur)
    effective_micros = base_micros + int(topup["ai_allowance_micros"])
    used_micros = tenant_unified_charged_micros(db, tenant_id, cur)
    requested_micros = to_micros_ceil(requested_usd) if requested_usd > 0 else 0

    exceeded = (
        (used_micros + requested_micros > effective_micros)
        if requested_micros > 0
        else (used_micros >= effective_micros)
    )
    if exceeded:
        if rollback_on_deny:
            db.rollback()
        next_plan = recommended_upgrade_plan(plan.name)
        used_credits = round(used_micros / CREDIT_MICROS, 2)
        limit_credits = round(effective_micros / CREDIT_MICROS, 2)
        audit(
            "billing.ai_credits_exhausted",
            tenant=str(tenant_id),
            plan=plan.name,
            operation=operation,
            used_usd=round(used_micros / MICROS, 6),
            limit_usd=round(effective_micros / MICROS, 6),
        )
        raise_upgrade_required(
            settings,
            code="ai_credits_exhausted",
            message=(
                f"monthly AI credit allowance exhausted ({used_credits:g}/{limit_credits:g} credits used on "
                f"'{plan.name}' plan); upgrade to '{next_plan}' or purchase a top-up pack"
            ),
            plan=plan.name,
            required_plan=next_plan,
            details={
                "operation": operation or None,
                "ai_credits_used": used_credits,
                "ai_credits_limit": limit_credits,
                "ai_allowance_used_usd": round(used_micros / MICROS, 6),
                "ai_allowance_limit_usd": round(effective_micros / MICROS, 6),
                "topup_credits_available": topup["credits"],
                "credit_usd_value": CREDIT_USD_VALUE,
            },
        )
    return {
        "allowed": True,
        "byok": False,
        "plan": plan.name,
        "used_micros": used_micros,
        "effective_micros": effective_micros,
        "topup_credits": topup["credits"],
    }


def tenant_billing_usage(
    db: Any,
    settings: Any,
    tenant_id: uuid.UUID,
    *,
    month: str | None = None,
    ledger_limit: int = 20,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the `/v1/billing/usage` payload combining render quota, AI credits, spend, and top-up ledger."""
    from sqlalchemy import select

    from video_studio.db import BillingCreditLedger, Tenant, utcnow
    from video_studio.providers.budget import MICROS, to_micros_ceil
    from video_studio.quotas import CREDIT_MICROS, CREDIT_USD_VALUE, allowed_resolutions_for_plan, next_period_start
    from video_studio.spend import account_spend_summary, plan_spend_cap_usd
    from video_studio.usage import current_usage, plan_for

    cur = now or utcnow()
    tenant = db.get(Tenant, tenant_id)
    plan = plan_for(tenant, settings)
    usage = current_usage(db, tenant, cur)
    spend_summary = account_spend_summary(db, settings, tenant_id, month=month, now=cur)
    topup = active_credit_balance(db, tenant_id, now=cur)

    configured_cap_usd, _ = plan_spend_cap_usd(settings, plan.name)
    base_ai_micros = (
        0
        if plan.byok
        else (
            to_micros_ceil(configured_cap_usd)
            if configured_cap_usd is not None
            else int(plan.included_ai_credits) * CREDIT_MICROS
        )
    )
    effective_ai_micros = base_ai_micros + int(topup["ai_allowance_micros"])
    used_usd = float(spend_summary["totals"]["charged_usd"])
    used_micros = to_micros_ceil(used_usd) if used_usd > 0 else 0
    remaining_ai_micros = max(0, effective_ai_micros - used_micros) if not plan.byok else None

    bonus_render_s = int(topup["bonus_render_seconds"])
    effective_render_s = None if plan.unlimited_renders else (plan.monthly_render_seconds + bonus_render_s)
    remaining_render_s = None if effective_render_s is None else max(0, effective_render_s - usage.render_seconds_used)

    ledger_rows = list(
        db.execute(
            select(BillingCreditLedger)
            .where(BillingCreditLedger.tenant_id == tenant_id)
            .order_by(BillingCreditLedger.created_at.desc())
            .limit(max(1, min(int(ledger_limit), 100)))
        ).scalars()
    )

    pricing_url = f"{settings.web_origin}/pricing"
    return {
        "tenant_id": str(tenant.id),
        "name": tenant.name,
        "plan": plan.name,
        "provider": settings.payments_provider,
        "polar_env": settings.polar_env if settings.payments_provider == "polar" else None,
        "billing_status": tenant.billing_status,
        "active": tenant.billing_status == "active",
        "pricing_url": pricing_url,
        "upgrade_url": pricing_url,
        "topup_url": f"{pricing_url}#topups",
        "month": spend_summary["month"],
        "period": {
            "render_period_start": usage.period_start.isoformat(),
            "render_period_end": next_period_start(usage.period_start, tenant.created_at.day).isoformat(),
            "spend_period_start": spend_summary["period_start"],
            "spend_period_end": spend_summary["period_end"],
        },
        "render": {
            "used_seconds": usage.render_seconds_used,
            "plan_limit_seconds": plan.monthly_render_seconds,
            "topup_bonus_seconds": bonus_render_s,
            "effective_limit_seconds": effective_render_s,
            "remaining_seconds": remaining_render_s,
            "unlimited": plan.unlimited_renders,
            "jobs_running": usage.jobs_running,
            "max_concurrent_jobs": plan.max_concurrent_jobs,
            "max_video_seconds": plan.max_video_seconds,
            "max_export_resolution": plan.max_export_resolution,
            "allowed_export_resolutions": list(allowed_resolutions_for_plan(plan)),
        },
        "ai_credits": {
            "credit_usd_value": CREDIT_USD_VALUE,
            "plan_included_credits": round(base_ai_micros / CREDIT_MICROS, 2) if not plan.byok else 0,
            "plan_included_usd": round(base_ai_micros / MICROS, 6) if not plan.byok else None,
            "configured_spend_cap_usd": configured_cap_usd,
            "topup_credits_balance": topup["credits"],
            "topup_usd_balance": topup["ai_allowance_usd"],
            "effective_limit_credits": round(effective_ai_micros / CREDIT_MICROS, 2) if not plan.byok else None,
            "effective_limit_usd": round(effective_ai_micros / MICROS, 6) if not plan.byok else None,
            "used_credits": round(used_micros / CREDIT_MICROS, 2),
            "used_usd": used_usd,
            "remaining_credits": round(remaining_ai_micros / CREDIT_MICROS, 2)
            if remaining_ai_micros is not None
            else None,
            "remaining_usd": round(remaining_ai_micros / MICROS, 6) if remaining_ai_micros is not None else None,
            "over_allowance": bool(not plan.byok and used_micros >= effective_ai_micros),
            "byok": plan.byok,
            "sources": {
                "provider_usd": spend_summary["sources"]["provider"]["charged_usd"],
                "agent_usd": spend_summary["sources"]["agent"]["charged_usd"],
                "studio_usd": spend_summary["sources"]["studio"]["charged_usd"],
            },
        },
        "topups": {
            "active_credits": topup["credits"],
            "active_usd": topup["ai_allowance_usd"],
            "active_bonus_render_seconds": bonus_render_s,
            "entries_count": topup["entries_count"],
            "ledger": [
                {
                    "id": str(row.id),
                    "provider": row.provider,
                    "external_order_id": row.external_order_id,
                    "entry_type": row.entry_type,
                    "pack_id": row.pack_id,
                    "product_id": row.product_id,
                    "credits_delta": row.credits_delta,
                    "ai_allowance_usd": round(int(row.ai_allowance_micros) / MICROS, 6),
                    "bonus_render_seconds": row.bonus_render_seconds,
                    "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                    "created_at": row.created_at.isoformat(),
                }
                for row in ledger_rows
            ],
        },
    }
