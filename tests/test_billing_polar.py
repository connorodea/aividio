"""Unit, security, migration, and API integration tests for Polar billing and passwordless funnel."""

from __future__ import annotations

import base64
import json
import time
import uuid
from importlib import import_module

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, create_engine, event, inspect, select

from video_studio.billing import (
    POLAR_PRODUCTION_BASE,
    POLAR_SANDBOX_BASE,
    BillingError,
    PolarClient,
    clear_polar_product_cache,
    format_polar_price,
    get_cached_polar_product,
    parse_polar_product_ids,
    polar_api_base,
    sign_polar_webhook,
    verify_polar_webhook,
)
from video_studio.config import Settings, get_settings
from video_studio.db import BillingWebhookEvent, Tenant, User, session_scope

POLAR_SECRET_RAW = "polar_whs_test_secret_1234567890"
POLAR_SECRET_WHSEC = "whsec_" + base64.b64encode(b"standard-webhook-secret-bytes-32").decode("ascii")


def _polar_headers(payload: bytes, *, secret: str = POLAR_SECRET_RAW, wid: str | None = None, ts: int | None = None):
    webhook_id = wid or f"msg_{uuid.uuid4().hex[:12]}"
    timestamp = int(time.time()) if ts is None else ts
    sig = sign_polar_webhook(payload, webhook_id, timestamp, secret)
    return {
        "Content-Type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sig,
    }


def test_polar_config_defaults_and_aliases(monkeypatch):
    for key in (
        "VS_PAYMENTS_PROVIDER",
        "VS_POLAR_ENV",
        "POLAR_ENV",
        "VS_POLAR_ACCESS_TOKEN",
        "POLAR_ACCESS_TOKEN",
        "VS_POLAR_WEBHOOK_SECRET",
        "POLAR_WEBHOOK_SECRET",
        "VS_POLAR_PRODUCT_IDS",
        "POLAR_PRODUCT_IDS",
        "VS_STRIPE_SECRET_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    s = Settings(_env_file=None)
    assert s.payments_provider == "polar"
    assert s.polar_env == "sandbox"
    assert polar_api_base(s.polar_env) == POLAR_SANDBOX_BASE
    assert polar_api_base("production") == POLAR_PRODUCTION_BASE

    # Unprefixed POLAR_* aliases work as documented.
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", "polar_oat_sandbox_tok")
    monkeypatch.setenv("POLAR_WEBHOOK_SECRET", POLAR_SECRET_RAW)
    monkeypatch.setenv("POLAR_PRODUCT_IDS", '{"pro":"prod_pro_1","business":"prod_biz_1"}')
    monkeypatch.setenv("POLAR_ENV", "sandbox")
    s2 = Settings(_env_file=None)
    assert s2.polar_access_token == "polar_oat_sandbox_tok"
    assert s2.polar_webhook_secret == POLAR_SECRET_RAW
    assert parse_polar_product_ids(s2.polar_product_ids) == {"pro": "prod_pro_1", "business": "prod_biz_1"}


def test_polar_production_env_refused_outside_vs_env_production(monkeypatch):
    monkeypatch.setenv("VS_ENV", "development")
    monkeypatch.setenv("POLAR_ENV", "production")
    with pytest.raises(ValueError, match="VS_POLAR_ENV=production is not allowed"):
        Settings(_env_file=None)


def test_parse_polar_product_ids_formats():
    assert parse_polar_product_ids('{"pro": "p1", "business": "p2"}') == {"pro": "p1", "business": "p2"}
    assert parse_polar_product_ids("pro=p1, business=p2") == {"pro": "p1", "business": "p2"}
    assert parse_polar_product_ids("prod_single_only") == {"pro": "prod_single_only"}
    assert parse_polar_product_ids("") == {}
    assert parse_polar_product_ids("{not-json") == {}


def test_format_polar_price():
    assert format_polar_price(
        {"prices": [{"price_amount": 2900, "price_currency": "usd", "recurring_interval": "month"}]}
    ) == ("$29", "month")
    assert format_polar_price(
        {"prices": [{"price_amount": 2950, "price_currency": "usd", "recurring_interval": None}]}
    ) == ("$29.50", "one_time")
    assert format_polar_price(
        {"prices": [{"price_amount": 4900, "price_currency": "eur", "recurring_interval": "year"}]}
    ) == ("€49", "year")
    assert format_polar_price({"prices": [{"amount_type": "free"}]}) == ("$0", "one_time")


def test_verify_polar_webhook_valid_and_negative_cases():
    payload = json.dumps({"type": "order.paid", "data": {"id": "ord_1"}}).encode()
    ts = int(time.time())
    wid = "msg_valid_1"

    # Raw Polar secret
    sig_raw = sign_polar_webhook(payload, wid, ts, POLAR_SECRET_RAW)
    assert verify_polar_webhook(payload, wid, str(ts), sig_raw, POLAR_SECRET_RAW) == {
        "type": "order.paid",
        "data": {"id": "ord_1"},
    }

    # Standard Webhooks whsec_<base64> secret with multiple signatures
    sig_whsec = sign_polar_webhook(payload, wid, ts, POLAR_SECRET_WHSEC)
    multi = f"v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA= {sig_whsec}"
    assert verify_polar_webhook(payload, wid, str(ts), multi, POLAR_SECRET_WHSEC)["type"] == "order.paid"

    # Bad signature -> 401
    with pytest.raises(BillingError) as exc:
        verify_polar_webhook(payload, wid, str(ts), "v1,bad==", POLAR_SECRET_RAW)
    assert exc.value.status == 401

    # Missing headers -> 401
    with pytest.raises(BillingError) as exc:
        verify_polar_webhook(payload, "", str(ts), sig_raw, POLAR_SECRET_RAW)
    assert exc.value.status == 401

    # Expired timestamp -> 401
    old_ts = ts - 600
    old_sig = sign_polar_webhook(payload, wid, old_ts, POLAR_SECRET_RAW)
    with pytest.raises(BillingError) as exc:
        verify_polar_webhook(payload, wid, str(old_ts), old_sig, POLAR_SECRET_RAW, tolerance_s=300)
    assert exc.value.status == 401

    # Tampered payload -> 401
    with pytest.raises(BillingError) as exc:
        verify_polar_webhook(b'{"type":"tampered"}', wid, str(ts), sig_raw, POLAR_SECRET_RAW)
    assert exc.value.status == 401


def test_polar_client_and_product_price_caching():
    clear_polar_product_cache()
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/products/prod_pro":
            return httpx.Response(
                200,
                json={
                    "id": "prod_pro",
                    "name": "AIVIDIO Pro",
                    "description": "Unlimited short-form momentum",
                    "prices": [{"price_amount": 3900, "price_currency": "usd", "recurring_interval": "month"}],
                },
            )
        if req.url.path == "/v1/checkouts/":
            body = json.loads(req.content)
            assert body["products"] == ["prod_pro"]
            return httpx.Response(201, json={"id": "chk_1", "url": "https://sandbox.polar.sh/checkout/chk_1"})
        if req.url.path == "/v1/customer-sessions/":
            return httpx.Response(201, json={"customer_portal_url": "https://sandbox.polar.sh/portal/sess_1"})
        if req.url.path == "/v1/checkouts/chk_missing":
            return httpx.Response(404, json={"detail": "Not found"})
        return httpx.Response(500, json={})

    polar = PolarClient("polar_oat_test", httpx.Client(transport=httpx.MockTransport(handler)), base=POLAR_SANDBOX_BASE)
    s = Settings(_env_file=None, polar_access_token="polar_oat_test", polar_product_ids="pro=prod_pro")

    p1 = get_cached_polar_product("prod_pro", s, client=polar, ttl_s=300, now=1000.0)
    p2 = get_cached_polar_product("prod_pro", s, client=polar, ttl_s=300, now=1050.0)
    assert p1 == p2
    assert calls.count(("GET", "/v1/products/prod_pro")) == 1

    # Expired TTL refreshes cache
    get_cached_polar_product("prod_pro", s, client=polar, ttl_s=300, now=1400.0)
    assert calls.count(("GET", "/v1/products/prod_pro")) == 2

    chk = polar.create_checkout("prod_pro", "http://testserver/welcome?checkout_id={CHECKOUT_ID}")
    assert chk["url"] == "https://sandbox.polar.sh/checkout/chk_1"
    assert polar.create_customer_portal_session("pcus_1") == "https://sandbox.polar.sh/portal/sess_1"

    with pytest.raises(BillingError) as exc:
        polar.get_checkout("chk_missing")
    assert exc.value.status == 404
    clear_polar_product_cache()


def test_polar_funnel_migration_upgrade_and_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'polar-funnel-mig.sqlite'}")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        meta = MetaData()
        Table(
            "tenants",
            meta,
            Column("id", Uuid(), primary_key=True),
            Column("name", String(200), nullable=False),
            Column("plan", String(32), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
        )
        meta.create_all(engine)

        migration = import_module("migrations.versions.polar_funnel_01")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        insp = inspect(engine)
        cols = {c["name"] for c in insp.get_columns("tenants")}
        assert {"polar_customer_id", "polar_subscription_id"} <= cols
        assert insp.has_table("billing_webhook_events")
        assert insp.has_table("polar_subscriptions")

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()

        insp2 = inspect(engine)
        cols2 = {c["name"] for c in insp2.get_columns("tenants")}
        assert "polar_customer_id" not in cols2
        assert "polar_subscription_id" not in cols2
        assert not insp2.has_table("billing_webhook_events")
        assert not insp2.has_table("polar_subscriptions")
    finally:
        engine.dispose()


@pytest.fixture
def polar_env(monkeypatch):
    """Configure Polar sandbox mode with mocked Polar REST API responses."""
    clear_polar_product_cache()
    monkeypatch.setenv("VS_PAYMENTS_PROVIDER", "polar")
    monkeypatch.setenv("VS_POLAR_ENV", "sandbox")
    monkeypatch.setenv("VS_POLAR_ACCESS_TOKEN", "polar_oat_sandbox_mock")
    monkeypatch.setenv("VS_POLAR_WEBHOOK_SECRET", POLAR_SECRET_RAW)
    monkeypatch.setenv("VS_POLAR_PRODUCT_IDS", '{"pro":"prod_pro_sbx","business":"prod_biz_sbx"}')
    get_settings.cache_clear()

    state: dict = {
        "calls": [],
        "checkouts": {},
        "emails": [],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        body_json = json.loads(req.content) if req.content else None
        state["calls"].append((req.method, req.url.path, body_json))
        if req.method == "GET" and req.url.path == "/v1/products/prod_pro_sbx":
            return httpx.Response(
                200,
                json={
                    "id": "prod_pro_sbx",
                    "name": "AIVIDIO Pro",
                    "description": "For solo creators shipping daily shorts",
                    "prices": [{"price_amount": 2900, "price_currency": "usd", "recurring_interval": "month"}],
                },
            )
        if req.method == "GET" and req.url.path == "/v1/products/prod_biz_sbx":
            return httpx.Response(
                200,
                json={
                    "id": "prod_biz_sbx",
                    "name": "AIVIDIO Studio",
                    "description": "For agencies and high-volume automation",
                    "prices": [{"price_amount": 9900, "price_currency": "usd", "recurring_interval": "month"}],
                },
            )
        if req.method == "POST" and req.url.path == "/v1/checkouts/":
            cid = f"chk_{uuid.uuid4().hex[:10]}"
            state["checkouts"][cid] = {
                "id": cid,
                "url": f"https://sandbox.polar.sh/checkout/{cid}",
                "status": "succeeded",
                "product_id": body_json["products"][0],
                "customer_id": f"pcus_{uuid.uuid4().hex[:10]}",
                "customer_email": body_json.get("customer_email") or "buyer@example.com",
                "customer_name": "Polar Buyer",
                "metadata": body_json.get("metadata") or {},
                "external_customer_id": body_json.get("external_customer_id"),
            }
            return httpx.Response(201, json=state["checkouts"][cid])
        if req.method == "GET" and req.url.path.startswith("/v1/checkouts/"):
            cid = req.url.path.rsplit("/", 1)[-1]
            if cid in state["checkouts"]:
                return httpx.Response(200, json=state["checkouts"][cid])
            return httpx.Response(404, json={"detail": "Not found"})
        if req.method == "POST" and req.url.path == "/v1/customer-sessions/":
            return httpx.Response(
                201, json={"customer_portal_url": f"https://sandbox.polar.sh/portal/{body_json['customer_id']}"}
            )
        return httpx.Response(404, json={"detail": "unexpected path"})

    polar_client = PolarClient(
        "polar_oat_sandbox_mock",
        httpx.Client(transport=httpx.MockTransport(handler)),
        base=POLAR_SANDBOX_BASE,
    )
    monkeypatch.setattr("video_studio.api._polar", lambda: polar_client)

    def capture_email(settings, *, kind: str, to_email: str, link: str, user_id=None) -> str:
        state["emails"].append({"kind": kind, "to": to_email, "link": link, "user_id": str(user_id)})
        return "captured"

    monkeypatch.setattr("video_studio.auth_api.deliver_auth_email", capture_email)
    yield state
    clear_polar_product_cache()
    get_settings.cache_clear()


@pytest.mark.db
def test_polar_plans_live_cached_price_and_public_checkout(client, polar_env):
    r1 = client.get("/v1/billing/plans")
    assert r1.status_code == 200
    plans = {p["id"]: p for p in r1.json()}
    assert plans["pro"]["provider"] == "polar"
    assert plans["pro"]["price_display"] == "$29"
    assert plans["pro"]["checkout_enabled"] is True
    assert plans["business"]["price_display"] == "$99"

    # Cached on second call
    r2 = client.get("/v1/billing/plans")
    assert r2.status_code == 200
    assert sum(1 for m, p, _ in polar_env["calls"] if m == "GET" and p == "/v1/products/prod_pro_sbx") == 1

    # Public checkout creates Polar hosted session pointing to /welcome?checkout_id={CHECKOUT_ID}
    chk = client.post("/v1/billing/public-checkout", json={"plan": "pro"})
    assert chk.status_code == 200
    data = chk.json()
    assert data["provider"] == "polar"
    assert data["url"].startswith("https://sandbox.polar.sh/checkout/")
    checkout_call = next(b for m, p, b in polar_env["calls"] if m == "POST" and p == "/v1/checkouts/")
    assert checkout_call["success_url"].endswith("/welcome?checkout_id={CHECKOUT_ID}")
    assert checkout_call["products"] == ["prod_pro_sbx"]


@pytest.mark.db
def test_polar_webhook_order_paid_subscription_refund_and_negatives(client, make_tenant, polar_env):
    tid, headers = make_tenant("polar-tenant", plan="free")

    # 1. Negative: bad signature -> 401
    bad_payload = json.dumps({"type": "order.paid", "data": {"metadata": {"tenant_id": tid}}}).encode()
    r_bad = client.post(
        "/v1/billing/polar/webhook",
        content=bad_payload,
        headers={
            "Content-Type": "application/json",
            "webhook-id": "msg_bad_sig",
            "webhook-timestamp": str(int(time.time())),
            "webhook-signature": "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        },
    )
    assert r_bad.status_code == 401

    # 2. Negative: unknown tenant -> 404
    missing_tid = str(uuid.uuid4())
    unknown_payload = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "customer_id": "pcus_other",
                "product_id": "prod_pro_sbx",
                "metadata": {"tenant_id": missing_tid},
            },
        }
    ).encode()
    r_unknown = client.post(
        "/v1/billing/polar/webhook", content=unknown_payload, headers=_polar_headers(unknown_payload)
    )
    assert r_unknown.status_code == 404

    # 3. Valid order.paid upgrades tenant, stores polar_customer_id, enables portal
    paid_payload = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "id": "ord_100",
                "customer_id": "pcus_owned_1",
                "customer_email": "owner-polar@example.com",
                "product_id": "prod_pro_sbx",
                "subscription_id": "psub_100",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    wid = "msg_order_paid_100"
    r_paid = client.post(
        "/v1/billing/polar/webhook", content=paid_payload, headers=_polar_headers(paid_payload, wid=wid)
    )
    assert r_paid.status_code == 200
    assert r_paid.json() == {"received": True, "applied": True, "status": "active", "plan": "pro"}

    with session_scope() as db:
        t = db.get(Tenant, uuid.UUID(tid))
        assert t.plan == "pro"
        assert t.billing_status == "active"
        assert t.polar_customer_id == "pcus_owned_1"
        assert db.get(BillingWebhookEvent, ("polar", wid)) is not None

    # 4. Negative: replay with same webhook-id is ignored
    r_replay = client.post(
        "/v1/billing/polar/webhook", content=paid_payload, headers=_polar_headers(paid_payload, wid=wid)
    )
    assert r_replay.status_code == 200
    assert r_replay.json() == {"received": True, "applied": False, "replayed": True}

    # 5. Negative: another Polar customer trying to mutate this tenant -> 404
    hijack_payload = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "customer_id": "pcus_attacker",
                "product_id": "prod_biz_sbx",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    r_hijack = client.post("/v1/billing/polar/webhook", content=hijack_payload, headers=_polar_headers(hijack_payload))
    assert r_hijack.status_code == 404

    # 6. Portal works with polar_customer_id
    r_portal = client.post("/v1/billing/portal", headers=headers)
    assert r_portal.status_code == 200
    assert r_portal.json()["url"] == "https://sandbox.polar.sh/portal/pcus_owned_1"

    # 7. subscription.updated upgrades to business
    sub_up = json.dumps(
        {
            "type": "subscription.updated",
            "timestamp": int(time.time()) + 5,
            "data": {
                "id": "psub_100",
                "status": "active",
                "customer_id": "pcus_owned_1",
                "product_id": "prod_biz_sbx",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    r_up = client.post("/v1/billing/polar/webhook", content=sub_up, headers=_polar_headers(sub_up))
    assert r_up.status_code == 200 and r_up.json()["plan"] == "business"

    # 8. subscription.revoked cancels and downgrades to free
    sub_rev = json.dumps(
        {
            "type": "subscription.revoked",
            "timestamp": int(time.time()) + 10,
            "data": {
                "id": "psub_100",
                "status": "revoked",
                "customer_id": "pcus_owned_1",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    r_rev = client.post("/v1/billing/polar/webhook", content=sub_rev, headers=_polar_headers(sub_rev))
    assert r_rev.status_code == 200
    assert r_rev.json() == {"received": True, "applied": True, "status": "cancelled", "plan": "free"}

    # 9. Re-activate then refund revokes entitlement
    repay = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "customer_id": "pcus_owned_1",
                "product_id": "prod_pro_sbx",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    assert client.post("/v1/billing/polar/webhook", content=repay, headers=_polar_headers(repay)).status_code == 200
    refund = json.dumps(
        {
            "type": "order.refunded",
            "data": {
                "customer_id": "pcus_owned_1",
                "total_amount": 2900,
                "refunded_amount": 2900,
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    r_ref = client.post("/v1/billing/polar/webhook", content=refund, headers=_polar_headers(refund))
    assert r_ref.status_code == 200
    assert r_ref.json() == {"received": True, "applied": True, "status": "cancelled", "plan": "free"}


@pytest.mark.db
def test_passwordless_welcome_exchange_and_magic_link_return_login(client, make_tenant, polar_env):
    # Start a public checkout (no account beforehand)
    chk = client.post(
        "/v1/billing/public-checkout",
        json={"plan": "pro", "customer_email": "creator@aividio.com"},
    )
    assert chk.status_code == 200
    checkout_id = chk.json()["checkout_id"]

    # Exchange checkout_id at /welcome -> sets vs_session cookie + queues magic sign-in link
    ex = client.post("/v1/auth/welcome/exchange", json={"checkout_id": checkout_id})
    assert ex.status_code == 200
    body = ex.json()
    assert body["ok"] is True
    assert body["active"] is True
    assert body["plan"] == "pro"
    assert body["email"] == "creator@aividio.com"
    assert body["magic_link_sent"] is True
    assert "vs_session" in ex.cookies

    # Session cookie grants immediate access to /v1/auth/me and /v1/billing/status
    me = client.get("/v1/auth/me", cookies={"vs_session": ex.cookies["vs_session"]})
    assert me.status_code == 200 and me.json()["active"] is True

    # Verify magic link was queued and passwordless user cannot log in with a password
    assert len(polar_env["emails"]) == 1
    assert polar_env["emails"][0]["kind"] == "magic_login"
    assert "/auth/magic?token=" in polar_env["emails"][0]["link"]
    with session_scope() as db:
        u = db.execute(select(User).where(User.email == "creator@aividio.com")).scalar_one()
        assert u.password_hash == "!passwordless"
    bad_pw = client.post("/v1/auth/login", json={"email": "creator@aividio.com", "password": "!passwordless"})
    assert bad_pw.status_code == 401

    # Cross-tenant negative test: exchanging a checkout owned by another tenant returns 404
    other_tid, _ = make_tenant("other-tenant", plan="free")
    polar_env["checkouts"]["chk_other_tenant"] = {
        "id": "chk_other_tenant",
        "status": "succeeded",
        "product_id": "prod_pro_sbx",
        "customer_id": "pcus_other_t",
        "customer_email": "other@aividio.com",
        "metadata": {"tenant_id": other_tid},
    }
    r_cross = client.post(
        "/v1/auth/welcome/exchange",
        json={"checkout_id": "chk_other_tenant"},
        cookies={"vs_session": ex.cookies["vs_session"]},
    )
    assert r_cross.status_code == 404

    # Returning user requests a fresh magic link (anti-enumeration 202 for unknown email too)
    req_unknown = client.post("/v1/auth/magic-link/request", json={"email": "nobody@aividio.com"})
    req_known = client.post("/v1/auth/magic-link/request", json={"email": "creator@aividio.com"})
    assert req_unknown.status_code == req_known.status_code == 202
    assert req_unknown.json() == req_known.json()

    magic_token = polar_env["emails"][-1]["link"].split("token=", 1)[1]
    verify_ok = client.post("/v1/auth/magic-link/verify", json={"token": magic_token})
    assert verify_ok.status_code == 200
    assert verify_ok.json()["email"] == "creator@aividio.com"
    assert "vs_session" in verify_ok.cookies

    # Single-use token replay rejected
    verify_replay = client.post("/v1/auth/magic-link/verify", json={"token": magic_token})
    assert verify_replay.status_code == 400


def test_polar_client_sends_real_user_agent():
    seen_ua: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent", ""))
        return httpx.Response(200, json={"id": "prod_1", "prices": []})

    client = PolarClient("polar_tok", client=httpx.Client(transport=httpx.MockTransport(handler)))
    client.get_product("prod_1")
    assert seen_ua and "aividio-video-studio" in seen_ua[0]
    assert "python-urllib" not in seen_ua[0].lower()
