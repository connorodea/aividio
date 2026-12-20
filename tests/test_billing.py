import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

import httpx
import pytest

from video_studio.billing import (
    PLAN_LOOKUP_KEYS,
    BillingError,
    StripeClient,
    plan_change_from_event,
    verify_webhook,
)

SECRET = "whsec_test"


def sign(payload: bytes, secret: str = SECRET, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256)
    return f"t={ts},v1={mac.hexdigest()}"


def test_verify_webhook_valid():
    payload = json.dumps({"type": "ping"}).encode()
    assert verify_webhook(payload, sign(payload), SECRET) == {"type": "ping"}


def test_verify_webhook_wrong_secret():
    payload = b'{"a": 1}'
    with pytest.raises(BillingError) as exc:
        verify_webhook(payload, sign(payload, "whsec_other"), SECRET)
    assert exc.value.status == 400


def test_verify_webhook_tampered_payload():
    payload = b'{"a": 1}'
    header = sign(payload)
    with pytest.raises(BillingError):
        verify_webhook(b'{"a": 2}', header, SECRET)


def test_verify_webhook_expired_timestamp():
    payload = b'{"a": 1}'
    header = sign(payload, ts=int(time.time()) - 400)
    with pytest.raises(BillingError):
        verify_webhook(payload, header, SECRET, tolerance_s=300)


def test_verify_webhook_multiple_v1_one_valid():
    payload = b'{"a": 1}'
    header = sign(payload) + ",v1=" + "0" * 64
    assert verify_webhook(payload, header, SECRET) == {"a": 1}


def test_verify_webhook_malformed_header():
    with pytest.raises(BillingError):
        verify_webhook(b"{}", "not a header", SECRET)


def test_verify_webhook_non_ascii_signature_raises_400_billing_error():
    payload = b'{"type": "ping"}'
    ts = int(time.time())
    with pytest.raises(BillingError) as exc:
        verify_webhook(payload, f"t={ts},v1=\u00ff" + "a" * 63, SECRET)
    assert exc.value.status == 400


def test_verify_webhook_huge_timestamp_raises_400_billing_error():
    payload = b'{"type": "ping"}'
    with pytest.raises(BillingError) as exc:
        verify_webhook(payload, f"t={'9' * 400},v1={'a' * 64}", SECRET)
    assert exc.value.status == 400


def _sub_event(event_type: str, status: str, lookup_key: str = "vs_pro_monthly", **extra):
    return {
        "type": event_type,
        "data": {
            "object": {
                "status": status,
                "metadata": {"tenant_id": "t1"},
                "items": {"data": [{"price": {"lookup_key": lookup_key}}]},
                **extra,
            }
        },
    }


def test_plan_change_active_pro():
    assert plan_change_from_event(_sub_event("customer.subscription.updated", "active")) == ("t1", "pro")


def test_plan_change_trialing():
    event = _sub_event("customer.subscription.created", "trialing", lookup_key="vs_business_monthly")
    assert plan_change_from_event(event) == ("t1", "business")


@pytest.mark.parametrize("status", ["canceled", "unpaid", "incomplete_expired"])
def test_plan_change_terminal_statuses(status):
    assert plan_change_from_event(_sub_event("customer.subscription.updated", status)) == ("t1", "free")


def test_plan_change_past_due_keeps_plan():
    assert plan_change_from_event(_sub_event("customer.subscription.updated", "past_due")) is None


def test_plan_change_deleted_event():
    event = {
        "type": "customer.subscription.deleted",
        "data": {"object": {"metadata": {"tenant_id": "t1"}}},
    }
    assert plan_change_from_event(event) == ("t1", "free")


def test_plan_change_unknown_event_type():
    assert plan_change_from_event({"type": "invoice.paid", "data": {"object": {}}}) is None


def test_plan_change_unknown_lookup_key():
    assert plan_change_from_event(_sub_event("customer.subscription.updated", "active", lookup_key="nope")) is None


def test_plan_lookup_keys_values():
    assert set(PLAN_LOOKUP_KEYS.values()) == {"creator", "pro", "business", "self_hosted"}


def make_client(handler):
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport)
    return StripeClient("sk_test_x", client=http), http


def test_request_form_encoding_and_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["content"] = request.content.decode()
        return httpx.Response(200, json={"id": "cus_1"})

    client, _ = make_client(handler)
    cid = client.create_customer("tenant9", "Acme", "idem-1")
    assert cid == "cus_1"
    assert captured["headers"]["authorization"] == "Bearer sk_test_x"
    assert captured["headers"]["stripe-version"] == "2024-06-20"
    assert captured["headers"]["idempotency-key"] == "idem-1"
    assert captured["content"] == "metadata%5Btenant_id%5D=tenant9&name=Acme"
    body = dict(parse_qsl(captured["content"]))
    assert body["metadata[tenant_id]"] == "tenant9"


def test_checkout_session_nested_encoding():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content"] = request.content.decode()
        return httpx.Response(200, json={"url": "https://checkout.example/s1"})

    client, _ = make_client(handler)
    url = client.create_checkout_session("cus_1", "price_1", "https://s", "https://c", "tenant9", "idem-2")
    assert url == "https://checkout.example/s1"
    assert captured["url"].endswith("/checkout/sessions")
    assert "line_items%5B0%5D%5Bprice%5D=price_1" in captured["content"]
    assert "subscription_data%5Bmetadata%5D%5Btenant_id%5D=tenant9" in captured["content"]
    assert "client_reference_id=tenant9" in captured["content"]


def test_portal_session():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/billing_portal/sessions"
        assert "customer=cus_1" in request.content.decode()
        return httpx.Response(200, json={"url": "https://portal.example/p1"})

    client, _ = make_client(handler)
    assert client.create_portal_session("cus_1", "https://ret") == "https://portal.example/p1"


def test_price_for_lookup_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "lookup_keys%5B%5D=vs_pro_monthly" in str(request.url)
        assert "active=true" in str(request.url)
        return httpx.Response(200, json={"data": [{"id": "price_9"}]})

    client, _ = make_client(handler)
    assert client.price_for_lookup_key("vs_pro_monthly") == "price_9"


def test_price_for_lookup_key_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    client, _ = make_client(handler)
    with pytest.raises(BillingError) as exc:
        client.price_for_lookup_key("vs_pro_monthly")
    assert exc.value.status == 500


def test_stripe_4xx_maps_to_502():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Invalid price."}})

    client, _ = make_client(handler)
    with pytest.raises(BillingError) as exc:
        client.create_customer("t", "n", "idem")
    assert exc.value.status == 502
    assert "Invalid price." in str(exc.value)


def test_stripe_5xx_maps_to_503():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={})

    client, _ = make_client(handler)
    with pytest.raises(BillingError) as exc:
        client.create_customer("t", "n", "idem")
    assert exc.value.status == 503


def test_transport_error_maps_to_503():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client, _ = make_client(handler)
    with pytest.raises(BillingError) as exc:
        client.create_customer("t", "n", "idem")
    assert exc.value.status == 503
