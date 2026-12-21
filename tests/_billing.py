"""Stripe webhook test helpers shared by the billing test modules."""

import hashlib
import hmac
import json
import time
import uuid

SECRET = "whsec_test_secret"


def hook(client, payload: bytes, sig: str):
    return client.post("/v1/billing/webhook", content=payload, headers={"Stripe-Signature": sig})


def signed(event: dict, secret: str = SECRET, ts: int | None = None) -> tuple[bytes, str]:
    payload = json.dumps(event).encode()
    t = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, f"t={t},v1={sig}"


def customer_for(tenant_id: str) -> str:
    """The Stripe customer a test tenant is bound to. Unique per tenant, like the real unique column."""
    return "cus_" + tenant_id.replace("-", "")


def bind_customer(tenant_id: str) -> None:
    """Bind a test tenant to its Stripe customer, as a completed checkout does in production."""
    from video_studio.db import Tenant, session_scope

    with session_scope() as db:
        db.get(Tenant, uuid.UUID(tenant_id)).stripe_customer_id = customer_for(tenant_id)


def sub_event(
    kind: str,
    tenant_id: str,
    status: str = "active",
    lookup: str = "vs_pro_monthly",
    *,
    sub_id: str | None = None,
    created: int | None = None,
    customer: str | None = None,
) -> dict:
    now = int(time.time())
    subscription: dict = {
        "object": "subscription",
        "status": status,
        "customer": customer or customer_for(tenant_id),
        "created": created if created is not None else now - 100,
        "metadata": {"tenant_id": tenant_id},
        "items": {"data": [{"price": {"lookup_key": lookup}}]},
    }
    if sub_id is not None:
        subscription["id"] = sub_id
    return {
        "id": f"evt_{uuid.uuid4().hex[:8]}",
        "created": now,
        "livemode": False,
        "type": kind,
        "data": {"object": subscription},
    }
