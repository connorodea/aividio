"""Unit, migration, and HTTP integration tests for Pricing & Billing v2 (VS-10-002).

Covers:
- Approved plan catalog (Free, Creator, Pro, Business, monthly + annual, Top-Up S/M/L, Self-Hosted license)
  driven by config / Polar Products API cache with zero hard-coded retail dollar prices.
- `billing_plans_v2_01` Alembic migration upgrade + downgrade.
- Credit top-ups ledger (`billing_credit_ledger`) idempotent on Polar order ID even across distinct webhook IDs,
  plus idempotent refund clawback without revoking the tenant's subscription plan.
- Plan entitlements & quotas enforced at job (`POST /v1/jobs`) and director (`POST /v1/director/runs`)
  creation returning HTTP 402 with `upgrade_url` / `pricing_url` / `topup_url`, unblocked by top-ups.
- `GET /v1/billing/plans`, `GET /v1/billing/usage`, `POST /v1/billing/topup`, `POST /v1/billing/checkout`.
- Strict tenant isolation (cross-tenant webhook hijack -> 404; Tenant B never sees Tenant A's credits/usage).
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta
from importlib import import_module

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, create_engine, event, inspect, select

from video_studio.billing import (
    POLAR_SANDBOX_BASE,
    TOPUP_PACKS,
    PolarClient,
    billing_plans_catalog,
    clear_polar_product_cache,
    normalize_checkout_plan,
    normalize_topup_pack,
    parse_polar_product_ids,
    polar_catalog_item_for_product_id,
    polar_plan_for_product_id,
    sign_polar_webhook,
)
from video_studio.config import Settings, get_settings
from video_studio.db import AgentLedgerEntry, BillingCreditLedger, Job, JobStatus, session_scope, utcnow
from video_studio.quotas import PLANS

POLAR_SECRET = "polar_whs_v2_test_secret_123456"

ALL_PRODUCT_IDS = {
    "creator": "prod_creator_mo",
    "creator_annual": "prod_creator_yr",
    "pro": "prod_pro_mo",
    "pro_annual": "prod_pro_yr",
    "business": "prod_biz_mo",
    "business_annual": "prod_biz_yr",
    "topup_s": "prod_topup_s",
    "topup_m": "prod_topup_m",
    "topup_l": "prod_topup_l",
    "self_hosted": "prod_self_hosted_yr",
}

MOCK_POLAR_PRODUCTS = {
    "prod_creator_mo": ("AIVIDIO Creator", 2900, "month"),
    "prod_creator_yr": ("AIVIDIO Creator Annual", 27800, "year"),
    "prod_pro_mo": ("AIVIDIO Pro", 7900, "month"),
    "prod_pro_yr": ("AIVIDIO Pro Annual", 75800, "year"),
    "prod_biz_mo": ("AIVIDIO Business", 19900, "month"),
    "prod_biz_yr": ("AIVIDIO Business Annual", 191000, "year"),
    "prod_topup_s": ("Top-Up S (Starter)", 1900, None),
    "prod_topup_m": ("Top-Up M (Studio)", 4900, None),
    "prod_topup_l": ("Top-Up L (Agency)", 12900, None),
    "prod_self_hosted_yr": ("Self-Hosted Commercial License", 29900, "year"),
}


def _polar_headers(payload: bytes, *, secret: str = POLAR_SECRET, wid: str | None = None, ts: int | None = None):
    webhook_id = wid or f"msg_{uuid.uuid4().hex[:12]}"
    timestamp = int(time.time()) if ts is None else ts
    sig = sign_polar_webhook(payload, webhook_id, timestamp, secret)
    return {
        "Content-Type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sig,
    }


# ---------- Pure unit tests ----------


def test_approved_plan_quotas_and_no_hardcoded_retail_prices():
    assert PLANS["free"].monthly_render_seconds == 300
    assert PLANS["free"].included_ai_credits == 10
    assert PLANS["creator"].monthly_render_seconds == 3600
    assert PLANS["creator"].max_video_seconds == 180
    assert PLANS["creator"].max_export_resolution == "1080p"
    assert PLANS["creator"].included_ai_credits == 450
    assert PLANS["pro"].monthly_render_seconds == 12000
    assert PLANS["pro"].max_video_seconds == 600
    assert PLANS["pro"].max_export_resolution == "1440p"
    assert PLANS["pro"].included_ai_credits == 1300
    assert PLANS["business"].monthly_render_seconds == 36000
    assert PLANS["business"].max_video_seconds == 1800
    assert PLANS["business"].max_export_resolution == "2160p"
    assert PLANS["business"].included_ai_credits == 3200
    assert PLANS["self_hosted"].unlimited_renders is True
    assert PLANS["self_hosted"].byok is True

    # With no Polar token/product IDs configured, paid entries have price_display=None (never hard-coded!)
    s = Settings(_env_file=None, polar_access_token="", polar_product_ids="")
    catalog = {entry["id"]: entry for entry in billing_plans_catalog(s)}
    assert set(catalog.keys()) == {
        "free",
        "creator",
        "creator_annual",
        "pro",
        "pro_annual",
        "business",
        "business_annual",
        "topup_s",
        "topup_m",
        "topup_l",
        "self_hosted",
    }
    assert catalog["free"]["price_display"] == "$0"
    assert catalog["free"]["checkout_enabled"] is False
    for paid_id in set(catalog.keys()) - {"free"}:
        assert catalog[paid_id]["price_display"] is None
        assert catalog[paid_id]["price_amount_cents"] is None
        assert catalog[paid_id]["checkout_enabled"] is False


def test_parse_polar_product_ids_and_normalizers():
    parsed = parse_polar_product_ids(json.dumps(ALL_PRODUCT_IDS))
    assert parsed == ALL_PRODUCT_IDS

    # Aliases normalize cleanly
    aliased = parse_polar_product_ids(
        "creator-monthly=p1, pro_yearly=p2, topup-s=p3, self-hosted-annual=p4, unknown=p9"
    )
    assert aliased == {
        "creator": "p1",
        "pro_annual": "p2",
        "topup_s": "p3",
        "self_hosted": "p4",
    }

    s = Settings(_env_file=None, polar_product_ids=json.dumps(ALL_PRODUCT_IDS))
    assert polar_plan_for_product_id("prod_creator_yr", s) == "creator"
    assert polar_plan_for_product_id("prod_self_hosted_yr", s) == "self_hosted"
    assert polar_plan_for_product_id("prod_topup_s", s) is None
    item = polar_catalog_item_for_product_id("prod_topup_m", s)
    assert item == {
        "catalog_key": "topup_m",
        "kind": "topup",
        "plan": None,
        "interval": "one_time",
        "pack_id": "topup_m",
    }

    assert normalize_topup_pack("s") == "topup_s"
    assert normalize_topup_pack("Studio") == "topup_m"
    assert normalize_topup_pack("topup-l") == "topup_l"
    assert normalize_topup_pack("bogus") is None

    assert normalize_checkout_plan("creator") == ("creator", "creator", "month")
    assert normalize_checkout_plan("creator", interval="year") == ("creator_annual", "creator", "year")
    assert normalize_checkout_plan("pro_annual") == ("pro_annual", "pro", "year")
    assert normalize_checkout_plan("self-hosted") == ("self_hosted", "self_hosted", "year")
    with pytest.raises(ValueError, match="annually"):
        normalize_checkout_plan("self_hosted", interval="month")
    with pytest.raises(ValueError, match="plan must be"):
        normalize_checkout_plan("enterprise")


def test_billing_plans_v2_migration_upgrade_and_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'billing-v2-mig.sqlite'}")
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

        mig = import_module("migrations.versions.billing_plans_v2_01")
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                mig.upgrade()

        insp = inspect(engine)
        assert insp.has_table("billing_credit_ledger")
        cols = {c["name"] for c in insp.get_columns("billing_credit_ledger")}
        assert {
            "id",
            "tenant_id",
            "provider",
            "external_order_id",
            "entry_type",
            "pack_id",
            "credits_delta",
            "ai_allowance_micros",
            "bonus_render_seconds",
            "expires_at",
            "meta",
            "created_at",
        } <= cols

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                mig.downgrade()

        assert not inspect(engine).has_table("billing_credit_ledger")
    finally:
        engine.dispose()


# ---------- DB + HTTP integration tests (mocked Polar sandbox) ----------


@pytest.fixture
def polar_v2_env(monkeypatch):
    clear_polar_product_cache()
    monkeypatch.setenv("VS_PAYMENTS_PROVIDER", "polar")
    monkeypatch.setenv("VS_POLAR_ENV", "sandbox")
    monkeypatch.setenv("VS_POLAR_ACCESS_TOKEN", "polar_oat_sandbox_v2_mock")
    monkeypatch.setenv("VS_POLAR_WEBHOOK_SECRET", POLAR_SECRET)
    monkeypatch.setenv("VS_POLAR_PRODUCT_IDS", json.dumps(ALL_PRODUCT_IDS))
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    get_settings.cache_clear()

    calls: list[tuple[str, str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body_json = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, body_json))
        if req.method == "GET" and req.url.path.startswith("/v1/products/"):
            pid = req.url.path.rsplit("/", 1)[-1]
            if pid in MOCK_POLAR_PRODUCTS:
                name, cents, interval = MOCK_POLAR_PRODUCTS[pid]
                return httpx.Response(
                    200,
                    json={
                        "id": pid,
                        "name": name,
                        "description": f"Sandbox {name}",
                        "prices": [
                            {
                                "price_amount": cents,
                                "price_currency": "usd",
                                "recurring_interval": interval,
                            }
                        ],
                    },
                )
            return httpx.Response(404, json={"detail": "Not found"})
        if req.method == "POST" and req.url.path == "/v1/checkouts/":
            cid = f"chk_{uuid.uuid4().hex[:10]}"
            return httpx.Response(
                201,
                json={
                    "id": cid,
                    "url": f"https://sandbox.polar.sh/checkout/{cid}",
                    "products": body_json["products"],
                    "metadata": body_json.get("metadata") or {},
                },
            )
        return httpx.Response(404, json={"detail": "unexpected path"})

    polar_client = PolarClient(
        "polar_oat_sandbox_v2_mock",
        httpx.Client(transport=httpx.MockTransport(handler)),
        base=POLAR_SANDBOX_BASE,
    )
    monkeypatch.setattr("video_studio.api._polar", lambda: polar_client)
    yield calls
    clear_polar_product_cache()
    get_settings.cache_clear()


@pytest.mark.db
def test_v2_plans_catalog_filtering_and_checkout_variants(client, make_tenant, polar_v2_env):
    r = client.get("/v1/billing/plans")
    assert r.status_code == 200
    items = {p["id"]: p for p in r.json()}
    assert items["free"]["price_display"] == "$0"
    assert items["creator"]["price_display"] == "$29"
    assert items["creator"]["entitlements"]["included_ai_credits"] == 450
    assert items["creator_annual"]["price_display"] == "$278"
    assert items["creator_annual"]["interval"] == "year"
    assert items["pro"]["price_display"] == "$79"
    assert items["pro"]["limits"]["monthly_render_seconds"] == 12000
    assert items["pro_annual"]["price_display"] == "$758"
    assert items["business"]["price_display"] == "$199"
    assert items["business_annual"]["price_display"] == "$1,910"
    assert items["topup_s"]["price_display"] == "$19"
    assert items["topup_s"]["credits"] == 400
    assert items["topup_s"]["bonus_render_seconds"] == 1800
    assert items["topup_m"]["price_display"] == "$49"
    assert items["topup_l"]["price_display"] == "$129"
    assert items["self_hosted"]["price_display"] == "$299"
    assert items["self_hosted"]["entitlements"]["unlimited_renders"] is True
    assert items["self_hosted"]["entitlements"]["byok"] is True

    # Filter by kind and interval
    topups = client.get("/v1/billing/plans?kind=topup")
    assert topups.status_code == 200
    assert [p["id"] for p in topups.json()] == ["topup_s", "topup_m", "topup_l"]

    annual = client.get("/v1/billing/plans?kind=subscription&interval=year")
    assert annual.status_code == 200
    assert [p["id"] for p in annual.json()] == ["creator_annual", "pro_annual", "business_annual"]

    # Checkout supports creator, annual interval override, self_hosted, and topup
    _, headers = make_tenant("v2-buyer", plan="free")
    r_creator = client.post("/v1/billing/checkout", json={"plan": "creator"}, headers=headers)
    assert r_creator.status_code == 200
    assert r_creator.json()["plan"] == "creator"
    assert polar_v2_env[-1][2]["products"] == ["prod_creator_mo"]

    r_pro_yr = client.post("/v1/billing/checkout", json={"plan": "pro", "interval": "year"}, headers=headers)
    assert r_pro_yr.status_code == 200
    assert r_pro_yr.json()["plan"] == "pro_annual"
    assert polar_v2_env[-1][2]["products"] == ["prod_pro_yr"]

    r_sh = client.post("/v1/billing/checkout", json={"plan": "self_hosted"}, headers=headers)
    assert r_sh.status_code == 200
    assert polar_v2_env[-1][2]["products"] == ["prod_self_hosted_yr"]

    r_topup = client.post("/v1/billing/topup", json={"pack": "s"}, headers=headers)
    assert r_topup.status_code == 200
    body = r_topup.json()
    assert body["pack"] == "topup_s"
    assert body["credits"] == TOPUP_PACKS["topup_s"].credits
    assert body["bonus_render_seconds"] == 1800
    assert polar_v2_env[-1][2]["products"] == ["prod_topup_s"]

    # Unknown pack -> 422
    assert client.post("/v1/billing/topup", json={"pack": "topup_xl"}, headers=headers).status_code == 422


@pytest.mark.db
def test_polar_topup_ledger_idempotency_refund_and_tenant_isolation(client, make_tenant, polar_v2_env):
    tid_a, headers_a = make_tenant("topup-a", plan="creator")
    tid_b, headers_b = make_tenant("topup-b", plan="free")

    # 1. Polar order.paid for topup_s grants 400 credits + 1800s without changing tenant.plan
    topup_payload = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "id": "ord_topup_001",
                "customer_id": "pcus_topup_a",
                "product_id": "prod_topup_s",
                "metadata": {"tenant_id": tid_a, "pack_id": "topup_s", "kind": "topup"},
            },
        }
    ).encode()
    r1 = client.post(
        "/v1/billing/polar/webhook",
        content=topup_payload,
        headers=_polar_headers(topup_payload, wid="msg_topup_1"),
    )
    assert r1.status_code == 200
    assert r1.json()["applied"] is True
    assert r1.json()["kind"] == "topup"
    assert r1.json()["credits_granted"] == 400
    assert r1.json()["bonus_render_seconds"] == 1800
    assert r1.json()["plan"] == "creator"

    # 2. Replaying the SAME Polar order_id with a BRAND NEW webhook-id is strictly idempotent!
    r_dup_order = client.post(
        "/v1/billing/polar/webhook",
        content=topup_payload,
        headers=_polar_headers(topup_payload, wid="msg_topup_retry_new_wid"),
    )
    assert r_dup_order.status_code == 200
    assert r_dup_order.json()["applied"] is False
    assert r_dup_order.json()["replayed"] is True

    # 3. Check GET /v1/billing/usage for Tenant A vs Tenant B (strict tenant isolation)
    usage_a = client.get("/v1/billing/usage", headers=headers_a)
    assert usage_a.status_code == 200
    ua = usage_a.json()
    assert ua["plan"] == "creator"
    assert ua["render"]["plan_limit_seconds"] == 3600
    assert ua["render"]["topup_bonus_seconds"] == 1800
    assert ua["render"]["effective_limit_seconds"] == 5400
    assert ua["ai_credits"]["plan_included_credits"] == 450
    assert ua["ai_credits"]["topup_credits_balance"] == 400
    assert ua["ai_credits"]["effective_limit_credits"] == 850
    assert len(ua["topups"]["ledger"]) == 1
    assert ua["topups"]["ledger"][0]["external_order_id"] == "ord_topup_001"

    usage_b = client.get("/v1/billing/usage", headers=headers_b)
    assert usage_b.status_code == 200
    ub = usage_b.json()
    assert ub["topups"]["active_credits"] == 0
    assert ub["topups"]["ledger"] == []

    # 4. Cross-tenant hijack attempt on top-up webhook -> 404
    hijack = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "id": "ord_hijack_1",
                "customer_id": "pcus_attacker",
                "product_id": "prod_topup_l",
                "metadata": {"tenant_id": tid_a},
            },
        }
    ).encode()
    assert client.post("/v1/billing/polar/webhook", content=hijack, headers=_polar_headers(hijack)).status_code == 404

    # 5. Refund on top-up order claws back credits WITHOUT cancelling tenant's creator plan!
    refund_payload = json.dumps(
        {
            "type": "order.refunded",
            "data": {
                "id": "ord_topup_001",
                "customer_id": "pcus_topup_a",
                "product_id": "prod_topup_s",
                "total_amount": 1900,
                "refunded_amount": 1900,
                "metadata": {"tenant_id": tid_a},
            },
        }
    ).encode()
    r_ref = client.post(
        "/v1/billing/polar/webhook",
        content=refund_payload,
        headers=_polar_headers(refund_payload, wid="msg_topup_refund_1"),
    )
    assert r_ref.status_code == 200
    assert r_ref.json()["kind"] == "topup_refund"
    assert r_ref.json()["credits_delta"] == -400
    assert r_ref.json()["plan"] == "creator"

    ua_after = client.get("/v1/billing/usage", headers=headers_a).json()
    assert ua_after["plan"] == "creator"
    assert ua_after["billing_status"] == "active"
    assert ua_after["topups"]["active_credits"] == 0
    assert ua_after["topups"]["active_bonus_render_seconds"] == 0
    assert len(ua_after["topups"]["ledger"]) == 2

    # Invalid month returns 422
    assert client.get("/v1/billing/usage?month=not-a-month", headers=headers_a).status_code == 422

    # Verify DB ledger rows count is exactly 2 (grant + clawback)
    with session_scope() as db:
        rows = (
            db.execute(select(BillingCreditLedger).where(BillingCreditLedger.tenant_id == uuid.UUID(tid_a)))
            .scalars()
            .all()
        )
        assert len(rows) == 2


@pytest.mark.db
def test_402_entitlements_and_quotas_enforced_at_job_and_director_creation(client, make_tenant, polar_v2_env):
    tid, headers = make_tenant("gate-free", plan="free")

    # 1. Exhaust Free plan's AI credit allowance ($0.10 = 100,000 micros) via settled agent_ledger row
    with session_scope() as db:
        db.add(
            AgentLedgerEntry(
                entry_kind="provider",
                tenant_id=uuid.UUID(tid),
                state="settled",
                provider="replicate",
                operation="image",
                model="flux-dev",
                price_version="test",
                reserved_micros=100_000,
                actual_micros=100_000,
                created_at=utcnow(),
                updated_at=utcnow(),
                settled_at=utcnow(),
            )
        )

    # Paid AI job creation (`visuals: "ai"`) is blocked with 402 + upgrade_url & topup_url
    r_ai_job = client.post("/v1/jobs", json={"topic": "How lightning forms", "visuals": "ai"}, headers=headers)
    assert r_ai_job.status_code == 402, r_ai_job.text
    detail = r_ai_job.json()["detail"]
    assert detail["code"] == "ai_credits_exhausted"
    assert detail["upgrade_url"].endswith("/pricing?upgrade=creator")
    assert detail["topup_url"].endswith("/pricing#topups")

    # Stock/draft job STILL succeeds when AI credits are exhausted (per approved proposal!)
    r_stock_job = client.post("/v1/jobs", json={"topic": "How lightning forms", "visuals": "stock"}, headers=headers)
    assert r_stock_job.status_code == 202, r_stock_job.text
    # Cancel it so concurrency slot is free
    client.post(f"/v1/jobs/{r_stock_job.json()['id']}/cancel", headers=headers)

    # 2. Director creation exceeding plan max_video_seconds (free max=60s, requesting 120s on 16:9) -> 402 + upgrade_url
    r_dir_len = client.post(
        "/v1/director/runs",
        headers=headers,
        json={
            "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
            "format": "16:9",
            "duration_s": 120,
            "budget_usd": 0.5,
            "offline_fixture": True,
        },
    )
    assert r_dir_len.status_code == 402, r_dir_len.text
    dir_detail = r_dir_len.json()["detail"]
    assert dir_detail["code"] == "plan_upgrade_required"
    assert dir_detail["required_plan"] == "creator"
    assert dir_detail["upgrade_url"].endswith("/pricing?upgrade=creator")

    # 3. Non-offline Director creation with exhausted AI credits -> 402 + upgrade_url
    r_dir_ai = client.post(
        "/v1/director/runs",
        headers=headers,
        json={
            "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
            "format": "16:9",
            "duration_s": 8,
            "budget_usd": 0.5,
            "offline_fixture": False,
        },
    )
    assert r_dir_ai.status_code == 402, r_dir_ai.text
    assert r_dir_ai.json()["detail"]["code"] == "ai_credits_exhausted"
    assert "upgrade_url" in r_dir_ai.json()["detail"]

    # 4. Exhaust Free plan's 300s monthly render quota -> Director creation returns 402 render_quota_exceeded
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(tid),
                topic="prior render",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 300_000},
                finished_at=utcnow() - timedelta(minutes=2),
            )
        )
    r_dir_quota = client.post(
        "/v1/director/runs",
        headers=headers,
        json={
            "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
            "format": "16:9",
            "duration_s": 8,
            "budget_usd": 0.5,
            "offline_fixture": True,
        },
    )
    assert r_dir_quota.status_code == 402, r_dir_quota.text
    q_detail = r_dir_quota.json()["detail"]
    assert q_detail["code"] == "render_quota_exceeded"
    assert q_detail["upgrade_url"].endswith("/pricing?upgrade=creator")
    assert q_detail["topup_url"].endswith("/pricing#topups")

    # 5. Purchase Top-Up S (+400 AI credits + 1800 bonus render seconds) via Polar webhook -> unblocks BOTH!
    topup_payload = json.dumps(
        {
            "type": "order.paid",
            "data": {
                "id": "ord_unblock_1",
                "customer_id": "pcus_gate_free",
                "product_id": "prod_topup_s",
                "metadata": {"tenant_id": tid},
            },
        }
    ).encode()
    assert (
        client.post(
            "/v1/billing/polar/webhook", content=topup_payload, headers=_polar_headers(topup_payload)
        ).status_code
        == 200
    )

    # Paid AI job now admitted!
    r_ai_ok = client.post("/v1/jobs", json={"topic": "How lightning forms", "visuals": "ai"}, headers=headers)
    assert r_ai_ok.status_code == 202, r_ai_ok.text
    client.post(f"/v1/jobs/{r_ai_ok.json()['id']}/cancel", headers=headers)

    # Director run now admitted!
    r_dir_ok = client.post(
        "/v1/director/runs",
        headers=headers,
        json={
            "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
            "format": "16:9",
            "duration_s": 8,
            "budget_usd": 0.5,
            "offline_fixture": True,
        },
    )
    assert r_dir_ok.status_code == 201, r_dir_ok.text

    # 6. Self-hosted BYOK tenant has unlimited render minutes and is exempt from hosted AI credit cap
    sh_tid, sh_headers = make_tenant("self-hosted-org", plan="self_hosted")
    with session_scope() as db:
        db.add(
            Job(
                tenant_id=uuid.UUID(sh_tid),
                topic="massive render",
                status=JobStatus.SUCCEEDED,
                result={"duration_ms": 999_000_000},
                finished_at=utcnow() - timedelta(minutes=1),
            )
        )
    r_sh_job = client.post(
        "/v1/jobs", json={"topic": "Self hosted unlimited render", "visuals": "ai"}, headers=sh_headers
    )
    assert r_sh_job.status_code == 202, r_sh_job.text
    sh_usage = client.get("/v1/billing/usage", headers=sh_headers).json()
    assert sh_usage["render"]["unlimited"] is True
    assert sh_usage["ai_credits"]["byok"] is True
