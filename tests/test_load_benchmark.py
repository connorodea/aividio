"""Tests for multi-tenant queue fairness simulation, ASGI load harness, render throughput, and SLO gates."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI, Header, Response
from fastapi.responses import JSONResponse

from video_studio.load_benchmark import (
    AsgiBenchmarkRequest,
    BenchmarkNotFoundError,
    LoadBenchmarkError,
    LoadBenchmarkStore,
    QueuedJobArrival,
    SloTargets,
    WindowHttpCounts,
    compute_latency_summary,
    evaluate_slo_report,
    jains_fairness_index,
    measure_render_throughput,
    run_asgi_load_benchmark,
    simulate_queue_workload,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# (a) Quantiles, Jain's Fairness Index & Noisy-Neighbor Queue Simulation
# ---------------------------------------------------------------------------


def test_quantiles_and_jains_fairness_index_validation() -> None:
    empty = compute_latency_summary([])
    assert empty.count == 0
    assert empty.p95_ms == 0.0

    summary = compute_latency_summary([10.0, 20.0, 30.0, 40.0, 100.0])
    assert summary.count == 5
    assert summary.min_ms == 10.0
    assert summary.p50_ms == 30.0
    assert summary.p95_ms > summary.p50_ms
    assert summary.max_ms == 100.0

    assert jains_fairness_index([10.0, 10.0, 10.0, 10.0]) == pytest.approx(1.0)
    assert jains_fairness_index([0.0, 0.0, 0.0]) == pytest.approx(1.0)
    # Complete monopoly [100, 0, 0, 0] -> J = 1/4 = 0.25
    assert jains_fairness_index([100.0, 0.0, 0.0, 0.0]) == pytest.approx(0.25)

    for bad_input in ([], [-1.0, 5.0], [float("nan")], [float("inf")]):
        with pytest.raises(LoadBenchmarkError) as exc_info:
            jains_fairness_index(bad_input)
        assert exc_info.value.status_code == 422

    with pytest.raises(LoadBenchmarkError) as neg_lat:
        compute_latency_summary([12.0, -0.5])
    assert neg_lat.value.status_code == 422


def test_noisy_neighbor_burst_deficit_round_robin_vs_fifo() -> None:
    arrivals: list[QueuedJobArrival] = []
    # 1 noisy tenant submits a 40-job burst at t=0ms (1000ms render each).
    for i in range(40):
        arrivals.append(
            QueuedJobArrival(
                job_id=f"noisy-{i:02d}",
                tenant_id="tenant-noisy",
                arrival_ms=0.0,
                estimated_render_ms=1000.0,
                steady_interactive=False,
            )
        )
    # 4 steady interactive tenants submit 1 job each right behind the burst at t=10ms.
    for t_idx in range(1, 5):
        arrivals.append(
            QueuedJobArrival(
                job_id=f"steady-{t_idx}",
                tenant_id=f"tenant-steady-{t_idx}",
                arrival_ms=10.0,
                estimated_render_ms=1000.0,
                steady_interactive=True,
            )
        )

    fifo_report = simulate_queue_workload(
        arrivals,
        worker_slots=2,
        max_queue_depth=100,
        per_tenant_max_concurrent_jobs=2,
        policy="fifo",
    )
    drr_report = simulate_queue_workload(
        arrivals,
        worker_slots=2,
        max_queue_depth=100,
        per_tenant_max_concurrent_jobs=2,
        policy="deficit_round_robin",
    )

    assert fifo_report.admitted_count == 44
    assert drr_report.admitted_count == 44
    assert fifo_report.rejected_503_count == 0
    assert drr_report.rejected_503_count == 0

    # Under FIFO, steady interactive tenants wait ~20,000ms behind all 40 noisy jobs!
    assert fifo_report.steady_tenant_queue_wait.p95_ms >= 19_000.0
    # Under Deficit Round Robin, steady interactive tenants run in the first rounds (~990..1990ms)!
    assert drr_report.steady_tenant_queue_wait.p95_ms <= 2_500.0
    assert drr_report.steady_tenant_queue_wait.p95_ms < (fifo_report.steady_tenant_queue_wait.p95_ms * 0.15)

    # DRR achieves dramatically higher Jain's fairness across contended tenants than FIFO.
    assert drr_report.jains_fairness_index >= 0.80
    assert fifo_report.jains_fairness_index <= 0.30
    assert drr_report.jains_fairness_index > fifo_report.jains_fairness_index


# ---------------------------------------------------------------------------
# (b) Queue Depth Saturation (503 + Retry-After) & Per-Tenant Concurrency Cap
# ---------------------------------------------------------------------------


def test_queue_saturation_503_backpressure_and_per_tenant_concurrency_cap() -> None:
    # 2 workers + max_queue_depth=3 -> at t=0, 2 start immediately, 3 enter queue, and jobs #6..#8 reject with 503.
    burst = [
        QueuedJobArrival(
            job_id=f"sat-{i}",
            tenant_id=f"tenant-{i % 2}",
            arrival_ms=0.0,
            estimated_render_ms=2000.0,
        )
        for i in range(8)
    ]
    sat_report = simulate_queue_workload(
        burst,
        worker_slots=2,
        max_queue_depth=3,
        per_tenant_max_concurrent_jobs=2,
        policy="deficit_round_robin",
    )
    assert sat_report.admitted_count == 5
    assert sat_report.rejected_503_count == 3
    assert sat_report.max_observed_queue_depth <= 3
    assert len(sat_report.retry_after_samples_s) == 3
    assert all(r > 0.0 for r in sat_report.retry_after_samples_s)

    rejected = [o for o in sat_report.job_outcomes if not o.admitted]
    assert len(rejected) == 3
    assert all(o.status_code == 503 and (o.retry_after_seconds or 0.0) > 0.0 for o in rejected)

    # Verify per_tenant_max_concurrent_jobs=1 prevents a single tenant from occupying >1 of 4 worker slots.
    single_tenant_jobs = [
        QueuedJobArrival(
            job_id=f"cap-{i}",
            tenant_id="solo-tenant",
            arrival_ms=0.0,
            estimated_render_ms=500.0,
        )
        for i in range(4)
    ]
    capped = simulate_queue_workload(
        single_tenant_jobs,
        worker_slots=4,
        max_queue_depth=10,
        per_tenant_max_concurrent_jobs=1,
        policy="deficit_round_robin",
    )
    assert capped.max_observed_tenant_concurrency["solo-tenant"] == 1
    # Serialized on 1 slot: complete times must be 500, 1000, 1500, 2000ms.
    completes = sorted(o.complete_ms for o in capped.job_outcomes if o.complete_ms is not None)
    assert completes == [500.0, 1000.0, 1500.0, 2000.0]


# ---------------------------------------------------------------------------
# (c) Async ASGI HTTP Load Harness (20 Concurrent Simulated Users)
# ---------------------------------------------------------------------------


def test_run_asgi_load_benchmark_20_concurrent_users_and_route_normalization() -> None:
    app = FastAPI()
    tenant_hits: dict[str, int] = {}

    @app.get("/v1/projects/{project_id}")
    async def get_project(
        project_id: str,
        x_tenant_id: str = Header(default="anon"),
    ) -> Response:
        await asyncio.sleep(0.002)
        count = tenant_hits.get(x_tenant_id, 0) + 1
        tenant_hits[x_tenant_id] = count
        if x_tenant_id == "tenant-throttled" and count > 1:
            return JSONResponse(
                status_code=429,
                content={"detail": "rate limit exceeded"},
                headers={"Retry-After": "0.01"},
            )
        return JSONResponse(status_code=200, content={"id": project_id, "tenant": x_tenant_id})

    @app.post("/v1/jobs")
    async def submit_job(
        mode: str = "ok",
        x_tenant_id: str = Header(default="anon"),
    ) -> Response:
        await asyncio.sleep(0.002)
        if mode == "saturated":
            return JSONResponse(
                status_code=503,
                content={"detail": "queue saturated"},
                headers={"Retry-After": "2"},
            )
        if mode == "boom":
            return JSONResponse(status_code=500, content={"detail": "internal failure"})
        return JSONResponse(status_code=202, content={"queued": True, "tenant": x_tenant_id})

    requests: list[AsgiBenchmarkRequest] = []
    # 18 normal interactive tenants + 1 throttled tenant + saturated/error probes = 20 distinct tenants!
    for u in range(18):
        uid_hex = f"{u + 1:012x}"
        raw_uuid = f"550e8400-e29b-41d4-a716-{uid_hex}"
        tid = f"tenant-user-{u:02d}"
        requests.append(
            AsgiBenchmarkRequest(
                tenant_id=tid,
                method="GET",
                path=f"/v1/projects/{raw_uuid}",
                headers={"X-Tenant-Id": tid},
            )
        )
    for k in range(3):
        requests.append(
            AsgiBenchmarkRequest(
                tenant_id="tenant-throttled",
                method="GET",
                path=f"/v1/projects/550e8400-e29b-41d4-a716-99999999990{k}",
                headers={"X-Tenant-Id": "tenant-throttled"},
            )
        )
    requests.append(
        AsgiBenchmarkRequest(
            tenant_id="tenant-burst",
            method="POST",
            path="/v1/jobs?mode=saturated",
            route_template="POST /v1/jobs",
            headers={"X-Tenant-Id": "tenant-burst"},
        )
    )
    requests.append(
        AsgiBenchmarkRequest(
            tenant_id="tenant-burst",
            method="POST",
            path="/v1/jobs?mode=boom",
            route_template="POST /v1/jobs",
            headers={"X-Tenant-Id": "tenant-burst"},
        )
    )
    requests.append(
        AsgiBenchmarkRequest(
            tenant_id="tenant-burst",
            method="POST",
            path="/v1/jobs?mode=ok",
            route_template="POST /v1/jobs",
            headers={"X-Tenant-Id": "tenant-burst"},
        )
    )

    report = asyncio.run(
        run_asgi_load_benchmark(
            app,
            requests,
            concurrency=20,
            honor_retry_after=False,
        )
    )

    assert report.total_requests == 24
    assert report.status_2xx == 20  # 18 normal GETs + 1st throttled GET + 1 ok POST
    assert report.status_429 == 2
    assert report.status_503 == 1
    assert report.status_5xx == 1
    assert report.requests_per_second > 0.0
    assert report.read_latency.count == 21

    # Route keys MUST normalize raw UUIDs to `{id}` so cardinality never explodes!
    assert "GET /v1/projects/{id}" in report.per_route
    assert "POST /v1/jobs" in report.per_route
    for route_key in report.per_route:
        assert "550e8400" not in route_key

    proj_stats = report.per_route["GET /v1/projects/{id}"]
    assert proj_stats.status_429 == 2
    assert len(proj_stats.retry_after_samples_s) == 2

    # Verify honor_retry_after=True backs off on 429 and records retried_429_count.
    flaky_calls = 0

    @app.get("/v1/retry-probe")
    async def retry_probe() -> Response:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls == 1:
            return JSONResponse(status_code=429, content={"retry": 1}, headers={"Retry-After": "0.005"})
        return JSONResponse(status_code=200, content={"ok": True})

    retry_report = asyncio.run(
        run_asgi_load_benchmark(
            app,
            [AsgiBenchmarkRequest(tenant_id="t-retry", method="GET", path="/v1/retry-probe")],
            concurrency=2,
            honor_retry_after=True,
            max_429_retries=1,
        )
    )
    assert retry_report.retried_429_count == 1
    assert retry_report.status_429 == 1
    assert retry_report.status_2xx == 1


# ---------------------------------------------------------------------------
# (d) Real Host Render Throughput Probe (1080x1920@30fps H.264+AAC MP4)
# ---------------------------------------------------------------------------


@pytest.mark.render
def test_measure_render_throughput_real_1080x1920_mp4(tmp_path: Path) -> None:
    out_mp4 = tmp_path / "bench_output.mp4"
    probe_report = measure_render_throughput(
        out_mp4,
        duration_ms=1000,
    )
    assert out_mp4.is_file()
    assert probe_report.width == 1080
    assert probe_report.height == 1920
    assert probe_report.fps == 30
    assert probe_report.video_codec == "h264"
    assert probe_report.audio_codec == "aac"
    assert abs(probe_report.video_duration_ms - 1000) <= 150
    assert probe_report.render_ms > 0.0
    assert probe_report.realtime_factor > 0.0
    assert probe_report.ms_per_video_second > 0.0
    assert probe_report.size_bytes > 1024
    assert probe_report.bitrate_kbps > 0.0


# ---------------------------------------------------------------------------
# (e) SLO & Multi-Window Burn-Rate Gate + SQLite WAL Store Isolation
# ---------------------------------------------------------------------------


def test_slo_evaluation_429_immunity_burn_rates_and_store_404_isolation(tmp_path: Path) -> None:
    targets = SloTargets(
        availability_target=0.995,  # 0.5% error budget
        read_p95_ms_max=200.0,
        queue_wait_p95_ms_max=3000.0,
        render_ms_per_video_second_max=20_000.0,
        jains_fairness_min=0.75,
        fast_burn_threshold=14.4,
        slow_burn_threshold=6.0,
    )
    now = datetime(2026, 11, 11, 20, 15, 0, tzinfo=UTC)

    # 1) Heavy 429 rate-limiting with ZERO 5xx must keep availability == 1.0 and PASS!
    healthy_verdict = evaluate_slo_report(
        targets,
        scope_id="org-alpha",
        benchmark_id="bench_healthy_01",
        http_counts=WindowHttpCounts(total_requests=2000, status_429=800, status_5xx=0),
        read_p95_ms=42.5,
        queue_wait_p95_ms=1250.0,
        render_ms_per_video_second=1850.0,
        jains_fairness=0.88,
        now=now,
    )
    assert healthy_verdict.passed is True
    assert healthy_verdict.availability == pytest.approx(1.0)
    assert healthy_verdict.short_window_burn_rate == pytest.approx(0.0)
    assert healthy_verdict.fast_burn_page is False
    assert healthy_verdict.slow_burn_ticket is False
    assert healthy_verdict.violations == ()

    # 2) Fast-burn page: 10% 5xx error rate against 0.5% budget -> burn_rate = 20.0 >= 14.4!
    fast_burn = evaluate_slo_report(
        targets,
        scope_id="org-alpha",
        benchmark_id="bench_fast_burn_02",
        http_counts=WindowHttpCounts(total_requests=1000, status_429=0, status_5xx=100),
        short_window=WindowHttpCounts(total_requests=200, status_429=0, status_5xx=20),
        long_window=WindowHttpCounts(total_requests=1000, status_429=0, status_5xx=80),
        read_p95_ms=45.0,
        queue_wait_p95_ms=1200.0,
        render_ms_per_video_second=1800.0,
        jains_fairness=0.90,
        now=now,
    )
    assert fast_burn.passed is False
    assert fast_burn.short_window_burn_rate == pytest.approx(20.0)
    assert fast_burn.long_window_burn_rate == pytest.approx(16.0)
    assert fast_burn.fast_burn_page is True
    assert any("fast_burn" in v for v in fast_burn.violations)

    # 2b) Slow-burn ticket: 4% 5xx error rate against 0.5% budget -> burn_rate = 8.0x (>= 6.0, < 14.4).
    slow_burn = evaluate_slo_report(
        targets,
        scope_id="org-alpha",
        benchmark_id="bench_slow_burn_02b",
        http_counts=WindowHttpCounts(total_requests=1000, status_429=0, status_5xx=40),
        read_p95_ms=45.0,
        queue_wait_p95_ms=1200.0,
        render_ms_per_video_second=1800.0,
        jains_fairness=0.90,
        now=now,
    )
    assert slow_burn.passed is False
    assert slow_burn.short_window_burn_rate == pytest.approx(8.0)
    assert slow_burn.fast_burn_page is False
    assert slow_burn.slow_burn_ticket is True
    assert any("slow_burn" in v for v in slow_burn.violations)

    # 3) Latency p95 & fairness floor violations without 5xx errors.
    latency_fail = evaluate_slo_report(
        targets,
        scope_id="org-alpha",
        benchmark_id="bench_lat_fail_03",
        http_counts=WindowHttpCounts(total_requests=500, status_429=0, status_5xx=0),
        read_p95_ms=310.0,
        queue_wait_p95_ms=9500.0,
        render_ms_per_video_second=1900.0,
        jains_fairness=0.25,
        now=now,
    )
    assert latency_fail.passed is False
    assert fast_burn.fast_burn_page is True
    assert latency_fail.fast_burn_page is False
    assert len(latency_fail.violations) == 3

    # 4) SQLite WAL LoadBenchmarkStore persistence & strict cross-scope 404 isolation!
    store = LoadBenchmarkStore(tmp_path / "benchmarks.sqlite3")
    try:
        saved = store.save_benchmark_record(healthy_verdict)
        loaded = store.get_benchmark_record("org-alpha", "bench_healthy_01")
        assert loaded.verdict == healthy_verdict
        assert saved == loaded

        # Cross-scope read & delete MUST raise 404 BenchmarkNotFoundError!
        with pytest.raises(BenchmarkNotFoundError) as cross_read:
            store.get_benchmark_record("org-beta", "bench_healthy_01")
        assert cross_read.value.status_code == 404

        with pytest.raises(BenchmarkNotFoundError) as cross_del:
            store.delete_benchmark_record("org-beta", "bench_healthy_01")
        assert cross_del.value.status_code == 404

        with pytest.raises(BenchmarkNotFoundError) as missing_read:
            store.get_benchmark_record("org-alpha", "bench_unknown")
        assert missing_read.value.status_code == 404

        assert len(store.list_benchmark_records("org-beta")) == 0
        assert len(store.list_benchmark_records("org-alpha")) == 1

        store.delete_benchmark_record("org-alpha", "bench_healthy_01")
        with pytest.raises(BenchmarkNotFoundError):
            store.get_benchmark_record("org-alpha", "bench_healthy_01")
    finally:
        store.close()


def test_import_and_invariant_boundaries_on_load_benchmark() -> None:
    import ast
    import sys

    mod_path = REPO_ROOT / "src" / "video_studio" / "load_benchmark.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"__future__", "pydantic", "httpx", "video_studio"}
    forbidden_vs_submodules = {"video_studio.quotas", "video_studio.db", "video_studio.anim"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                assert root in allowed_roots, f"Disallowed import {alias.name}"
                assert alias.name not in forbidden_vs_submodules
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            assert root in allowed_roots, f"Disallowed from-import {node.module}"
            for banned in forbidden_vs_submodules:
                assert not node.module.startswith(banned), f"Forbidden module {node.module}"
