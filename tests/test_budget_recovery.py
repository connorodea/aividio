"""P0 Budget/recovery exit-gate tests against real PostgreSQL.

Proves:
1. Two concurrent workers cannot together exceed an aggregate per-job or per-tenant cap.
2. A crash after a provider call before recording reconciles on restart without double billing.
3. Retries reuse the existing reservation and the same idempotency key without double-counting against caps.
4. Strict tenant isolation across DB ledger, idempotency keys, caps, reconciliation, and HTTP API.
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from video_studio.config import get_settings
from video_studio.db import AgentLedgerEntry, Job, session_scope, utcnow
from video_studio.director.llm import CapReached, Director, DirectorConfig
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import (
    PROVIDER_ENTRY_KIND,
    BudgetCapExceeded,
    CostBudget,
    ReconcileOutcome,
    Reservation,
    reconcile_job_entries,
)
from video_studio.providers.fal import FalClient, FalImageProvider
from video_studio.providers.replicate import ReplicateClient, ReplicateImageProvider
from video_studio.research.llm import Budget as ResearchBudget

API_REPLICATE = "https://api.replicate.com/v1"
CREATE_REPLICATE_IMAGE = f"{API_REPLICATE}/models/black-forest-labs/flux-schnell/predictions"
REPLICATE_IMG_URL = "https://replicate.delivery/pbxt/recovered.jpg"

FAL_SUBMIT = "https://queue.fal.run/fal-ai/flux/schnell"
FAL_STATUS = "https://queue.fal.run/fal-ai/flux/schnell/requests/fal-req-1/status"
FAL_RESULT = "https://queue.fal.run/fal-ai/flux/schnell/requests/fal-req-1"
FAL_IMG_URL = "https://fal.media/files/recovered.png"


def _make_job(tenant_id: str, topic: str = "Budget recovery test") -> uuid.UUID:
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic=topic)
        db.add(job)
        db.flush()
        return job.id


def _provider_rows(tenant_id: str, job_id: uuid.UUID | None = None) -> list[AgentLedgerEntry]:
    with session_scope() as db:
        q = select(AgentLedgerEntry).where(
            AgentLedgerEntry.entry_kind == PROVIDER_ENTRY_KIND,
            AgentLedgerEntry.tenant_id == uuid.UUID(tenant_id),
        )
        if job_id is not None:
            q = q.where(AgentLedgerEntry.job_id == job_id)
        rows = list(db.execute(q.order_by(AgentLedgerEntry.created_at)).scalars())
        for r in rows:
            db.expunge(r)
        return rows


# ---------- Exit Gate 1: Concurrent workers cannot together exceed a cap ----------


def test_two_concurrent_workers_cannot_exceed_tenant_cap(database, make_tenant):
    tenant_id, _ = make_tenant("concurrent-tenant")
    tid = uuid.UUID(tenant_id)
    job_a = _make_job(tenant_id, "Job A")
    job_b = _make_job(tenant_id, "Job B")

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, Any]] = []
    lock = threading.Lock()

    def worker(job_id: uuid.UUID, label: str) -> None:
        budget = CostBudget(max_usd=1.00, tenant_id=tid, job_id=job_id, tenant_max_usd=0.10, provider="replicate")
        barrier.wait()
        try:
            res = budget.reserve(0.06, f"op-{label}", idempotency_key=f"concurrent-tenant:{label}")
            with lock:
                outcomes.append(("ok", res))
        except BudgetCapExceeded as exc:
            with lock:
                outcomes.append(("denied", exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, job_a, "worker-1")
        f2 = pool.submit(worker, job_b, "worker-2")
        f1.result()
        f2.result()

    oks = [o for o in outcomes if o[0] == "ok"]
    denied = [o for o in outcomes if o[0] == "denied"]
    assert len(oks) == 1
    assert len(denied) == 1
    assert denied[0][1].scope == "tenant"

    rows = _provider_rows(tenant_id)
    assert len(rows) == 1
    assert rows[0].reserved_micros == 60_000


def test_concurrent_workers_on_same_job_cannot_exceed_job_cap(database, make_tenant):
    tenant_id, _ = make_tenant("concurrent-job")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Shared Job")

    n_workers = 4
    barrier = threading.Barrier(n_workers)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        budget = CostBudget(max_usd=0.05, tenant_id=tid, job_id=job_id, provider="replicate")
        barrier.wait()
        try:
            budget.reserve(0.03, f"scene-{idx}", idempotency_key=f"job-race:{idx}")
            with lock:
                outcomes.append("ok")
        except BudgetCapExceeded as exc:
            assert exc.scope == "job"
            with lock:
                outcomes.append("denied")

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        for fut in [pool.submit(worker, i) for i in range(n_workers)]:
            fut.result()

    assert outcomes.count("ok") == 1
    assert outcomes.count("denied") == n_workers - 1
    rows = _provider_rows(tenant_id, job_id)
    assert len(rows) == 1
    assert rows[0].reserved_micros == 30_000


def test_concurrent_director_workers_enforce_shared_tenant_cap(database, make_tenant):
    class Out(BaseModel):
        value: str

    from video_studio.research.llm import OpenRouterChat

    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": "gen-concurrent",
                "choices": [{"message": {"content": '{"value": "ok"}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.04},
            },
        )

    chat = OpenRouterChat("test", httpx.Client(transport=httpx.MockTransport(handler)))

    tenant_id, _ = make_tenant("concurrent-director")
    tid = uuid.UUID(tenant_id)
    job_a, job_b = _make_job(tenant_id, "Dir A"), _make_job(tenant_id, "Dir B")
    cfg = DirectorConfig(models={"writer": "anthropic/claude-haiku-5.5"}, max_usd=0.50)

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def run_worker(job_id: uuid.UUID, step: str) -> None:
        ledger = CostBudget(0.50, tenant_id=tid, job_id=job_id, tenant_max_usd=0.06, provider="director")
        director = Director(chat, cfg, ResearchBudget(0.50, 60.0, ledger=ledger))
        barrier.wait()
        try:
            director.ask(step, "writer", "sys", f"prompt-{step}", Out)
            with lock:
                results.append("ok")
        except CapReached:
            with lock:
                results.append("cap")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_worker, job_a, "step-a")
        f2 = pool.submit(run_worker, job_b, "step-b")
        f1.result()
        f2.result()

    assert results.count("ok") == 1
    assert results.count("cap") == 1
    rows = _provider_rows(tenant_id)
    assert len(rows) == 1
    assert rows[0].state == "settled"
    assert rows[0].provider_request_id is not None


# ---------- Exit Gate 2: Crash after provider call reconciles on restart, not billed twice ----------


def test_replicate_crash_after_provider_call_reconciles_on_restart_without_double_billing(
    database, make_tenant, tmp_path
):
    tenant_id, _ = make_tenant("replicate-crash")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Replicate Crash")

    post_calls: list[httpx.Request] = []
    get_pred_calls: list[httpx.Request] = []
    crash_first_poll = {"armed": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == CREATE_REPLICATE_IMAGE:
            post_calls.append(request)
            return httpx.Response(
                201,
                json={
                    "id": "pred_crash_1",
                    "status": "starting",
                    "urls": {"get": f"{API_REPLICATE}/predictions/pred_crash_1"},
                },
            )
        if request.method == "GET" and url == f"{API_REPLICATE}/predictions/pred_crash_1":
            get_pred_calls.append(request)
            if crash_first_poll["armed"]:
                crash_first_poll["armed"] = False
                raise RuntimeError("simulated worker OOM crash after provider accepted prediction")
            return httpx.Response(
                200,
                json={"id": "pred_crash_1", "status": "succeeded", "output": [REPLICATE_IMG_URL]},
            )
        if request.method == "GET" and url == REPLICATE_IMG_URL:
            return httpx.Response(200, content=b"\xff\xd8\xff\xd9")
        raise AssertionError(f"unexpected request {request.method} {url}")

    # Worker 1 crashes AFTER Replicate created pred_crash_1 and BEFORE settlement!
    http1 = httpx.Client(transport=httpx.MockTransport(handler))
    budget1 = CostBudget(0.01, tenant_id=tid, job_id=job_id, provider="replicate")
    client1 = ReplicateClient("tok", client=http1, poll_interval_s=0.0, sleep=lambda _: None)
    provider1 = ReplicateImageProvider(client1, budget1, price_per_image=0.003)

    with pytest.raises(RuntimeError, match="simulated worker OOM crash"):
        provider1.fetch("ocean sunset", 0, tmp_path, 1080, 1920)
    http1.close()

    # Verify DB persisted the reservation AND provider_request_id before the crash.
    rows_after_crash = _provider_rows(tenant_id, job_id)
    assert len(rows_after_crash) == 1
    assert rows_after_crash[0].state == "reserved"
    assert rows_after_crash[0].provider_request_id == "pred_crash_1"
    assert len(post_calls) == 1

    # Worker 2 restarts fresh (new CostBudget, no in-memory state) and runs the same scene.
    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    budget2 = CostBudget(0.01, tenant_id=tid, job_id=job_id, provider="replicate")
    client2 = ReplicateClient("tok", client=http2, poll_interval_s=0.0, sleep=lambda _: None)
    provider2 = ReplicateImageProvider(client2, budget2, price_per_image=0.003)

    result = provider2.fetch("ocean sunset", 0, tmp_path, 1080, 1920)
    http2.close()

    assert result.path.exists()
    # Must NOT have sent a second POST to Replicate!
    assert len(post_calls) == 1
    assert len(get_pred_calls) == 2
    rows_after_restart = _provider_rows(tenant_id, job_id)
    assert len(rows_after_restart) == 1
    assert rows_after_restart[0].id == rows_after_crash[0].id
    assert rows_after_restart[0].state == "settled"
    assert rows_after_restart[0].actual_micros == 3000
    assert rows_after_restart[0].provider_request_id == "pred_crash_1"
    assert budget2.spent_usd == pytest.approx(0.003)


def test_fal_crash_after_submit_reconciles_on_restart_without_double_billing(database, make_tenant, tmp_path):
    tenant_id, _ = make_tenant("fal-crash")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Fal Crash")

    post_calls: list[httpx.Request] = []
    crash_first_status = {"armed": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == FAL_SUBMIT:
            post_calls.append(request)
            return httpx.Response(
                200,
                json={"request_id": "fal-req-1", "status_url": FAL_STATUS, "response_url": FAL_RESULT},
            )
        if request.method == "GET" and url == FAL_STATUS:
            if crash_first_status["armed"]:
                crash_first_status["armed"] = False
                raise RuntimeError("simulated fal worker crash")
            return httpx.Response(200, json={"status": "COMPLETED"})
        if request.method == "GET" and url == FAL_RESULT:
            return httpx.Response(200, json={"images": [{"url": FAL_IMG_URL, "content_type": "image/png"}]})
        if request.method == "GET" and url == FAL_IMG_URL:
            return httpx.Response(200, content=b"\x89PNG-fake")
        raise AssertionError(f"unexpected request {request.method} {url}")

    http1 = httpx.Client(transport=httpx.MockTransport(handler))
    budget1 = CostBudget(0.01, tenant_id=tid, job_id=job_id, provider="fal")
    provider1 = FalImageProvider(FalClient("k", client=http1, poll_interval_s=0.0, sleep=lambda _: None), budget1)
    with pytest.raises(RuntimeError, match="simulated fal worker crash"):
        provider1.fetch("mountain lake", 0, tmp_path, 1080, 1920)
    http1.close()

    assert len(post_calls) == 1
    rows_mid = _provider_rows(tenant_id, job_id)
    assert len(rows_mid) == 1 and rows_mid[0].state == "reserved" and rows_mid[0].provider_request_id == "fal-req-1"

    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    budget2 = CostBudget(0.01, tenant_id=tid, job_id=job_id, provider="fal")
    provider2 = FalImageProvider(FalClient("k", client=http2, poll_interval_s=0.0, sleep=lambda _: None), budget2)
    result = provider2.fetch("mountain lake", 0, tmp_path, 1080, 1920)
    http2.close()

    assert result.path.exists()
    assert len(post_calls) == 1
    rows_end = _provider_rows(tenant_id, job_id)
    assert len(rows_end) == 1 and rows_end[0].state == "settled" and rows_end[0].id == rows_mid[0].id


def test_reconcile_job_entries_resolves_unknown_outcomes_on_restart(database, make_tenant):
    tenant_id, _ = make_tenant("reconcile-sweep")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Sweep Job")

    budget = CostBudget(0.50, tenant_id=tid, job_id=job_id, provider="replicate")
    r1 = budget.reserve(0.05, "scene-0", idempotency_key="sweep:0")
    budget.record_request(r1, "pred_done_1")
    r2 = budget.reserve(0.05, "scene-1", idempotency_key="sweep:1")
    budget.mark_uncertain(r2, "network drop", provider_request_id="pred_failed_2")

    def probe(res: Reservation) -> ReconcileOutcome:
        if res.provider_request_id == "pred_done_1":
            return ReconcileOutcome(status="succeeded", actual_usd=0.04, provider_request_id="pred_done_1")
        return ReconcileOutcome(status="failed_unbilled", note="provider canceled")

    reconciled = reconcile_job_entries(tid, job_id, probe, now=utcnow() + timedelta(seconds=601))
    assert [r.state for r in reconciled] == ["settled", "released"]
    assert budget.spent_usd == pytest.approx(0.04)


def test_director_restart_reuses_settled_call_without_billing_twice(database, make_tenant):
    class Out(BaseModel):
        headline: str

    from video_studio.research.llm import OpenRouterChat

    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["Idempotency-Key"]
        return httpx.Response(
            200,
            json={
                "id": "or_gen_123",
                "choices": [{"message": {"content": '{"headline": "Tides"}'}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20, "cost": 0.012},
            },
        )

    chat = OpenRouterChat("test", httpx.Client(transport=httpx.MockTransport(handler)))
    tenant_id, _ = make_tenant("director-restart")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Director Restart")
    cfg = DirectorConfig(models={"writer": "anthropic/claude-haiku-5.5"}, max_usd=0.20)

    # First worker completes the LLM call and persists reply + provider_request_id.
    ledger1 = CostBudget(0.20, tenant_id=tid, job_id=job_id, provider="director")
    dir1 = Director(chat, cfg, ResearchBudget(0.20, 60.0, ledger=ledger1))
    out1 = dir1.ask("script", "writer", "sys", "write about tides", Out)
    assert out1.headline == "Tides"
    assert len(calls) == 1

    # Second worker restarts with empty in-memory state and runs the same step -> reuses settled ledger entry.
    ledger2 = CostBudget(0.20, tenant_id=tid, job_id=job_id, provider="director")
    dir2 = Director(chat, cfg, ResearchBudget(0.20, 60.0, ledger=ledger2))
    out2 = dir2.ask("script", "writer", "sys", "write about tides", Out)
    assert out2.headline == "Tides"
    assert len(calls) == 1
    rows = _provider_rows(tenant_id, job_id)
    assert len(rows) == 1
    assert rows[0].provider_request_id == "or_gen_123"
    assert rows[0].actual_micros == 12_000


# ---------- Exit Gate 3: Retries reuse the reservation and the idempotency key ----------


def test_replicate_unknown_dispatch_never_reposts_within_exact_cap(database, make_tenant, tmp_path):
    tenant_id, _ = make_tenant("retry-reuse")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Retry Job")

    seen_keys: list[str | None] = []
    fail_first = {"armed": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == CREATE_REPLICATE_IMAGE:
            seen_keys.append(request.headers.get("Idempotency-Key"))
            if fail_first["armed"]:
                fail_first["armed"] = False
                raise httpx.ConnectError("transient network failure before provider accepted request")
            return httpx.Response(
                201,
                json={"id": "pred_retry_ok", "status": "succeeded", "output": [REPLICATE_IMG_URL]},
            )
        if request.method == "GET" and url == REPLICATE_IMG_URL:
            return httpx.Response(200, content=b"\xff\xd8\xff\xd9")
        raise AssertionError(f"unexpected {request.method} {url}")

    # Cap is EXACTLY $0.003 (room for ONE reservation only, never two!).
    http1 = httpx.Client(transport=httpx.MockTransport(handler))
    budget1 = CostBudget(0.003, tenant_id=tid, job_id=job_id, provider="replicate")
    provider1 = ReplicateImageProvider(
        ReplicateClient("tok", client=http1, poll_interval_s=0.0, sleep=lambda _: None),
        budget1,
        price_per_image=0.003,
    )
    with pytest.raises(ProviderError) as exc_info:
        provider1.fetch("desert dunes", 0, tmp_path, 1080, 1920)
    http1.close()
    assert exc_info.value.retryable is True

    mid_rows = _provider_rows(tenant_id, job_id)
    assert len(mid_rows) == 1
    assert mid_rows[0].state == "uncertain"
    assert mid_rows[0].attempts == 1
    assert mid_rows[0].provider_request_id is None

    # Retry on a fresh worker/CostBudget instance: MUST reuse the exact same reservation and idempotency key!
    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    budget2 = CostBudget(0.003, tenant_id=tid, job_id=job_id, provider="replicate")
    provider2 = ReplicateImageProvider(
        ReplicateClient("tok", client=http2, poll_interval_s=0.0, sleep=lambda _: None),
        budget2,
        price_per_image=0.003,
    )
    with pytest.raises(ProviderError, match="reconcile before retrying") as exc:
        provider2.fetch("desert dunes", 0, tmp_path, 1080, 1920)
    http2.close()
    assert not exc.value.retryable
    assert len(seen_keys) == 1
    final_rows = _provider_rows(tenant_id, job_id)
    assert len(final_rows) == 1
    assert final_rows[0].id == mid_rows[0].id
    assert final_rows[0].state == "uncertain"
    assert budget2.spent_usd == pytest.approx(0.003)


def test_idempotency_conflict_rejects_mismatched_inputs(database, make_tenant):
    tenant_id, _ = make_tenant("idem-conflict")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Conflict Job")
    budget = CostBudget(0.50, tenant_id=tid, job_id=job_id, provider="replicate")
    budget.reserve(0.01, "scene-0", idempotency_key="fixed-key", input_hash="aaa111")
    with pytest.raises(ProviderError, match="inputs changed"):
        budget.reserve(0.01, "scene-0", idempotency_key="fixed-key", input_hash="bbb222")


# ---------- Exit Gate 4: Tenant isolation & HTTP API ----------


def test_tenant_isolation_for_caps_idempotency_and_api(client, make_tenant, monkeypatch):
    monkeypatch.setenv("VS_PROVIDER_TENANT_MONTHLY_BUDGET_USD", "0.10")
    get_settings.cache_clear()

    tenant_a, headers_a = make_tenant("tenant-a")
    tenant_b, headers_b = make_tenant("tenant-b")
    tid_a, tid_b = uuid.UUID(tenant_a), uuid.UUID(tenant_b)
    job_a, job_b = _make_job(tenant_a, "A"), _make_job(tenant_b, "B")

    budget_a = CostBudget(0.50, tenant_id=tid_a, job_id=job_a, tenant_max_usd=0.10, provider="replicate")
    budget_b = CostBudget(0.50, tenant_id=tid_b, job_id=job_b, tenant_max_usd=0.10, provider="replicate")

    # Tenant A spends up to its cap using key "shared-key".
    res_a = budget_a.reserve(0.09, "scene-0", idempotency_key="shared-key")
    budget_a.mark_uncertain(res_a, "timeout after dispatch", provider_request_id="pred_a_1")
    with pytest.raises(BudgetCapExceeded) as denied:
        budget_a.reserve(0.02, "scene-1", idempotency_key="key-a-2")
    assert denied.value.scope == "tenant"

    # Tenant B is completely unaffected by Tenant A's cap AND can reuse the exact same idempotency key string.
    res_b = budget_b.reserve(0.08, "scene-0", idempotency_key="shared-key")
    assert res_b.reused is False
    assert res_b.entry_id != res_a.entry_id
    budget_b.settle(res_b, 0.05, provider_request_id="pred_b_1")

    # HTTP API: each tenant sees only its own summary and reservations.
    sum_a = client.get("/v1/budget/summary", headers=headers_a)
    assert sum_a.status_code == 200
    body_a = sum_a.json()
    assert body_a["uncertain_usd"] == pytest.approx(0.09)
    assert body_a["charged_usd"] == pytest.approx(0.09)
    assert body_a["remaining_tenant_usd"] == pytest.approx(0.01)
    assert body_a["unresolved_count"] == 1

    sum_b = client.get("/v1/budget/summary", headers=headers_b)
    assert sum_b.status_code == 200
    body_b = sum_b.json()
    assert body_b["settled_usd"] == pytest.approx(0.05)
    assert body_b["charged_usd"] == pytest.approx(0.05)
    assert body_b["unresolved_count"] == 0

    list_b = client.get("/v1/budget/reservations", headers=headers_b).json()
    assert [row["id"] for row in list_b] == [str(res_b.entry_id)]

    # Cross-tenant show and reconcile return 404 (never leak existence).
    assert client.get(f"/v1/budget/reservations/{res_a.entry_id}", headers=headers_b).status_code == 404
    assert (
        client.post(
            f"/v1/budget/reservations/{res_a.entry_id}/reconcile",
            json={"actual_usd": 0.0, "note": "cross-tenant attempt"},
            headers=headers_b,
        ).status_code
        == 404
    )

    # Provider ledger entries must NOT leak into Claude's agent budget summary.
    agent_costs_a = client.get("/v1/agent/costs", headers=headers_a).json()
    assert agent_costs_a["claude"]["model_calls"] == 0
    assert agent_costs_a["claude"]["charged_usd"] == 0

    # Tenant A reconciles its own uncertain entry -> drops charged spend from $0.09 to $0.03 and frees $0.06 cap.
    rec = client.post(
        f"/v1/budget/reservations/{res_a.entry_id}/reconcile",
        json={"actual_usd": 0.03, "note": "replicate console invoice"},
        headers=headers_a,
    )
    assert rec.status_code == 200, rec.text
    rec_body = rec.json()
    assert rec_body["state"] == "settled"
    assert rec_body["charged_usd"] == pytest.approx(0.03)
    assert rec_body["note"] == "reconciled: replicate console invoice"

    # Reconciling again returns 409 Conflict.
    again = client.post(
        f"/v1/budget/reservations/{res_a.entry_id}/reconcile",
        json={"release": True, "note": "second try"},
        headers=headers_a,
    )
    assert again.status_code == 409

    # Freed cap now allows Tenant A to reserve $0.05!
    res_a2 = budget_a.reserve(0.05, "scene-after-reconcile", idempotency_key="key-a-after")
    assert res_a2.state == "reserved"


def test_reconcile_refuses_active_non_stale_reservation_and_accepts_stale(client, make_tenant):
    tenant_id, headers = make_tenant("stale-reconcile")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Stale Job")
    budget = CostBudget(0.50, tenant_id=tid, job_id=job_id, provider="replicate")
    res = budget.reserve(0.05, "in-flight", idempotency_key="stale-key")

    # Fresh active reservation cannot be reconciled yet (409).
    early = client.post(
        f"/v1/budget/reservations/{res.entry_id}/reconcile",
        json={"release": True, "note": "too early"},
        headers=headers,
    )
    assert early.status_code == 409
    assert "still be running" in early.json()["detail"]

    # Backdate created_at/updated_at past stale threshold -> now reconciliation succeeds!
    with session_scope() as db:
        entry = db.get(AgentLedgerEntry, res.entry_id)
        old = utcnow() - timedelta(hours=1)
        entry.created_at = old
        entry.updated_at = old

    ok = client.post(
        f"/v1/budget/reservations/{res.entry_id}/reconcile",
        json={"release": True, "note": "dead worker confirmed unbilled"},
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["state"] == "released"
    assert ok.json()["charged_usd"] == 0.0
    assert budget.spent_usd == 0.0


def test_budget_api_validation_errors(client, make_tenant):
    _, headers = make_tenant("budget-validation")
    assert client.get("/v1/budget/summary", params={"month": "bad"}, headers=headers).status_code == 422
    assert client.get("/v1/budget/reservations", params={"month": "2026-99"}, headers=headers).status_code == 422
    fake_id = str(uuid.uuid4())
    # Neither actual_usd nor release
    assert (
        client.post(f"/v1/budget/reservations/{fake_id}/reconcile", json={"note": "x"}, headers=headers).status_code
        == 422
    )
    # Both actual_usd and release
    assert (
        client.post(
            f"/v1/budget/reservations/{fake_id}/reconcile",
            json={"actual_usd": 0.01, "release": True, "note": "x"},
            headers=headers,
        ).status_code
        == 422
    )
    # Negative actual_usd
    assert (
        client.post(
            f"/v1/budget/reservations/{fake_id}/reconcile",
            json={"actual_usd": -0.5, "note": "x"},
            headers=headers,
        ).status_code
        == 422
    )


# ---------- Cold-review regressions: real HTTP boundaries, no paid provider calls ----------


class _Reply(BaseModel):
    answer: str


def _completion(content='{"answer": "ok"}', cost=0.01, request_id="gen-recovery"):
    return {
        "id": request_id,
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
    }


@pytest.mark.parametrize("crash_at", ["before_response", "header_parse", "settlement"])
def test_director_interrupted_call_never_posts_again(database, make_tenant, monkeypatch, crash_at):
    from video_studio.research.llm import OpenRouterChat

    tenant_id, _ = make_tenant()
    ledger = CostBudget(0.05, tenant_id=uuid.UUID(tenant_id), job_id=_make_job(tenant_id))
    seen = []

    def handler(request):
        seen.append(request)
        if crash_at == "before_response":
            raise SystemExit("worker killed after provider accepted")
        response = httpx.Response(200, json=_completion(), headers={"X-Request-Id": "header-id"})
        if crash_at == "header_parse":
            monkeypatch.setattr(response, "json", lambda: (_ for _ in ()).throw(SystemExit("parse crash")))
        return response

    chat = OpenRouterChat("test", httpx.Client(transport=httpx.MockTransport(handler)))
    cfg = DirectorConfig(models={"writer": "model"}, max_usd=0.05)
    if crash_at == "settlement":
        monkeypatch.setattr(ledger, "settle", lambda *a, **k: (_ for _ in ()).throw(SystemExit("settle crash")))
    director = Director(chat, cfg, ResearchBudget(0.05, 60, ledger=ledger))
    with pytest.raises(SystemExit):
        director.ask("script", "writer", "sys", "user", _Reply)
    row = _provider_rows(tenant_id)[0]
    expected = {"before_response": None, "header_parse": "header-id", "settlement": "gen-recovery"}
    assert row.provider_request_id == expected[crash_at]
    assert row.state == "reserved"
    # A restart at an exactly full cap must reach the existing reservation, not issue a new POST.
    with pytest.raises(ProviderError, match="reconcile reservation") as exc:
        Director(chat, cfg, ResearchBudget(0.05, 60, ledger=ledger)).ask("script", "writer", "sys", "user", _Reply)
    assert not exc.value.retryable
    assert len(seen) == 1
    assert _provider_rows(tenant_id)[0].state == "uncertain"


@pytest.mark.parametrize("failure", ["timeout", "http503", "malformed", "missing_cost"])
def test_research_unknown_response_stays_charged_and_never_reposts(database, make_tenant, failure):
    from video_studio.research.llm import OpenRouterChat

    tenant_id, _ = make_tenant()
    job_id = _make_job(tenant_id)
    seen = []

    def handler(request):
        seen.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("accepted but no response")
        if failure == "http503":
            return httpx.Response(503)
        if failure == "malformed":
            return httpx.Response(200, text="bad", headers={"X-Request-Id": "header-id"})
        body = _completion()
        body["usage"].pop("cost")
        return httpx.Response(200, json=body)

    chat = OpenRouterChat(
        "test", httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: pytest.fail("retry")
    )
    for _ in range(2):
        ledger = CostBudget(0.05, tenant_id=uuid.UUID(tenant_id), job_id=job_id)
        with pytest.raises(ProviderError) as exc:
            chat.structured("research", "model", "sys", "user", _Reply, ResearchBudget(0.05, 60, ledger=ledger))
        assert not exc.value.retryable
    assert len(seen) == 1
    assert _provider_rows(tenant_id)[0].state == "uncertain"
    assert ledger.spent_usd == 0.05


def test_research_factory_attaches_shared_tenant_ledger_and_enforces_cap(database, make_tenant, tmp_path):
    from video_studio.config import Settings
    from video_studio.pipeline import build_providers
    from video_studio.research import from_settings
    from video_studio.research.llm import OpenRouterChat

    tenant_id, _ = make_tenant()
    tid = uuid.UUID(tenant_id)
    settings = Settings(
        _env_file=None,
        script_provider="openrouter",
        openrouter_api_key="test",
        research="on",
        director="off",
        data_dir=tmp_path,
        provider_tenant_monthly_budget_usd=0.06,
    )
    job_a, job_b = _make_job(tenant_id), _make_job(tenant_id)
    providers = build_providers(settings, tenant_id=tid, job_id=job_a)
    a = providers.research
    b = from_settings(settings, tenant_id=tid, job_id=job_b)
    assert a.budget().ledger.job_id == job_a
    assert b.budget().ledger.tenant_id == tid
    barrier = threading.Barrier(2)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_completion(cost=0.04))

    def run(researcher):
        researcher.chat = OpenRouterChat("test", httpx.Client(transport=httpx.MockTransport(handler)))
        barrier.wait()
        try:
            researcher.chat.structured("identify", "model", "sys", "topic", _Reply, researcher.budget())
            return "ok"
        except BudgetCapExceeded:
            return "cap"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, [a, b]))
    assert sorted(outcomes) == ["cap", "ok"]
    assert len(seen) == 1
    rows = _provider_rows(tenant_id)
    assert len(rows) == 1 and rows[0].actual_micros == 40_000


def test_research_corrective_retry_has_own_reservation_and_cached_reply(database, make_tenant):
    from video_studio.research.llm import OpenRouterChat

    tenant_id, _ = make_tenant()
    ledger = CostBudget(0.10, tenant_id=uuid.UUID(tenant_id), job_id=_make_job(tenant_id))
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_completion(content="invalid" if len(seen) == 1 else '{"answer": "ok"}'))

    chat = OpenRouterChat("test", httpx.Client(transport=httpx.MockTransport(handler)))
    for _ in range(2):
        assert (
            chat.structured("facts", "model", "sys", "user", _Reply, ResearchBudget(0.10, 60, ledger=ledger)).answer
            == "ok"
        )
    assert len(seen) == 2
    assert len({r.headers["Idempotency-Key"] for r in seen}) == 2
    rows = _provider_rows(tenant_id)
    assert len(rows) == 2 and all(r.state == "settled" for r in rows)
    assert ledger.spent_usd == 0.02


def test_restart_sweep_skips_live_reservations_and_other_tenants(database, make_tenant):
    tenant_id, _ = make_tenant()
    tid = uuid.UUID(tenant_id)
    now = utcnow()
    job_id = _make_job(tenant_id)
    ledger = CostBudget(1, tenant_id=tid, job_id=job_id)
    live = ledger.reserve(0.01, "live", idempotency_key="live")
    stale = ledger.reserve(0.01, "stale", idempotency_key="stale")
    uncertain = ledger.reserve(0.01, "unknown", idempotency_key="unknown")
    ledger.mark_uncertain(uncertain, "timeout")
    other_id, _ = make_tenant()
    other = CostBudget(1, tenant_id=uuid.UUID(other_id), job_id=_make_job(other_id))
    other.mark_uncertain(other.reserve(0.01, "other"), "timeout")
    with session_scope() as db:
        db.get(AgentLedgerEntry, stale.entry_id).updated_at = now - timedelta(seconds=601)
    seen = []

    def probe(res):
        seen.append(res.entry_id)
        return ReconcileOutcome("succeeded", actual_usd=0.01)

    result = reconcile_job_entries(tid, job_id, probe, stale_after_s=600, now=now)
    assert {r.entry_id for r in result} == {stale.entry_id, uncertain.entry_id}
    assert live.entry_id not in seen
    rows = {r.id: r for r in _provider_rows(tenant_id)}
    assert rows[live.entry_id].state == "reserved"
    assert _provider_rows(other_id)[0].state == "uncertain"


def test_worker_reconciles_before_pipeline(database, make_tenant, monkeypatch, tmp_path):
    from video_studio import jobs
    from video_studio.config import Settings
    from video_studio.db import JobStatus
    from video_studio.pipeline import Providers

    tenant_id, _ = make_tenant()
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id)
    ledger = CostBudget(1, tenant_id=tid, job_id=job_id)
    res = ledger.reserve(0.01, "prior", idempotency_key="prior")
    ledger.mark_uncertain(res, "prior worker interrupted")
    order = []

    def probe(reservation, settings):
        order.append("reconcile")
        return ReconcileOutcome("succeeded", actual_usd=0.01)

    def pipeline(*args, **kwargs):
        order.append("pipeline")
        assert _provider_rows(tenant_id)[0].state == "settled"
        raise ProviderError("stop before render", retryable=False)

    monkeypatch.setattr(jobs, "_probe_budget", probe)
    monkeypatch.setattr(jobs, "run_pipeline", pipeline)
    monkeypatch.setattr(jobs, "_voiceover", lambda *a: None)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert jobs._execute(job_id, settings, Providers(script=None, media=None, tts=None), True) == JobStatus.FAILED
    assert order == ["reconcile", "pipeline"]


@pytest.mark.parametrize("status", [500, 503, "crash", "malformed"])
def test_replicate_ambiguous_post_never_reposts(database, make_tenant, tmp_path, status):
    tenant_id, _ = make_tenant()
    ledger = CostBudget(1, tenant_id=uuid.UUID(tenant_id), job_id=_make_job(tenant_id))
    seen = []

    def handler(request):
        seen.append(request)
        if status == "crash":
            raise SystemExit("worker killed after accepted POST")
        if status == "malformed":
            return httpx.Response(201, text="bad")
        return httpx.Response(status)

    client = ReplicateClient(
        "test", httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: pytest.fail("unsafe retry")
    )
    provider = ReplicateImageProvider(client, ledger)
    with pytest.raises(SystemExit if status == "crash" else ProviderError):
        provider.fetch("topic", 0, tmp_path, 1080, 1920)
    with pytest.raises(ProviderError, match="reconcile before retrying"):
        provider.fetch("topic", 0, tmp_path, 1080, 1920)
    assert len(seen) == 1
    assert _provider_rows(tenant_id)[0].state == "uncertain"


def test_settlement_records_overage_alert_and_blocks_next_reservation(database, make_tenant, caplog):
    tenant_id, _ = make_tenant()
    ledger = CostBudget(0.05, tenant_id=uuid.UUID(tenant_id), job_id=_make_job(tenant_id))
    res = ledger.reserve(0.01, "estimate")
    ledger.settle(res, 0.06)
    row = _provider_rows(tenant_id)[0]
    assert row.actual_micros == 60_000
    assert row.provider_meta["cap_scope"] == "job"
    assert "settlement exceeded" in caplog.text
    with pytest.raises(BudgetCapExceeded):
        ledger.reserve(0.001, "next")


def test_non_postgres_tenant_cap_is_refused(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock

    @contextmanager
    def factory():
        db = Mock()
        db.get_bind.return_value.dialect.name = "sqlite"
        yield db

    ledger = CostBudget(1, tenant_id=uuid.uuid4(), tenant_max_usd=1, session_factory=factory)
    with pytest.raises(ProviderError, match="require PostgreSQL"):
        ledger.reserve(0.01, "unsafe")


def test_historical_job_summary_uses_requested_month_tenant_total(database, make_tenant):
    from datetime import UTC, datetime

    from video_studio.config import Settings
    from video_studio.providers.budget import budget_summary

    tenant_id, _ = make_tenant()
    tid = uuid.UUID(tenant_id)
    past = datetime(2026, 10, 15, tzinfo=UTC)
    now = datetime(2026, 12, 15, tzinfo=UTC)
    job_a, job_b = _make_job(tenant_id), _make_job(tenant_id)
    for job_id, when, cost in [(job_a, past, 0.02), (job_b, past, 0.03), (job_b, now, 0.20)]:
        ledger = CostBudget(1, tenant_id=tid, job_id=job_id, clock=lambda when=when: when)
        res = ledger.reserve(cost, "historical")
        ledger.settle(res, cost)
    with session_scope() as db:
        summary = budget_summary(
            db,
            Settings(_env_file=None, provider_tenant_monthly_budget_usd=1),
            tid,
            month="2026-10",
            job_id=job_a,
            now=now,
        )
    assert summary["charged_usd"] == 0.02
    assert summary["remaining_tenant_usd"] == 0.95


def test_budget_task_id_has_no_showrunner_collision_and_has_todoist_mapping():
    import json
    from pathlib import Path

    tasks = json.loads((Path(__file__).parents[1] / "plan.json").read_text())["tasks"]
    task = next(t for t in tasks if t["title"].startswith("Persistent budget reservations"))
    assert task["id"] == "VS-16-007"
    assert sum(t["id"] == task["id"] for t in tasks) == 1
    assert task["todoist_id"]
    status = json.loads((Path(__file__).parents[1] / "tracker/status.json").read_text())["tasks"]
    assert task["id"] in status


@pytest.mark.parametrize("provider", ["replicate", "fal", "openrouter"])
def test_worker_provider_probe_uses_existing_request_only(monkeypatch, provider):
    from video_studio import jobs, pipeline
    from video_studio.config import Settings

    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        if provider == "replicate":
            assert request.url.path.endswith("/predictions/pred-existing")
            return httpx.Response(200, json={"status": "succeeded", "output": [REPLICATE_IMG_URL]})
        if provider == "fal":
            return httpx.Response(
                200, json={"status": "COMPLETED"} if request.url.path.endswith("/status") else {"images": []}
            )
        assert request.url.path == "/api/v1/generation"
        assert request.url.params["id"] == "gen-existing"
        return httpx.Response(200, json={"data": {"total_cost": 0.012}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(pipeline, "_replicate_client", lambda settings: ReplicateClient("test", client=http))
    monkeypatch.setattr("video_studio.providers.fal.FalClient", lambda key: FalClient(key, client=http))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: http)
    settings = Settings(_env_file=None, replicate_api_token="test", fal_api_key="test", openrouter_api_key="test")
    res = Reservation(
        None,
        "key",
        "uncertain",
        50_000,
        provider=provider,
        provider_request_id="gen-existing" if provider == "openrouter" else "pred-existing",
        provider_meta={"status_url": FAL_STATUS, "response_url": FAL_RESULT},
    )
    result = jobs._probe_budget(res, settings)
    assert result.status == "succeeded"
    assert result.actual_usd == (0.012 if provider == "openrouter" else 0.05)
    assert seen
    # No ID is always unresolved and cannot send even a GET.
    http_count = len(seen)
    assert (
        jobs._probe_budget(Reservation(None, "key2", "reserved", 50_000, provider=provider), settings).status
        == "unknown"
    )
    assert len(seen) == http_count


# ---------- REL-04 hardening: overage audit/metrics, fail-closed non-PG, history, pre-ID timeouts ----------


def _prom_sample(metric_name: str, *, scope: str, provider: str) -> float:
    from video_studio.observability import render_prometheus

    prefix = f'{metric_name}{{scope="{scope}",provider="{provider}"}} '
    for line in render_prometheus().splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return 0.0


def test_settlement_tenant_overage_emits_audit_metrics_and_exhausts_cap(database, make_tenant):
    import io
    import json
    import logging

    from video_studio.config import Settings
    from video_studio.observability import JsonFormatter
    from video_studio.providers.budget import budget_summary

    tenant_id, _ = make_tenant("overage-tenant")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Overage Job")

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    audit_logger = logging.getLogger("video_studio.audit")
    prev_handlers, prev_propagate, prev_level = list(audit_logger.handlers), audit_logger.propagate, audit_logger.level
    audit_logger.handlers, audit_logger.propagate, audit_logger.level = [handler], False, logging.INFO

    before_count = _prom_sample("provider_budget_overages_total", scope="tenant", provider="replicate")
    before_usd = _prom_sample("provider_budget_overage_usd_total", scope="tenant", provider="replicate")
    try:
        ledger = CostBudget(
            max_usd=0.50,
            tenant_id=tid,
            job_id=job_id,
            tenant_max_usd=0.05,
            provider="replicate",
        )
        res = ledger.reserve(0.04, "scene-overage", idempotency_key="overage-tenant:1")
        settled = ledger.settle(res, 0.07, provider_request_id="pred_over_1")
    finally:
        audit_logger.handlers = prev_handlers
        audit_logger.propagate = prev_propagate
        audit_logger.level = prev_level

    # Accurate ledger total is preserved and tenant overage metadata is recorded.
    assert settled.state == "settled"
    assert settled.actual_micros == 70_000
    rows = _provider_rows(tenant_id, job_id)
    assert len(rows) == 1
    assert rows[0].actual_micros == 70_000
    assert rows[0].provider_meta["cap_scope"] == "tenant"
    assert rows[0].provider_meta["cap_scopes"] == ["tenant"]
    assert rows[0].provider_meta["overage_usd"] == pytest.approx(0.02)
    assert rows[0].provider_meta["cap_exhausted"] is True
    assert rows[0].provider_meta["tenant_cap_exhausted"] is True
    assert ledger.spent_usd == pytest.approx(0.07)

    # Audit event emitted on video_studio.audit with overage details.
    audit_events = [json.loads(line) for line in stream.getvalue().splitlines()]
    overage_events = [e for e in audit_events if e.get("event") == "budget.settlement_overage"]
    assert len(overage_events) == 1
    ev = overage_events[0]
    assert ev["tenant_id"] == tenant_id
    assert ev["job_id"] == str(job_id)
    assert ev["scope"] == "tenant"
    assert ev["provider"] == "replicate"
    assert ev["reserved_usd"] == pytest.approx(0.04)
    assert ev["actual_usd"] == pytest.approx(0.07)
    assert ev["cap_usd"] == pytest.approx(0.05)
    assert ev["overage_usd"] == pytest.approx(0.02)
    assert ev["cap_exhausted"] is True

    # Prometheus overage count and USD counters incremented.
    after_count = _prom_sample("provider_budget_overages_total", scope="tenant", provider="replicate")
    after_usd = _prom_sample("provider_budget_overage_usd_total", scope="tenant", provider="replicate")
    assert after_count - before_count == pytest.approx(1.0)
    assert after_usd - before_usd == pytest.approx(0.02)

    # Tenant cap is immediately exhausted for subsequent checks, reservations, and summaries.
    assert ledger.can_afford(0.001) is False
    with pytest.raises(BudgetCapExceeded) as exc_info:
        ledger.reserve(0.001, "blocked-next", idempotency_key="overage-tenant:2")
    assert exc_info.value.scope == "tenant"

    with session_scope() as db:
        summary = budget_summary(db, Settings(_env_file=None, provider_tenant_monthly_budget_usd=0.05), tid)
    assert summary["settled_usd"] == pytest.approx(0.07)
    assert summary["remaining_tenant_usd"] == 0.0


def test_settlement_multi_scope_overage_audits_and_counts_all_scopes(database, make_tenant):
    import io
    import json
    import logging

    from video_studio.observability import JsonFormatter

    tenant_id, _ = make_tenant("overage-multi")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, "Multi Scope Overage")

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    audit_logger = logging.getLogger("video_studio.audit")
    prev_handlers, prev_propagate, prev_level = list(audit_logger.handlers), audit_logger.propagate, audit_logger.level
    audit_logger.handlers, audit_logger.propagate, audit_logger.level = [handler], False, logging.INFO

    # Use a dedicated past month clock so deployment spend from other tests does not interfere.
    from datetime import UTC, datetime

    isolated_now = datetime(2025, 4, 15, tzinfo=UTC)
    before = {
        s: _prom_sample("provider_budget_overages_total", scope=s, provider="fal")
        for s in ("job", "tenant", "deployment")
    }
    try:
        ledger = CostBudget(
            max_usd=0.05,
            tenant_id=tid,
            job_id=job_id,
            tenant_max_usd=0.06,
            deployment_max_usd=0.07,
            provider="fal",
            clock=lambda: isolated_now,
        )
        res = ledger.reserve(0.02, "clip", idempotency_key="multi-overage:1")
        ledger.settle(res, 0.10, provider_request_id="fal_over_1")
    finally:
        audit_logger.handlers = prev_handlers
        audit_logger.propagate = prev_propagate
        audit_logger.level = prev_level

    row = _provider_rows(tenant_id, job_id)[0]
    assert row.actual_micros == 100_000
    assert row.provider_meta["cap_scopes"] == ["job", "tenant", "deployment"]
    assert row.provider_meta["tenant_cap_exhausted"] is True
    assert row.provider_meta["deployment_cap_exhausted"] is True
    assert row.provider_meta["cap_overages"]["job"]["overage_usd"] == pytest.approx(0.05)
    assert row.provider_meta["cap_overages"]["tenant"]["overage_usd"] == pytest.approx(0.04)
    assert row.provider_meta["cap_overages"]["deployment"]["overage_usd"] == pytest.approx(0.03)

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    overage_scopes = [e["scope"] for e in events if e.get("event") == "budget.settlement_overage"]
    assert overage_scopes == ["job", "tenant", "deployment"]
    for s in ("job", "tenant", "deployment"):
        assert _prom_sample("provider_budget_overages_total", scope=s, provider="fal") - before[s] == pytest.approx(1.0)


def test_lock_scope_fails_closed_on_sqlite_when_caps_enabled_and_allows_when_disabled():
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from video_studio.providers.budget import BudgetConfigurationError, _lock_scope

    engine = create_engine("sqlite:///:memory:")
    AgentLedgerEntry.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def sqlite_factory():
        session = SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    tid = uuid.uuid4()
    job_id = uuid.uuid4()

    # Direct _lock_scope calls must fail closed on SQLite when caps locking is required.
    with sqlite_factory() as db:
        with pytest.raises(BudgetConfigurationError, match="require PostgreSQL") as exc_tenant:
            _lock_scope(db, tid, job_id, lock_deployment=False, require_caps_lock=True)
        assert not exc_tenant.value.retryable
        with pytest.raises(BudgetConfigurationError, match="sqlite"):
            _lock_scope(db, tid, job_id, lock_deployment=True)

    # CostBudget.reserve() with tenant or deployment caps enabled fails closed on SQLite.
    with pytest.raises(BudgetConfigurationError, match="require PostgreSQL"):
        CostBudget(1.0, tenant_id=tid, job_id=job_id, tenant_max_usd=1.0, session_factory=sqlite_factory).reserve(
            0.01, "tenant-capped"
        )
    with pytest.raises(BudgetConfigurationError, match="require PostgreSQL"):
        CostBudget(1.0, tenant_id=tid, job_id=job_id, deployment_max_usd=5.0, session_factory=sqlite_factory).reserve(
            0.01, "deployment-capped"
        )

    # SQLite IS allowed when tenant/deployment caps are explicitly disabled (None) for unit tests.
    uncapped = CostBudget(
        1.0,
        tenant_id=tid,
        job_id=job_id,
        tenant_max_usd=None,
        deployment_max_usd=None,
        session_factory=sqlite_factory,
    )
    res = uncapped.reserve(0.02, "sqlite-unit-test", idempotency_key="sqlite:ok:1")
    assert res.state == "reserved"

    # Even settle() fails closed if tenant/deployment caps are enabled on SQLite.
    capped_on_sqlite = CostBudget(
        1.0,
        tenant_id=tid,
        job_id=job_id,
        tenant_max_usd=1.0,
        session_factory=sqlite_factory,
    )
    with pytest.raises(BudgetConfigurationError, match="require PostgreSQL"):
        capped_on_sqlite.settle(res, 0.02)

    # Settling without tenant/deployment caps succeeds on SQLite.
    settled = uncapped.settle(res, 0.015)
    assert settled.state == "settled"
    assert settled.actual_micros == 15_000
    engine.dispose()


def test_past_month_summary_remaining_tenant_usd_isolated_across_months(database, make_tenant):
    from datetime import UTC, datetime

    from video_studio.config import Settings
    from video_studio.providers.budget import budget_summary

    tenant_id, _ = make_tenant("past-month-summary")
    tid = uuid.UUID(tenant_id)
    sept = datetime(2026, 9, 10, tzinfo=UTC)
    oct_ = datetime(2026, 10, 15, tzinfo=UTC)
    dec = datetime(2026, 12, 12, tzinfo=UTC)
    job_sept = _make_job(tenant_id, "Sept Job")
    job_oct_a = _make_job(tenant_id, "Oct A")
    job_oct_b = _make_job(tenant_id, "Oct B")
    job_dec = _make_job(tenant_id, "Dec Job")

    # Sept spends $0.12 (over $0.10 tenant cap), Oct spends $0.02 + $0.03 = $0.05, Dec spends $0.09.
    for jid, when, est, actual in [
        (job_sept, sept, 0.05, 0.12),
        (job_oct_a, oct_, 0.02, 0.02),
        (job_oct_b, oct_, 0.03, 0.03),
        (job_dec, dec, 0.09, 0.09),
    ]:
        ledger = CostBudget(1.0, tenant_id=tid, job_id=jid, tenant_max_usd=0.10, clock=lambda w=when: w)
        r = ledger.reserve(est, "monthly-entry")
        ledger.settle(r, actual)

    settings = Settings(_env_file=None, provider_tenant_monthly_budget_usd=0.10)
    with session_scope() as db:
        sum_sept = budget_summary(db, settings, tid, month="2026-09", now=dec)
        sum_oct_all = budget_summary(db, settings, tid, month="2026-10", now=dec)
        sum_oct_job = budget_summary(db, settings, tid, month="2026-10", job_id=job_oct_a, now=dec)
        sum_dec = budget_summary(db, settings, tid, month="2026-12", now=dec)

    assert sum_sept["settled_usd"] == pytest.approx(0.12)
    assert sum_sept["remaining_tenant_usd"] == 0.0
    assert sum_oct_all["settled_usd"] == pytest.approx(0.05)
    assert sum_oct_all["remaining_tenant_usd"] == pytest.approx(0.05)
    assert sum_oct_job["settled_usd"] == pytest.approx(0.02)
    assert sum_oct_job["remaining_tenant_usd"] == pytest.approx(0.05)
    assert sum_dec["settled_usd"] == pytest.approx(0.09)
    assert sum_dec["remaining_tenant_usd"] == pytest.approx(0.01)


@pytest.mark.parametrize("failure_mode", ["read_timeout", "connect_timeout", "missing_id"])
def test_replicate_pre_prediction_id_timeout_and_missing_id_mark_uncertain_without_repost(
    database, make_tenant, tmp_path, failure_mode
):
    tenant_id, _ = make_tenant(f"replicate-pre-id-{failure_mode}")
    tid = uuid.UUID(tenant_id)
    job_id = _make_job(tenant_id, f"Replicate {failure_mode}")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if failure_mode == "read_timeout":
            raise httpx.ReadTimeout("timed out waiting for Replicate prediction response")
        if failure_mode == "connect_timeout":
            raise httpx.ConnectTimeout("timed out connecting to Replicate")
        return httpx.Response(201, json={"status": "starting"})

    http1 = httpx.Client(transport=httpx.MockTransport(handler))
    budget1 = CostBudget(0.003, tenant_id=tid, job_id=job_id, provider="replicate")
    client1 = ReplicateClient(
        "tok", client=http1, poll_interval_s=0.0, sleep=lambda _: pytest.fail("must not blindly retry POST")
    )
    provider1 = ReplicateImageProvider(client1, budget1, price_per_image=0.003)

    with pytest.raises(ProviderError) as first_exc:
        provider1.fetch("canyon sunrise", 0, tmp_path, 1080, 1920)
    http1.close()
    assert first_exc.value.retryable is True

    rows_after_first = _provider_rows(tenant_id, job_id)
    assert len(rows_after_first) == 1
    assert rows_after_first[0].state == "uncertain"
    assert rows_after_first[0].provider_request_id is None
    assert rows_after_first[0].reserved_micros == 3000
    assert (rows_after_first[0].provider_meta or {}).get("dispatch_error")

    # A second worker retry MUST NOT blindly re-POST because Replicate does not guarantee Idempotency-Key dedupe.
    http2 = httpx.Client(transport=httpx.MockTransport(handler))
    budget2 = CostBudget(0.003, tenant_id=tid, job_id=job_id, provider="replicate")
    client2 = ReplicateClient(
        "tok", client=http2, poll_interval_s=0.0, sleep=lambda _: pytest.fail("must not blindly retry POST")
    )
    provider2 = ReplicateImageProvider(client2, budget2, price_per_image=0.003)

    with pytest.raises(ProviderError, match="reconcile before retrying") as second_exc:
        provider2.fetch("canyon sunrise", 0, tmp_path, 1080, 1920)
    http2.close()
    assert second_exc.value.retryable is False
    assert len(seen) == 1
    assert budget2.spent_usd == pytest.approx(0.003)
