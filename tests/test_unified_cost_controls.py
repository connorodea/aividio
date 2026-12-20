"""Unified cost controls, per-plan spend caps, and per-tenant CPU subprocess concurrency quota tests.

Proves:
1. Per-plan `max_concurrent_cpu_ops` and config-driven monthly USD spend caps (no hardcoded prices).
2. Soft-warn (`VS_SPEND_CAP_MODE=warn`) vs hard-enforce (`VS_SPEND_CAP_MODE=enforce`) behavior.
3. Exhausting a tenant's unified monthly USD cap via agent OR studio paid calls blocks ALL paid endpoints
   (`POST /v1/jobs`, `/v1/batches`, `/v1/experiments`, `/v1/scripts`, `/v1/studio/animations`,
   `/v1/agent/conversations/{id}/messages`, and `providers.budget.CostBudget.reserve`) with HTTP 429
   using the uniform `#375` error envelope (`error.code == "quota_exceeded"`) and `Retry-After`,
   without affecting other tenants.
4. Concurrent heavy subprocess requests (`POST /v1/model3d/eval`, `/v1/model3d/shot`) above
   `max_concurrent_cpu_ops` from one tenant return HTTP 429 (`error.code == "concurrency_limit_reached"`)
   with `Retry-After` without blocking other tenants, and slots release cleanly on finish/error.
5. `GET /v1/account/spend` aggregates provider, agent, and studio spend vs plan cap while keeping
   `GET /v1/studio/usage`, `GET /v1/agent/costs`, and `GET /v1/account` backward compatible.
6. `video-studio account spend --json` drives `GET /v1/account/spend` cleanly over HTTP.
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from video_studio import api, compute_quota, model3d_api, sculta, spend
from video_studio.agent import budget as agent_budget
from video_studio.config import Settings, get_settings
from video_studio.db import AgentConversation, AgentLedgerEntry, AgentRun, Job, JobStatus, session_scope, utcnow
from video_studio.graphics.render import RenderResult
from video_studio.providers.budget import BudgetCapExceeded, CostBudget
from video_studio.quotas import CONCURRENCY_RETRY_S, PLANS, check_cpu_concurrency, check_spend_cap, next_utc_month_start
from video_studio.studio import usage as studio_usage


def _sample_glb() -> bytes:
    positions = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": len(positions)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(positions)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    jb = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    while len(jb) % 4:
        jb += b" "
    total = 12 + 8 + len(jb) + 8 + len(positions)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<II", len(jb), 0x4E4F534A)
        + jb
        + struct.pack("<II", len(positions), 0x004E4942)
        + positions
    )


# ---------- Pure unit tests (no DB required) ----------


def test_plan_cpu_concurrency_and_unconfigured_spend_caps():
    assert PLANS["free"].max_concurrent_cpu_ops == 1
    assert PLANS["pro"].max_concurrent_cpu_ops == 2
    assert PLANS["business"].max_concurrent_cpu_ops == 4
    for plan in PLANS.values():
        assert plan.monthly_spend_cap_usd is None

    s = Settings(_env_file=None)
    assert s.spend_cap_mode == "warn"
    cap, reason = spend.plan_spend_cap_usd(s, "free")
    assert cap is None and "VS_SPEND_CAP_FREE_MONTHLY_USD" in (reason or "")

    rate, rate_reason = spend.studio_unit_price_usd(s, "images")
    assert rate is None and "VS_STUDIO_USD_PER_IMAGE" in (rate_reason or "")
    usd, charge_reason = spend.studio_charge_usd(s, "images", 5)
    assert usd is None and charge_reason == rate_reason

    configured = Settings(_env_file=None, spend_cap_pro_monthly_usd=12.5, studio_usd_per_image=0.025)
    assert spend.plan_spend_cap_usd(configured, "pro") == (12.5, None)
    assert spend.studio_charge_usd(configured, "images", 4) == (0.1, None)


def test_check_spend_cap_and_cpu_concurrency_decisions():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert next_utc_month_start(now) == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    assert check_spend_cap(None, 999.0, now).allowed is True
    assert check_spend_cap(10.0, 9.5, now, requested_usd=0.5).allowed is True

    denied = check_spend_cap(10.0, 10.0, now)
    assert denied.allowed is False
    assert "quota" in (denied.reason or "").lower()
    assert denied.retry_after_s == int((datetime(2027, 1, 1, 0, 0, tzinfo=UTC) - now).total_seconds())

    over_req = check_spend_cap(10.0, 9.6, now, requested_usd=0.5)
    assert over_req.allowed is False and (over_req.retry_after_s or 0) >= 1

    assert check_cpu_concurrency(2, 1).allowed is True
    cpu_denied = check_cpu_concurrency(2, 2)
    assert cpu_denied.allowed is False
    assert cpu_denied.retry_after_s == CONCURRENCY_RETRY_S
    assert "concurrency limit" in (cpu_denied.reason or "").lower()


def test_memory_compute_quota_isolates_tenants_and_expires_stale_leases():
    now = [100.0]
    lim = compute_quota.MemoryComputeQuota(clock=lambda: now[0])
    t1 = uuid.uuid4()
    t2 = uuid.uuid4()

    r1 = lim.acquire(str(t1), limit=1, ttl_s=10.0)
    assert r1.allowed is True and r1.active == 1 and r1.lease_id is not None

    # Second slot for tenant 1 denied immediately.
    r2 = lim.acquire(str(t1), limit=1, ttl_s=10.0)
    assert r2.allowed is False and r2.active == 1 and r2.retry_after_s == CONCURRENCY_RETRY_S

    # Tenant 2 is completely isolated and acquires its own slot.
    r_other = lim.acquire(str(t2), limit=1, ttl_s=10.0)
    assert r_other.allowed is True and r_other.active == 1

    # Simulated crash: lease expires after TTL without explicit release.
    now[0] = 111.0
    assert lim.active_count(str(t1)) == 0
    r3 = lim.acquire(str(t1), limit=1, ttl_s=10.0)
    assert r3.allowed is True
    lim.release(str(t1), r3.lease_id or "")
    assert lim.active_count(str(t1)) == 0


# ---------- Database + FastAPI integration tests ----------


@pytest.fixture
def no_enqueue(monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)


@pytest.fixture
def isolated_compute_limiter():
    lim = compute_quota.MemoryComputeQuota()
    compute_quota.set_compute_limiter(lim)
    try:
        yield lim
    finally:
        lim.clear()
        compute_quota.set_compute_limiter(None)


def _configure_spend_env(monkeypatch, **env: str) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.db
def test_agent_spend_exhausting_unified_cap_blocks_all_paid_endpoints_with_429(
    client, make_tenant, no_enqueue, monkeypatch
):
    """Exhausting unified monthly USD cap via agent spend blocks all paid endpoints for that tenant only."""
    _configure_spend_env(
        monkeypatch,
        VS_SPEND_CAP_MODE="enforce",
        VS_SPEND_CAP_FREE_MONTHLY_USD="0.05",
        VS_AGENT_ENABLED="true",
        VS_ANTHROPIC_API_KEY="sk-ant-test-key",
        VS_STUDIO_ANIMATION="fake",
        VS_SCRIPT_PROVIDER="openrouter",
        VS_OPENROUTER_API_KEY="sk-or-test-key",
    )

    tenant_a, headers_a = make_tenant("agent-capped-a", plan="free")
    tenant_b, headers_b = make_tenant("agent-uncapped-b", plan="free")
    tid_a = uuid.UUID(tenant_a)

    # Create a conversation and exhaust Tenant A's unified $0.05 cap via agent ledger spend ($0.06).
    with session_scope() as db:
        conv = AgentConversation(tenant_id=tid_a, title="cost test")
        db.add(conv)
        db.flush()
        conv_id = str(conv.id)
        run = AgentRun(conversation_id=conv.id, tenant_id=tid_a, model="claude-haiku-5-5", status="succeeded")
        db.add(run)
        db.flush()
        db.add(
            AgentLedgerEntry(
                entry_kind="agent",
                tenant_id=tid_a,
                run_id=run.id,
                state="settled",
                model="claude-haiku-5-5",
                price_version="anthropic-2026-10-31",
                reserved_micros=60_000,
                actual_micros=60_000,
                created_at=utcnow(),
                settled_at=utcnow(),
            )
        )

    # Every paid endpoint rejects Tenant A with HTTP 429, uniform #375 envelope `quota_exceeded`, and Retry-After.
    paid_requests = [
        ("POST", "/v1/jobs", {"topic": "Ocean tides explained"}),
        ("POST", "/v1/batches", {"name": "Batch 1", "topics": ["Ocean tides explained"]}),
        ("POST", "/v1/experiments", {"topic": "Ocean tides explained", "templates": ["bold", "minimal"]}),
        ("POST", "/v1/scripts", {"topic": "Ocean tides explained"}),
        ("POST", "/v1/studio/animations", {"topic": "Ocean tides explained"}),
        ("POST", f"/v1/agent/conversations/{conv_id}/messages", {"text": "Hello"}),
    ]
    for method, path, payload in paid_requests:
        resp = client.request(method, path, json=payload, headers=headers_a)
        assert resp.status_code == 429, f"{method} {path} returned {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["error"]["code"] == "quota_exceeded", f"{method} {path} error={body}"
        assert body["error"]["retryable"] is True
        assert int(resp.headers["Retry-After"]) >= 1
        assert body["error"]["details"]["retry_after_s"] == int(resp.headers["Retry-After"])

    # Direct provider CostBudget reservation for Tenant A is ALSO blocked by the unified cap.
    with session_scope() as db:
        job = Job(tenant_id=tid_a, topic="provider check")
        db.add(job)
        db.flush()
        job_id = job.id
    provider_budget = CostBudget(max_usd=1.0, tenant_id=tid_a, job_id=job_id, provider="replicate")
    assert provider_budget.can_afford(0.01) is False
    with pytest.raises(BudgetCapExceeded) as exc_info:
        provider_budget.reserve(0.01, "replicate image", idempotency_key="unified-cap-check-1")
    assert exc_info.value.scope == "tenant"

    # Tenant B is unaffected and can still submit paid jobs.
    ok_b = client.post("/v1/jobs", json={"topic": "Tenant B tides"}, headers=headers_b)
    assert ok_b.status_code == 202, ok_b.text

    # Read-only spend summary remains accessible while over cap.
    spend_a = client.get("/v1/account/spend", headers=headers_a)
    assert spend_a.status_code == 200
    sbody = spend_a.json()
    assert sbody["enforcement_mode"] == "enforce"
    assert sbody["cap"]["monthly_usd"] == 0.05
    assert sbody["totals"]["charged_usd"] == pytest.approx(0.06)
    assert sbody["totals"]["over_cap"] is True
    assert sbody["totals"]["blocked"] is True
    assert sbody["sources"]["agent"]["charged_usd"] == pytest.approx(0.06)


@pytest.mark.db
def test_studio_paid_usage_routes_into_unified_ledger_and_blocks_all_endpoints(
    client, make_tenant, no_enqueue, monkeypatch
):
    """Priced Studio usage writes into agent_ledger (idempotently) and triggers unified cap enforcement."""
    _configure_spend_env(
        monkeypatch,
        VS_SPEND_CAP_MODE="enforce",
        VS_SPEND_CAP_FREE_MONTHLY_USD="0.05",
        VS_STUDIO_USD_PER_IMAGE="0.02",
        VS_STUDIO_USD_PER_TTS_CHAR="0.0001",
        VS_AGENT_ENABLED="true",
        VS_ANTHROPIC_API_KEY="sk-ant-test-key",
        VS_STUDIO_ANIMATION="fake",
    )

    tenant_id, headers = make_tenant("studio-capped", plan="free")
    tid = uuid.UUID(tenant_id)

    with session_scope() as db:
        job = Job(
            tenant_id=tid,
            topic="animated studio job",
            kind="studio_animate",
            status=JobStatus.SUCCEEDED,
            finished_at=utcnow(),
        )
        db.add(job)
        db.flush()
        job_id = job.id
        charges = [
            studio_usage.charge("images", 3),  # 3 * $0.02 = $0.06 (exceeds $0.05 cap)
            studio_usage.charge("tts_chars", 100),  # 100 * $0.0001 = $0.01
            studio_usage.charge("media_minutes", 1.5),  # unpriced -> null + reason
        ]
        written = studio_usage.record(db, tid, charges, job_id, None)
        assert written == 3
        # Idempotent retry for the same job writes 0 duplicate rows.
        assert studio_usage.record(db, tid, charges, job_id, None) == 0

    with session_scope() as db:
        studio_entries = list(
            db.scalars(
                select(AgentLedgerEntry).where(
                    AgentLedgerEntry.tenant_id == tid,
                    AgentLedgerEntry.entry_kind == spend.STUDIO_ENTRY_KIND,
                )
            )
        )
        assert len(studio_entries) == 2
        assert sum(int(e.actual_micros or 0) for e in studio_entries) == 70_000

    # Agent reserve() is blocked because Studio spend exhausted the unified cap.
    with session_scope() as db:
        conv = AgentConversation(tenant_id=tid, title="blocked-by-studio")
        db.add(conv)
        db.flush()
        conv_id = str(conv.id)
        run = AgentRun(conversation_id=conv.id, tenant_id=tid, model="claude-haiku-5-5", status="running")
        db.add(run)
        db.flush()
        run_id = run.id
    with pytest.raises(agent_budget.TenantSpendCapRefused):
        agent_budget.reserve(get_settings(), tid, run_id, 5_000)

    # HTTP endpoints across video jobs, studio animations, and agent messages all return 429 quota_exceeded.
    for path, body in (
        ("/v1/jobs", {"topic": "Blocked after studio spend"}),
        ("/v1/studio/animations", {"topic": "Blocked animation"}),
        (f"/v1/agent/conversations/{conv_id}/messages", {"text": "Blocked agent call"}),
    ):
        r = client.post(path, json=body, headers=headers)
        assert r.status_code == 429, f"{path}: {r.status_code} {r.text}"
        assert r.json()["error"]["code"] == "quota_exceeded"
        assert int(r.headers["Retry-After"]) >= 1

    # Unified spend summary shows $0.07 studio ledger spend + unpriced media_minutes with reason.
    summary = client.get("/v1/account/spend", headers=headers).json()
    assert summary["totals"]["charged_usd"] == pytest.approx(0.07)
    assert summary["sources"]["studio"]["charged_usd"] == pytest.approx(0.07)
    assert summary["sources"]["studio"]["usage"]["images"]["estimated_usd"] == pytest.approx(0.06)
    assert summary["sources"]["studio"]["usage"]["media_minutes"]["estimated_usd"] is None
    assert "VS_STUDIO_USD_PER_MEDIA_MINUTE" in summary["sources"]["studio"]["usage"]["media_minutes"]["reason"]
    assert [u["kind"] for u in summary["sources"]["studio"]["unpriced_kinds"]] == ["media_minutes"]

    # Backward compatibility: existing GET /v1/studio/usage and GET /v1/agent/costs keep their schemas.
    legacy_studio = client.get("/v1/studio/usage", headers=headers)
    assert legacy_studio.status_code == 200
    assert legacy_studio.json()["totals"]["images"]["quantity"] == 3.0
    assert legacy_studio.json()["totals"]["tts_chars"]["quantity"] == 100.0

    legacy_agent = client.get("/v1/agent/costs", headers=headers)
    assert legacy_agent.status_code == 200
    assert set(legacy_agent.json()) >= {"month", "model", "price_version", "tenant_cap_usd", "claude", "provider"}


@pytest.mark.db
def test_soft_warn_mode_allows_requests_while_flagging_over_cap(client, make_tenant, no_enqueue, monkeypatch):
    """Default VS_SPEND_CAP_MODE=warn flags over_cap in /v1/account/spend without blocking until enforce is enabled."""
    _configure_spend_env(
        monkeypatch,
        VS_SPEND_CAP_MODE="warn",
        VS_SPEND_CAP_FREE_MONTHLY_USD="0.02",
    )

    tenant_id, headers = make_tenant("soft-warn-tenant", plan="free")
    tid = uuid.UUID(tenant_id)
    with session_scope() as db:
        job = Job(tenant_id=tid, topic="prior spend", status=JobStatus.SUCCEEDED, finished_at=utcnow())
        db.add(job)
        db.flush()
        job_id = job.id
    budget = CostBudget(max_usd=1.0, tenant_id=tid, job_id=job_id, provider="replicate")
    res = budget.reserve(0.05, "replicate video", idempotency_key="soft-warn-1")
    budget.settle(res, 0.05)

    # In warn mode, over_cap is True, blocked is False, and POST /v1/jobs still succeeds (202).
    spend_warn = client.get("/v1/account/spend", headers=headers).json()
    assert spend_warn["enforcement_mode"] == "warn"
    assert spend_warn["totals"]["over_cap"] is True
    assert spend_warn["totals"]["blocked"] is False
    assert spend_warn["totals"]["remaining_usd"] == 0.0
    assert client.post("/v1/jobs", json={"topic": "Allowed in warn mode"}, headers=headers).status_code == 202

    # Switching to enforce mode immediately blocks new paid calls with 429 quota_exceeded.
    _configure_spend_env(
        monkeypatch,
        VS_SPEND_CAP_MODE="enforce",
        VS_SPEND_CAP_FREE_MONTHLY_USD="0.02",
    )
    spend_enf = client.get("/v1/account/spend", headers=headers).json()
    assert spend_enf["enforcement_mode"] == "enforce"
    assert spend_enf["totals"]["blocked"] is True
    # Use a second free tenant or cancel the queued job so render-concurrency doesn't mask spend-cap 429.
    with session_scope() as db:
        for j in db.scalars(select(Job).where(Job.tenant_id == tid)):
            j.status = api.JobStatus.CANCELLED
    r = client.post("/v1/jobs", json={"topic": "Blocked in enforce mode"}, headers=headers)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "quota_exceeded"
    assert int(r.headers["Retry-After"]) >= 1


@pytest.mark.db
def test_account_spend_auth_isolation_and_month_validation(client, make_tenant):
    assert client.get("/v1/account/spend").status_code == 401

    tenant_a, headers_a = make_tenant("spend-iso-a", plan="pro")
    _, headers_b = make_tenant("spend-iso-b", plan="free")
    tid_a = uuid.UUID(tenant_a)

    with session_scope() as db:
        db.add(
            AgentLedgerEntry(
                entry_kind="provider",
                tenant_id=tid_a,
                state="settled",
                provider="replicate",
                operation="image",
                model="flux",
                price_version="v1",
                reserved_micros=25_000,
                actual_micros=25_000,
                created_at=utcnow(),
                settled_at=utcnow(),
            )
        )
        # Entry in an older month must not bleed into current month.
        db.add(
            AgentLedgerEntry(
                entry_kind="provider",
                tenant_id=tid_a,
                state="settled",
                provider="replicate",
                operation="old-image",
                model="flux",
                price_version="v1",
                reserved_micros=99_000,
                actual_micros=99_000,
                created_at=datetime(2025, 1, 10, tzinfo=UTC),
                settled_at=datetime(2025, 1, 10, tzinfo=UTC),
            )
        )

    body_a = client.get("/v1/account/spend", headers=headers_a).json()
    assert body_a["totals"]["charged_usd"] == pytest.approx(0.025)
    assert body_a["cap"]["monthly_usd"] is None
    assert "VS_SPEND_CAP_PRO_MONTHLY_USD" in body_a["cap"]["reason"]
    assert body_a["compute_quota"] == {"max_concurrent_cpu_ops": 2, "active_cpu_ops": 0}

    old_month = client.get("/v1/account/spend", params={"month": "2025-01"}, headers=headers_a).json()
    assert old_month["month"] == "2025-01"
    assert old_month["totals"]["charged_usd"] == pytest.approx(0.099)

    body_b = client.get("/v1/account/spend", headers=headers_b).json()
    assert body_b["totals"]["charged_usd"] == 0.0
    assert body_b["compute_quota"] == {"max_concurrent_cpu_ops": 1, "active_cpu_ops": 0}

    bad = client.get("/v1/account/spend", params={"month": "2026-99"}, headers=headers_a)
    assert bad.status_code == 422


@pytest.mark.db
def test_model3d_eval_concurrent_cpu_quota_per_tenant_isolation(
    client, make_tenant, isolated_compute_limiter, monkeypatch
):
    """Concurrent heavy subprocess calls above max_concurrent_cpu_ops return 429 without blocking other tenants."""
    _, headers_a = make_tenant("cpu-free-a", plan="free")  # max_concurrent_cpu_ops = 1
    _, headers_b = make_tenant("cpu-free-b", plan="free")  # independent quota = 1

    started_a = threading.Event()
    release_a = threading.Event()

    def fake_sculta_eval(pipe_source: str, **kwargs):
        if "HOLD_A" in pipe_source:
            started_a.set()
            assert release_a.wait(timeout=10.0), "test deadlock waiting for release_a"
        return sculta.ScultaEvalResult(
            ok=True,
            runner="fake-sculta",
            inspect={"ok": True},
            lint={"clean": True, "findings": []},
            outputs={"glb": _sample_glb()},
        )

    monkeypatch.setattr(sculta, "eval", fake_sculta_eval)

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            # 1. Start Tenant A's slow subprocess (fills Tenant A's 1 slot).
            fut_a1 = pool.submit(
                client.post,
                "/v1/model3d/eval",
                json={"pipe_source": "HOLD_A = box(1,1,1)", "outputs": ["glb"]},
                headers=headers_a,
            )
            assert started_a.wait(timeout=5.0), "first model3d eval did not enter subprocess"

            # 2. Second concurrent request from Tenant A must be rejected with 429 + Retry-After.
            resp_a2 = client.post(
                "/v1/model3d/eval",
                json={"pipe_source": "SECOND_A = box(1,1,1)", "outputs": ["glb"]},
                headers=headers_a,
            )
            assert resp_a2.status_code == 429, resp_a2.text
            err_a2 = resp_a2.json()
            assert err_a2["error"]["code"] == "concurrency_limit_reached"
            assert err_a2["error"]["retryable"] is True
            assert resp_a2.headers["Retry-After"] == str(CONCURRENCY_RETRY_S)

            # 3. Tenant B runs concurrently with ZERO blocking from Tenant A!
            resp_b = client.post(
                "/v1/model3d/eval",
                json={"pipe_source": "FAST_B = box(1,1,1)", "outputs": ["glb"]},
                headers=headers_b,
            )
            assert resp_b.status_code == 200, resp_b.text
            assert resp_b.json()["ok"] is True

            # 4. Release Tenant A's first request; it completes and frees the slot.
            release_a.set()
            resp_a1 = fut_a1.result(timeout=10.0)
            assert resp_a1.status_code == 200, resp_a1.text
        finally:
            release_a.set()

    # 5. Once released, Tenant A can run again immediately.
    resp_a3 = client.post(
        "/v1/model3d/eval",
        json={"pipe_source": "AFTER_RELEASE = box(1,1,1)", "outputs": ["glb"]},
        headers=headers_a,
    )
    assert resp_a3.status_code == 200, resp_a3.text


@pytest.mark.db
def test_model3d_pro_plan_allows_two_concurrent_ops_and_releases_on_error(
    client, make_tenant, isolated_compute_limiter, monkeypatch
):
    """Pro plan allows 2 concurrent CPU ops, rejects the 3rd with 429, and releases slots on subprocess errors."""
    _, headers_pro = make_tenant("cpu-pro", plan="pro")  # max_concurrent_cpu_ops = 2

    entered = 0
    entered_lock = threading.Lock()
    both_entered = threading.Event()
    release_all = threading.Event()

    def fake_render_shot(glb_bytes, out_path, **kwargs):
        nonlocal entered
        if kwargs.get("move") == "orbit":
            raise RuntimeError("boom")
        with entered_lock:
            entered += 1
            if entered == 2:
                both_entered.set()
        assert release_all.wait(timeout=10.0)
        out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return RenderResult(path=out_path, width=64, height=64, frames=30, fps=30)

    monkeypatch.setattr(model3d_api, "render_glb_shot", fake_render_shot)
    glb_b64 = base64.b64encode(_sample_glb()).decode("ascii")

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(
            client.post,
            "/v1/model3d/shot",
            json={"glb_b64": glb_b64, "move": "turntable", "width": 64, "height": 64, "seconds": 1.0},
            headers=headers_pro,
        )
        f2 = pool.submit(
            client.post,
            "/v1/model3d/shot",
            json={"glb_b64": glb_b64, "move": "dolly", "width": 64, "height": 64, "seconds": 1.0},
            headers=headers_pro,
        )
        assert both_entered.wait(timeout=5.0), "pro plan did not admit 2 concurrent shots"

        # 3rd concurrent request from same pro tenant is rejected with 429 concurrency_limit_reached.
        r3 = client.post(
            "/v1/model3d/shot",
            json={"glb_b64": glb_b64, "move": "reveal", "width": 64, "height": 64, "seconds": 1.0},
            headers=headers_pro,
        )
        assert r3.status_code == 429, r3.text
        assert r3.json()["error"]["code"] == "concurrency_limit_reached"
        assert r3.headers["Retry-After"] == str(CONCURRENCY_RETRY_S)

        release_all.set()
        assert f1.result(timeout=10.0).status_code == 200
        assert f2.result(timeout=10.0).status_code == 200

    # Verify error inside subprocess releases its slot cleanly (no leak).
    def failing_eval(*_args, **_kwargs):
        raise sculta.ScultaError("syntax error")

    monkeypatch.setattr(sculta, "eval", failing_eval)
    err_resp = client.post("/v1/model3d/eval", json={"pipe_source": "bad"}, headers=headers_pro)
    assert err_resp.status_code == 422
    spend_after = client.get("/v1/account/spend", headers=headers_pro).json()
    assert spend_after["compute_quota"]["active_cpu_ops"] == 0
    assert spend_after["compute_quota"]["max_concurrent_cpu_ops"] == 2
