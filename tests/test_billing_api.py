import hashlib
import hmac
import json
import time
import uuid

import httpx
import pytest

from video_studio.billing import StripeClient
from video_studio.db import Tenant, session_scope

pytestmark = pytest.mark.db
SECRET = "whsec_test_secret"


@pytest.fixture
def billing_env(monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("VS_STRIPE_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.url.query.decode(), request.content.decode()))
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": f"cus_{uuid.uuid4().hex[:12]}"})
        if request.url.path == "/v1/prices":
            return httpx.Response(200, json={"data": [{"id": "price_pro"}]})
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/s1"})
        if request.url.path == "/v1/billing_portal/sessions":
            return httpx.Response(200, json={"url": "https://portal.stripe.test/p1"})
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    monkeypatch.setattr(
        "video_studio.api._stripe",
        lambda: StripeClient("sk_test_dummy", httpx.Client(transport=httpx.MockTransport(handler))),
    )
    yield calls
    get_settings.cache_clear()


def _hook(client, payload: bytes, sig: str):
    return client.post("/v1/billing/webhook", content=payload, headers={"Stripe-Signature": sig})


def _signed(event: dict, secret: str = SECRET, ts: int | None = None) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    t = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, f"t={t},v1={sig}"


def _sub_event(kind: str, tenant_id: str, status: str = "active", lookup: str = "vs_pro_monthly") -> dict:
    return {
        "id": f"evt_{uuid.uuid4().hex[:8]}",
        "type": kind,
        "data": {
            "object": {
                "object": "subscription",
                "status": status,
                "metadata": {"tenant_id": tenant_id},
                "items": {"data": [{"price": {"lookup_key": lookup}}]},
            }
        },
    }


def test_checkout_creates_customer_once_and_returns_url(client, make_tenant, billing_env):
    tid, h = make_tenant("bill", plan="free")
    r1 = client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=h)
    r2 = client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=h)
    assert r1.status_code == r2.status_code == 200 and r1.json()["url"].startswith("https://checkout.stripe.test")
    assert sum(1 for c in billing_env if c[1] == "/v1/customers") == 1
    with session_scope() as db:
        assert db.get(Tenant, uuid.UUID(tid)).stripe_customer_id.startswith("cus_")
    checkout = next(c for c in billing_env if c[1] == "/v1/checkout/sessions")
    assert "client_reference_id=" + tid in checkout[3] and "mode=subscription" in checkout[3]
    prices = next(c for c in billing_env if c[1] == "/v1/prices")
    assert "vs_pro_monthly" in prices[2]
    assert client.post("/v1/billing/checkout", json={"plan": "enterprise"}, headers=h).status_code == 422


def test_portal_requires_customer(client, make_tenant, billing_env):
    _, h = make_tenant("portal", plan="free")
    assert client.post("/v1/billing/portal", headers=h).status_code == 409
    client.post("/v1/billing/checkout", json={"plan": "business"}, headers=h)
    assert client.post("/v1/billing/portal", headers=h).json()["url"].startswith("https://portal.stripe.test")


def test_webhook_switches_plan_and_rejects_bad_signatures(client, make_tenant, billing_env):
    tid, h = make_tenant("hook", plan="free")
    payload, sig = _signed(_sub_event("customer.subscription.created", tid))
    r = client.post("/v1/billing/webhook", content=payload, headers={"Stripe-Signature": sig})
    assert r.status_code == 200 and r.json()["plan"] == "pro"
    with session_scope() as db:
        assert db.get(Tenant, uuid.UUID(tid)).plan == "pro"
    bad_payload, bad_sig = _signed(_sub_event("customer.subscription.deleted", tid), secret="wrong")
    assert _hook(client, bad_payload, bad_sig).status_code == 400
    old_payload, old_sig = _signed(_sub_event("customer.subscription.deleted", tid), ts=int(time.time()) - 3600)
    assert _hook(client, old_payload, old_sig).status_code == 400
    with session_scope() as db:
        assert db.get(Tenant, uuid.UUID(tid)).plan == "pro"
    payload, sig = _signed(_sub_event("customer.subscription.deleted", tid))
    assert _hook(client, payload, sig).json()["plan"] == "free"
    unknown, usig = _signed(_sub_event("customer.subscription.created", str(uuid.uuid4())))
    assert _hook(client, unknown, usig).json()["applied"] is False


def test_billing_unconfigured_returns_503(client, make_tenant):
    _, h = make_tenant("nobill")
    assert client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=h).status_code == 503
