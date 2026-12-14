"""End-to-end backend and security regression tests for self-serve auth, paywall, and Stripe webhooks."""

import base64
import hashlib
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from tests._billing import hook as _hook
from tests._billing import signed as _signed
from tests._billing import sub_event as _sub_event
from video_studio import api as api_mod
from video_studio import auth as auth_mod
from video_studio import auth_api as auth_api_mod
from video_studio.auth import SESSION_COOKIE_NAME, deliver_auth_email, hash_password, verify_password
from video_studio.config import get_settings
from video_studio.db import Tenant, session_scope
from video_studio.ratelimit import AUTH_LIMITS, Limit, MemoryRateLimiter

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _fresh_rate_limiter(monkeypatch):
    """Give each test a clean in-memory rate limiter so buckets never bleed across tests."""
    monkeypatch.setattr(api_mod, "_LIMITER", MemoryRateLimiter())


@pytest.fixture
def captured_emails(monkeypatch):
    """Capture transactional auth emails without exposing tokens in logs."""
    sent: list[dict] = []
    real_deliver = deliver_auth_email

    def _capture(settings, *, kind: str, to_email: str, link: str, user_id=None) -> str:
        sent.append({"kind": kind, "to_email": to_email, "link": link, "user_id": str(user_id)})
        return real_deliver(settings, kind=kind, to_email=to_email, link=link, user_id=user_id)

    monkeypatch.setattr(auth_api_mod, "deliver_auth_email", _capture)
    return sent


def _unique_email(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"


def _same_origin_headers() -> dict[str, str]:
    return {"Origin": get_settings().web_origin}


def _checkout_completed_event(
    tenant_id: str,
    customer: str,
    *,
    plan: str = "pro",
    subscription: str | None = "sub_chk_1",
    created: int | None = None,
    livemode: bool = False,
    event_id: str | None = None,
) -> dict:
    obj: dict = {
        "id": f"cs_test_{uuid.uuid4().hex[:8]}",
        "object": "checkout.session",
        "mode": "subscription",
        "payment_status": "paid",
        "client_reference_id": tenant_id,
        "customer": customer,
        "metadata": {"tenant_id": tenant_id, "plan": plan},
    }
    if subscription is not None:
        obj["subscription"] = subscription
    return {
        "id": event_id or f"evt_{uuid.uuid4().hex[:8]}",
        "created": created if created is not None else int(time.time()),
        "livemode": livemode,
        "type": "checkout.session.completed",
        "data": {"object": obj},
    }


def _invoice_failed_event(
    tenant_id: str,
    customer: str,
    *,
    subscription: str | None = None,
    livemode: bool = False,
    event_id: str | None = None,
) -> dict:
    obj: dict = {
        "id": f"in_test_{uuid.uuid4().hex[:8]}",
        "object": "invoice",
        "customer": customer,
        "subscription_details": {"metadata": {"tenant_id": tenant_id}},
    }
    if subscription is not None:
        obj["subscription"] = subscription
    return {
        "id": event_id or f"evt_{uuid.uuid4().hex[:8]}",
        "created": int(time.time()),
        "livemode": livemode,
        "type": "invoice.payment_failed",
        "data": {"object": obj},
    }


def test_signup_is_non_enumerable_creates_pending_payment_tenant_and_verifies_once(client, captured_emails, caplog):
    email = _unique_email("signup")
    with caplog.at_level(logging.INFO, logger="video_studio.auth"):
        r = client.post(
            "/v1/auth/signup",
            json={"email": email, "password": "correct-horse-battery", "name": "Studio One", "mint_api_key": True},
        )
    assert r.status_code == 202
    data = r.json()
    assert data["ok"] is True
    assert data["email"] == email
    assert data["billing_status"] == "pending_payment"
    assert data["status"] == "pending_payment"
    assert data["active"] is False
    assert data["pricing_url"].endswith("/pricing")
    assert "api_key" not in data
    assert "user_id" not in data
    assert SESSION_COOKIE_NAME not in r.cookies

    # Verification token was sent via email helper, never written to logs.
    assert len(captured_emails) == 1
    assert captured_emails[0]["kind"] == "verify_email"
    match = re.search(r"verify-email\?token=([A-Za-z0-9_-]+)", captured_emails[0]["link"])
    assert match
    token = match.group(1)
    assert token not in caplog.text
    assert email not in caplog.text

    vr = client.post("/v1/auth/verify-email", json={"token": token})
    assert vr.status_code == 200 and vr.json() == {"verified": True, "email": email}
    # Reusing token fails.
    assert client.post("/v1/auth/verify-email", json={"token": token}).status_code == 400

    # Duplicate signup returns identical 202 shape and notifies existing address instead of returning 409.
    dup = client.post("/v1/auth/signup", json={"email": email.upper(), "password": "another-password-1"})
    assert dup.status_code == 202
    assert dup.json() == data
    assert SESSION_COOKIE_NAME not in dup.cookies
    assert len(captured_emails) == 2
    assert captured_emails[1]["kind"] == "existing_account"
    assert captured_emails[1]["to_email"] == email

    # Original password still works; attacker's duplicate-signup password does not.
    assert client.post("/v1/auth/login", json={"email": email, "password": "another-password-1"}).status_code == 401
    login_ok = client.post("/v1/auth/login", json={"email": email, "password": "correct-horse-battery"})
    assert login_ok.status_code == 200 and login_ok.json()["name"] == "Studio One"


def test_login_logout_and_password_reset_flow(client, captured_emails, caplog):
    email = _unique_email("login")
    r = client.post("/v1/auth/signup", json={"email": email, "password": "initial-password-1"})
    assert r.status_code == 202

    # Wrong password -> 401
    bad = client.post("/v1/auth/login", json={"email": email, "password": "wrong-password"})
    assert bad.status_code == 401

    # Login mints API key and sets session cookie
    ok = client.post("/v1/auth/login", json={"email": email, "password": "initial-password-1", "mint_api_key": True})
    assert ok.status_code == 200
    body = ok.json()
    assert body["api_key"].startswith("vs_")
    assert body["billing_status"] == "pending_payment"
    session_cookie = ok.cookies.get(SESSION_COOKIE_NAME)
    assert session_cookie

    # Cookie authenticates /v1/auth/me
    me = client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: session_cookie})
    assert me.status_code == 200 and me.json()["email"] == email and me.json()["auth_method"] == "session"

    # Logout with same-origin header revokes session
    lo = client.post(
        "/v1/auth/logout",
        cookies={SESSION_COOKIE_NAME: session_cookie},
        headers=_same_origin_headers(),
    )
    assert lo.status_code == 200
    assert client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: session_cookie}).status_code == 401

    # Log in again so we have a live session that password reset must revoke
    ok2 = client.post("/v1/auth/login", json={"email": email, "password": "initial-password-1"})
    sess2 = ok2.cookies.get(SESSION_COOKIE_NAME)
    assert sess2

    # Unknown email reset returns generic 200 and sends no email
    before = len(captured_emails)
    assert client.post("/v1/auth/password-reset/request", json={"email": "nobody@example.com"}).status_code == 200
    assert len(captured_emails) == before

    # Known email sends reset link without logging token or email
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="video_studio.auth"):
        rr = client.post("/v1/auth/password-reset/request", json={"email": email})
    assert rr.status_code == 200
    reset_mail = captured_emails[-1]
    assert reset_mail["kind"] == "password_reset"
    match = re.search(r"reset-password\?token=([A-Za-z0-9_-]+)", reset_mail["link"])
    assert match
    reset_token = match.group(1)
    assert reset_token not in caplog.text
    assert email not in caplog.text

    rc = client.post(
        "/v1/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": "new-secure-password-2"},
    )
    assert rc.status_code == 200 and rc.json() == {"ok": True}
    # Existing session was revoked by password reset
    assert client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: sess2}).status_code == 401
    # Old password fails; new password succeeds
    assert client.post("/v1/auth/login", json={"email": email, "password": "initial-password-1"}).status_code == 401
    assert client.post("/v1/auth/login", json={"email": email, "password": "new-secure-password-2"}).status_code == 200


def test_entitlement_gate_and_full_stripe_webhook_lifecycle(client, billing_env, monkeypatch):
    # Configure explicit Stripe price ID via env (no hard-coded prices).
    monkeypatch.setenv("VS_STRIPE_PRICE_PRO", "price_cfg_pro_test")
    get_settings.cache_clear()

    email = _unique_email("paywall")
    signup = client.post("/v1/auth/signup", json={"email": email, "password": "paywall-password-1"})
    assert signup.status_code == 202

    login = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "paywall-password-1", "mint_api_key": True},
    )
    assert login.status_code == 200
    body = login.json()
    tid = body["tenant_id"]
    api_key = body["api_key"]
    headers = {"Authorization": f"Bearer {api_key}"}
    cookie = {SESSION_COOKIE_NAME: login.cookies.get(SESSION_COOKIE_NAME)}

    # Non-auth/billing/health /v1 routes return 402 payment_required with standard envelope.
    for path in ("/v1/jobs", "/v1/templates", "/v1/account", "/v1/drafts"):
        res_key = client.get(path, headers=headers)
        assert res_key.status_code == 402, f"expected 402 on {path}, got {res_key.status_code}"
        detail = res_key.json()["detail"]
        assert detail["code"] == "payment_required"
        assert detail["billing_status"] == "pending_payment"
        assert detail["pricing_url"].endswith("/pricing")

        res_cookie = client.get(path, cookies=cookie)
        assert res_cookie.status_code == 402 and res_cookie.json()["detail"]["code"] == "payment_required"

    # Exempt routes stay accessible while pending_payment.
    assert client.get("/health").status_code == 200
    assert client.get("/v1/billing/plans").status_code == 200
    st = client.get("/v1/billing/status", headers=headers)
    assert st.status_code == 200 and st.json()["status"] == "pending_payment" and st.json()["active"] is False
    me = client.get("/v1/auth/me", headers=headers)
    assert me.status_code == 200 and me.json()["status"] == "pending_payment"

    # Checkout uses configured explicit price id and validated relative return paths.
    bad_path = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro", "success_path": "//evil.example/steal"},
        headers=headers,
    )
    assert bad_path.status_code == 422

    chk = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro", "success_path": "/billing/success", "cancel_path": "/billing/cancel"},
        headers=headers,
    )
    assert chk.status_code == 200 and chk.json()["url"].startswith("https://checkout.stripe.test")
    checkout_req = parse_qs(next(c for c in billing_env if c[1] == "/v1/checkout/sessions")[3])
    assert checkout_req["line_items[0][price]"] == ["price_cfg_pro_test"]
    assert checkout_req["success_url"][0].endswith("/billing/success")
    assert checkout_req["cancel_url"][0].endswith("/billing/cancel")

    with session_scope() as db:
        customer_id = db.get(Tenant, uuid.UUID(tid)).stripe_customer_id
    assert customer_id and customer_id.startswith("cus_")

    # 1) checkout.session.completed activates tenant (idempotent on replay).
    chk_evt = _checkout_completed_event(tid, customer_id, plan="pro", subscription="sub_life_1")
    payload, sig = _signed(chk_evt)
    w1 = _hook(client, payload, sig)
    assert w1.status_code == 200 and w1.json()["applied"] is True and w1.json()["status"] == "active"
    w1_replay = _hook(client, payload, sig)
    assert w1_replay.status_code == 200 and w1_replay.json()["applied"] is False

    # Replay outside 300 s signature tolerance window is rejected with 400.
    stale_payload, stale_sig = _signed(chk_evt, ts=int(time.time()) - 600)
    assert _hook(client, stale_payload, stale_sig).status_code == 400

    # Now /v1 routes succeed!
    assert client.get("/v1/jobs", headers=headers).status_code == 200
    acct = client.get("/v1/account", headers=headers)
    assert acct.status_code == 200 and acct.json()["plan"] == "pro" and acct.json()["status"] == "active"

    # 2) invoice.payment_failed -> past_due -> 402 again.
    fail_evt = _invoice_failed_event(tid, customer_id, subscription="sub_life_1")
    fp, fsig = _signed(fail_evt)
    wf = _hook(client, fp, fsig)
    assert wf.status_code == 200 and wf.json()["applied"] is True and wf.json()["status"] == "past_due"
    blocked = client.get("/v1/jobs", headers=headers)
    assert blocked.status_code == 402 and blocked.json()["detail"]["billing_status"] == "past_due"

    # 3) customer.subscription.updated (active) -> reactivates tenant.
    t0 = int(time.time())
    sub_active = _sub_event(
        "customer.subscription.updated", tid, status="active", sub_id="sub_life_1", created=t0, customer=customer_id
    )
    sub_active["created"] = t0
    ap, asig = _signed(sub_active)
    wa = _hook(client, ap, asig)
    assert wa.status_code == 200 and wa.json()["applied"] is True
    assert client.get("/v1/jobs", headers=headers).status_code == 200

    # 4) customer.subscription.updated (past_due) -> past_due while keeping plan.
    sub_pd = _sub_event(
        "customer.subscription.updated", tid, status="past_due", sub_id="sub_life_1", created=t0, customer=customer_id
    )
    sub_pd["created"] = t0 + 10
    pdp, pdsig = _signed(sub_pd)
    wpd = _hook(client, pdp, pdsig)
    assert wpd.status_code == 200 and wpd.json()["applied"] is True and wpd.json()["status"] == "past_due"
    assert client.get("/v1/jobs", headers=headers).status_code == 402

    # 5) customer.subscription.deleted -> cancelled + free + 402.
    sub_del = _sub_event(
        "customer.subscription.deleted", tid, status="canceled", sub_id="sub_life_1", created=t0, customer=customer_id
    )
    sub_del["created"] = t0 + 20
    dp, dsig = _signed(sub_del)
    wd = _hook(client, dp, dsig)
    assert wd.status_code == 200 and wd.json()["applied"] is True and wd.json()["plan"] == "free"
    cancelled = client.get("/v1/jobs", headers=headers)
    assert cancelled.status_code == 402 and cancelled.json()["detail"]["billing_status"] == "cancelled"


# --- P1 security regression tests ---------------------------------------------------------------------------


def test_p1_auth_rate_limits_enforced_per_ip_and_per_email(client, monkeypatch):
    """P1 #1: login, signup, reset-request, reset-confirm, and verify-email enforce per-IP and per-email limits."""
    tight = {
        "login_ip": Limit(10, 0.001),
        "login_email": Limit(2, 0.001),
        "signup_ip": Limit(2, 0.001),
        "signup_email": Limit(5, 0.001),
        "reset_request_ip": Limit(10, 0.001),
        "reset_request_email": Limit(1, 0.001),
        "reset_confirm_ip": Limit(1, 0.001),
        "verify_email_ip": Limit(1, 0.001),
    }
    for k, v in tight.items():
        monkeypatch.setitem(AUTH_LIMITS, k, v)
    monkeypatch.setattr(api_mod, "_LIMITER", MemoryRateLimiter())

    # Login per-email limit (2 allowed, 3rd -> 429 with Retry-After)
    target = _unique_email("rl-login")
    r1 = client.post("/v1/auth/login", json={"email": target, "password": "wrong-password"})
    r2 = client.post("/v1/auth/login", json={"email": target, "password": "wrong-password"})
    r3 = client.post("/v1/auth/login", json={"email": target, "password": "wrong-password"})
    assert r1.status_code == 401 and r2.status_code == 401
    assert r3.status_code == 429 and int(r3.headers["Retry-After"]) >= 1

    # Different email still allowed under IP cap
    other = _unique_email("rl-other")
    assert client.post("/v1/auth/login", json={"email": other, "password": "wrong-password"}).status_code == 401

    # Reset-request per-email limit stops email bombing
    rr1 = client.post("/v1/auth/password-reset/request", json={"email": target})
    rr2 = client.post("/v1/auth/password-reset/request", json={"email": target})
    assert rr1.status_code == 200
    assert rr2.status_code == 429 and int(rr2.headers["Retry-After"]) >= 1

    # Verify-email per-IP limit
    ve1 = client.post("/v1/auth/verify-email", json={"token": "x" * 24})
    ve2 = client.post("/v1/auth/verify-email", json={"token": "y" * 24})
    assert ve1.status_code == 400
    assert ve2.status_code == 429

    # Reset-confirm per-IP limit
    rc1 = client.post("/v1/auth/password-reset/confirm", json={"token": "a" * 24, "new_password": "new-password-1"})
    rc2 = client.post("/v1/auth/password-reset/confirm", json={"token": "b" * 24, "new_password": "new-password-1"})
    assert rc1.status_code == 400
    assert rc2.status_code == 429

    # Signup per-IP limit
    s1 = client.post("/v1/auth/signup", json={"email": _unique_email("s1"), "password": "password-1234"})
    s2 = client.post("/v1/auth/signup", json={"email": _unique_email("s2"), "password": "password-1234"})
    s3 = client.post("/v1/auth/signup", json={"email": _unique_email("s3"), "password": "password-1234"})
    assert s1.status_code == 202 and s2.status_code == 202
    assert s3.status_code == 429


def test_p1_consume_auth_token_is_atomically_single_use_under_concurrency(client, captured_emails, monkeypatch):
    """P1 #2: concurrent verify-email and password-reset/confirm calls with the same token allow exactly one winner."""
    # Disable rate limits for the concurrency burst so every thread reaches Postgres simultaneously.
    monkeypatch.setattr(api_mod, "_LIMITER", False)

    email = _unique_email("race")
    assert client.post("/v1/auth/signup", json={"email": email, "password": "race-password-1"}).status_code == 202
    verify_token = re.search(r"verify-email\?token=([A-Za-z0-9_-]+)", captured_emails[-1]["link"]).group(1)

    workers = 6
    barrier_verify = threading.Barrier(workers)

    def _call_verify(_: int) -> int:
        with TestClient(api_mod.app) as c:
            barrier_verify.wait(timeout=10)
            return c.post("/v1/auth/verify-email", json={"token": verify_token}).status_code

    with ThreadPoolExecutor(max_workers=workers) as pool:
        verify_codes = list(pool.map(_call_verify, range(workers)))
    assert sorted(verify_codes) == [200] + [400] * (workers - 1)

    # Now race password-reset/confirm with the exact same single-use reset token.
    assert client.post("/v1/auth/password-reset/request", json={"email": email}).status_code == 200
    reset_token = re.search(r"reset-password\?token=([A-Za-z0-9_-]+)", captured_emails[-1]["link"]).group(1)

    barrier_reset = threading.Barrier(workers)

    def _call_reset(idx: int) -> int:
        with TestClient(api_mod.app) as c:
            barrier_reset.wait(timeout=10)
            return c.post(
                "/v1/auth/password-reset/confirm",
                json={"token": reset_token, "new_password": f"winner-password-{idx}"},
            ).status_code

    with ThreadPoolExecutor(max_workers=workers) as pool:
        reset_codes = list(pool.map(_call_reset, range(workers)))
    assert sorted(reset_codes) == [200] + [400] * (workers - 1)


def test_p1_csrf_protects_cookie_authenticated_unsafe_methods(client, billing_env):
    """P1 #3: cookie-authenticated unsafe methods require matching Origin or Sec-Fetch-Site: same-origin."""
    email = _unique_email("csrf")
    assert client.post("/v1/auth/signup", json={"email": email, "password": "csrf-password-1"}).status_code == 202
    login = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "csrf-password-1", "mint_api_key": True},
    )
    assert login.status_code == 200
    cookie = {SESSION_COOKIE_NAME: login.cookies.get(SESSION_COOKIE_NAME)}
    bearer = {"Authorization": f"Bearer {login.json()['api_key']}"}
    origin = get_settings().web_origin

    # Safe GET with cookie works without Origin/Sec-Fetch-Site.
    assert client.get("/v1/billing/status", cookies=cookie).status_code == 200

    # Unsafe POST with cookie and NO Origin / Sec-Fetch-Site -> 403.
    r_missing = client.post("/v1/billing/checkout", json={"plan": "pro"}, cookies=cookie)
    assert r_missing.status_code == 403

    # Unsafe POST with cookie and cross-site Origin -> 403.
    r_evil = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro"},
        cookies=cookie,
        headers={"Origin": "https://evil.example"},
    )
    assert r_evil.status_code == 403

    # Unsafe POST with cookie and sibling-subdomain Sec-Fetch-Site: same-site -> 403.
    r_same_site = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro"},
        cookies=cookie,
        headers={"Origin": origin, "Sec-Fetch-Site": "same-site"},
    )
    assert r_same_site.status_code == 403

    # Unsafe POST with cookie and matching Origin -> succeeds.
    r_origin_ok = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro"},
        cookies=cookie,
        headers={"Origin": origin},
    )
    assert r_origin_ok.status_code == 200

    # Unsafe POST with cookie and Sec-Fetch-Site: same-origin -> succeeds.
    r_sfs_ok = client.post(
        "/v1/billing/checkout",
        json={"plan": "pro"},
        cookies=cookie,
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert r_sfs_ok.status_code == 200

    # Bearer API key auth is NOT blocked by cookie CSRF checks.
    assert client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=bearer).status_code == 200

    # Cookie-authenticated POST /v1/auth/logout enforces the same CSRF check.
    assert client.post("/v1/auth/logout", cookies=cookie).status_code == 403
    assert client.post("/v1/auth/logout", cookies=cookie, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/v1/auth/me", cookies=cookie).status_code == 200  # still valid after blocked CSRF logout
    assert client.post("/v1/auth/logout", cookies=cookie, headers={"Origin": origin}).status_code == 200
    assert client.get("/v1/auth/me", cookies=cookie).status_code == 401


def test_p1_auth_email_never_logs_tokens_links_or_email_pii(caplog, monkeypatch):
    """P1 #4: tokens, links, and email addresses never appear in logs whether Resend is unset, succeeds, or fails."""
    settings = get_settings()
    secret_token = "tok_super_secret_canary_987654321"
    secret_email = "pii-canary-user@example.com"
    secret_link = f"https://studio.aividio.com/reset-password?token={secret_token}"
    uid = uuid.uuid4()

    # 1) Unconfigured Resend -> suppressed, zero PII/token in logs
    monkeypatch.setattr(settings, "resend_api_key", "")
    monkeypatch.setattr(settings, "auth_email_from", "")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="video_studio.auth"):
        mode = deliver_auth_email(settings, kind="password_reset", to_email=secret_email, link=secret_link, user_id=uid)
    assert mode == "suppressed"
    assert str(uid) in caplog.text and "password_reset" in caplog.text
    assert secret_token not in caplog.text and secret_email not in caplog.text and "reset-password" not in caplog.text

    # 2) Configured Resend returning 200 -> resend, zero PII/token in logs
    monkeypatch.setattr(settings, "resend_api_key", "re_test_key")
    monkeypatch.setattr(settings, "auth_email_from", "no-reply@aividio.com")
    monkeypatch.setattr(auth_mod.httpx, "post", lambda *a, **kw: httpx.Response(200, json={"id": "em_1"}))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="video_studio.auth"):
        mode2 = deliver_auth_email(settings, kind="verify_email", to_email=secret_email, link=secret_link, user_id=uid)
    assert mode2 == "resend"
    assert str(uid) in caplog.text and "verify_email" in caplog.text
    assert secret_token not in caplog.text and secret_email not in caplog.text and "reset-password" not in caplog.text

    # 3) Configured Resend returning 500 -> failed, zero PII/token in logs
    monkeypatch.setattr(auth_mod.httpx, "post", lambda *a, **kw: httpx.Response(500, json={"error": "boom"}))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="video_studio.auth"):
        mode3 = deliver_auth_email(
            settings, kind="password_reset", to_email=secret_email, link=secret_link, user_id=uid
        )
    assert mode3 == "failed"
    assert secret_token not in caplog.text and secret_email not in caplog.text and "reset-password" not in caplog.text


# --- P2 security regression tests ---------------------------------------------------------------------------


def test_p2_login_unknown_email_calls_dummy_verify_password(client, monkeypatch):
    """P2 #5: unknown email must still invoke verify_password(password, None) to equalize timing."""
    calls: list[tuple[str, str | None]] = []
    real_verify = auth_api_mod.verify_password

    def _spy(password: str, stored_hash: str | None) -> bool:
        calls.append((password, stored_hash))
        return real_verify(password, stored_hash)

    monkeypatch.setattr(auth_api_mod, "verify_password", _spy)
    r = client.post("/v1/auth/login", json={"email": _unique_email("missing"), "password": "some-password"})
    assert r.status_code == 401
    assert calls == [("some-password", None)]


def test_p2_password_reset_request_schedules_email_via_background_tasks(client, captured_emails, monkeypatch):
    """P2 #7: reset email delivery is scheduled on FastAPI BackgroundTasks instead of blocking inline."""
    from fastapi import BackgroundTasks

    email = _unique_email("bg-reset")
    assert client.post("/v1/auth/signup", json={"email": email, "password": "bg-password-123"}).status_code == 202

    scheduled: list[str] = []
    orig_add_task = BackgroundTasks.add_task

    def _spy_add_task(self, func, *args, **kwargs):
        scheduled.append(getattr(func, "__name__", str(func)))
        return orig_add_task(self, func, *args, **kwargs)

    monkeypatch.setattr(BackgroundTasks, "add_task", _spy_add_task)
    r = client.post("/v1/auth/password-reset/request", json={"email": email})
    assert r.status_code == 200
    assert any("capture" in name or "deliver_auth_email" in name for name in scheduled)


def test_p2_webhook_rejects_mismatched_livemode(client, make_tenant, billing_env):
    """P2 #8: test-mode webhook rejects livemode=True or missing livemode."""
    from tests._billing import bind_customer

    tid, _ = make_tenant("livemode", plan="free")
    bind_customer(tid)

    # livemode=True while server has sk_test_dummy -> 400
    live_evt = _sub_event("customer.subscription.created", tid, sub_id="sub_live_1")
    live_evt["livemode"] = True
    lp, lsig = _signed(live_evt)
    r_live = _hook(client, lp, lsig)
    assert r_live.status_code == 400 and "livemode" in r_live.json()["detail"].lower()

    # Missing livemode while server has sk_test_dummy -> 400
    missing_evt = _sub_event("customer.subscription.created", tid, sub_id="sub_nolive_1")
    del missing_evt["livemode"]
    mp, msig = _signed(missing_evt)
    assert _hook(client, mp, msig).status_code == 400


def test_p2_stripe_helper_refuses_live_key_outside_production(monkeypatch):
    """P2 #8: runtime guard in _stripe() refuses sk_live_ when vs_env != production."""
    settings = get_settings()
    monkeypatch.setattr(settings, "vs_env", "development")
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_live_forbidden_in_dev")
    with pytest.raises(api_mod.HTTPException) as exc:
        api_mod._stripe()
    assert exc.value.status_code == 503


def test_p2_out_of_order_checkout_completed_cannot_reactivate_cancelled_subscription(client, billing_env):
    """P2 #11: delayed checkout.session.completed for a terminal subscription must not reactivate a tenant."""
    email = _unique_email("ooo-chk")
    assert client.post("/v1/auth/signup", json={"email": email, "password": "ooo-password-1"}).status_code == 202
    login = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "ooo-password-1", "mint_api_key": True},
    )
    tid = login.json()["tenant_id"]
    headers = {"Authorization": f"Bearer {login.json()['api_key']}"}

    # Bind Stripe customer via checkout
    assert client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=headers).status_code == 200
    with session_scope() as db:
        customer_id = db.get(Tenant, uuid.UUID(tid)).stripe_customer_id

    t0 = int(time.time()) - 100
    # Subscription created then deleted -> tenant is cancelled + free
    sub_crt = _sub_event(
        "customer.subscription.created", tid, status="active", sub_id="sub_old_1", created=t0, customer=customer_id
    )
    sub_crt["created"] = t0
    assert _hook(client, *_signed(sub_crt)).json()["applied"] is True

    sub_del = _sub_event(
        "customer.subscription.deleted",
        tid,
        status="canceled",
        sub_id="sub_old_1",
        created=t0,
        customer=customer_id,
    )
    sub_del["created"] = t0 + 20
    assert _hook(client, *_signed(sub_del)).json()["applied"] is True
    assert client.get("/v1/jobs", headers=headers).status_code == 402

    # Delayed checkout.session.completed for the already-deleted sub_old_1 must be skipped!
    late_chk = _checkout_completed_event(tid, customer_id, plan="pro", subscription="sub_old_1", created=t0)
    r_late = _hook(client, *_signed(late_chk))
    assert r_late.status_code == 200 and r_late.json()["applied"] is False
    assert client.get("/v1/jobs", headers=headers).status_code == 402

    # Checkout event without subscription id also cannot reactivate a cancelled tenant.
    no_sub_chk = _checkout_completed_event(tid, customer_id, plan="pro", subscription=None, created=t0)
    assert _hook(client, *_signed(no_sub_chk)).json()["applied"] is False
    assert client.get("/v1/jobs", headers=headers).status_code == 402

    # Genuine re-subscription with a brand-new non-terminal subscription id activates cleanly.
    new_chk = _checkout_completed_event(tid, customer_id, plan="business", subscription="sub_new_2", created=t0 + 40)
    r_new = _hook(client, *_signed(new_chk))
    assert r_new.status_code == 200 and r_new.json()["applied"] is True and r_new.json()["plan"] == "business"
    assert client.get("/v1/jobs", headers=headers).status_code == 200


def test_p2_scrypt_uses_owasp_cost_and_verifies_legacy_hashes():
    """P2 #13: new hashes use OWASP scrypt N=2**17 (131072) while existing N=16384 hashes remain verifiable."""
    hashed = hash_password("strong-password-1")
    assert hashed.startswith("scrypt$131072$8$1$")
    assert verify_password("strong-password-1", hashed) is True
    assert verify_password("wrong-password-1", hashed) is False

    # Construct a legacy N=16384 hash to confirm seamless backwards compatibility.
    salt = b"legacy-salt-1234"
    digest = hashlib.scrypt(b"legacy-password-1", salt=salt, n=16384, r=8, p=1, dklen=32)
    legacy = (
        f"scrypt$16384$8$1$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(digest).decode('ascii')}"
    )
    assert verify_password("legacy-password-1", legacy) is True
    assert verify_password("not-legacy", legacy) is False


def test_v1_route_entitlement_coverage_guard():
    """Every /v1 route must depend on current_tenant (and thus 402 gating) unless explicitly allowlisted."""
    # Explicit, audited allowlist of /v1 routes that intentionally omit current_tenant:
    allowed_without_tenant = {
        # Self-serve unauthenticated auth endpoints
        "/v1/auth/signup",
        "/v1/auth/login",
        "/v1/auth/logout",
        "/v1/auth/verify-email",
        "/v1/auth/password-reset/request",
        "/v1/auth/password-reset/confirm",
        "/v1/auth/invites/accept",
        "/v1/auth/oidc/{slug}/start",
        "/v1/auth/oidc/{slug}/callback",
        "/v1/auth/magic-link/request",
        "/v1/auth/magic-link/verify",
        "/v1/auth/welcome/exchange",
        # Public billing catalog, public Polar checkout, and signature-verified webhooks
        "/v1/billing/plans",
        "/v1/billing/public-checkout",
        "/v1/billing/webhook",
        "/v1/billing/polar/webhook",
        # Short-lived signed media download URL (token is credential; issuing links is gated)
        "/v1/media/{token}",
        # Signed direct upload PUT URL (token is credential; issuing PUT URL is gated)
        "/v1/uploads/direct/{job_id}/artifacts/{artifact_id}",
        # Public caption style preview image
        "/v1/caption-styles/{style_id}/preview.png",
        # Public / unlisted share pages (intentionally remain viewable by link recipients)
        "/v1/studio/shared/{slug}",
        "/v1/studio/shared/{slug}/media/{token}",
        "/v1/studio/shared/{slug}/playback/{revision}",
        # Pre-existing Fish Agent webhook / local preview routes (not part of tenant billing surface)
        "/v1/fish-agent/webhooks/youtube",
        "/v1/fish-agent/webhooks/meta",
    }

    def _has_current_tenant(dependant) -> bool:
        if dependant.call is api_mod.current_tenant:
            return True
        return any(_has_current_tenant(sub) for sub in dependant.dependencies)

    unprotected: list[str] = []
    for route in api_mod.app.routes:
        if not isinstance(route, APIRoute):
            continue
        if not route.path.startswith("/v1/"):
            continue
        if _has_current_tenant(route.dependant):
            continue
        if route.path not in allowed_without_tenant:
            unprotected.append(f"{sorted(route.methods)} {route.path}")

    assert not unprotected, f"/v1 routes skipping current_tenant without explicit allowlist entry: {unprotected}"
