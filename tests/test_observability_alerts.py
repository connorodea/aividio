"""Tests for budget, queue, worker supervisor, and container memory Prometheus metrics and alert rules."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from video_studio import jobs, observability, observability_metrics, worker
from video_studio.config import Settings, get_settings
from video_studio.db import AgentLedgerEntry, Job, JobStatus, session_scope, utcnow

ROOT = Path(__file__).resolve().parents[1]
APP_ALERTS_PATH = ROOT / "deploy" / "prometheus" / "alerts.yml"
SERVER_RULES_PATH = ROOT / "deploy" / "server" / "monitoring" / "rules.yml"
CONTAINER_METRICS_SCRIPT = ROOT / "deploy" / "server" / "vs-container-metrics.sh"
OPERATIONS_DOC = ROOT / "docs" / "OPERATIONS.md"

_DURATION_RE = re.compile(r"^(?:\d+(?:ms|s|m|h|d|w|y))+$")
_VALID_SEVERITIES = {"page", "ticket", "warning", "critical", "heartbeat"}


class _FakeRedisPipeline:
    def __init__(self, store: _FakeRedis) -> None:
        self._store = store
        self._ops: list[tuple[str, str]] = []

    def llen(self, key: str) -> _FakeRedisPipeline:
        self._ops.append(("llen", key))
        return self

    def hgetall(self, key: str) -> _FakeRedisPipeline:
        self._ops.append(("hgetall", key))
        return self

    def execute(self) -> list[Any]:
        out: list[Any] = []
        for op, key in self._ops:
            if op == "llen":
                out.append(self._store.lists.get(key, 0))
            elif op == "hgetall":
                out.append(dict(self._store.hashes.get(key, {})))
        return out


class _FakeRedis:
    def __init__(
        self, lists: dict[str, int] | None = None, hashes: dict[str, dict[bytes, bytes]] | None = None
    ) -> None:
        self.lists: dict[str, int] = dict(lists or {})
        self.hashes: dict[str, dict[bytes, bytes]] = {k: dict(v) for k, v in (hashes or {}).items()}

    def hset(self, key: str, field: str, value: str) -> int:
        bucket = self.hashes.setdefault(key, {})
        bucket[field.encode("utf-8")] = value.encode("utf-8")
        return 1

    def pipeline(self, transaction: bool = False) -> _FakeRedisPipeline:
        return _FakeRedisPipeline(self)


class _FailingRedis:
    def hset(self, *_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("redis unreachable")

    def pipeline(self, *_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("redis unreachable")


def _assert_balanced_promql(expr: str, alert_name: str) -> None:
    """Validate bracket/quote balance and range-vector duration syntax for a PromQL expression."""
    assert expr and expr.strip(), f"{alert_name}: empty expr"
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    in_quote: str | None = None
    escaped = False
    for ch in expr:
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote != "`":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            assert stack and stack[-1] == pairs[ch], f"{alert_name}: unbalanced {ch!r} in {expr!r}"
            stack.pop()
    assert in_quote is None, f"{alert_name}: unterminated string literal in {expr!r}"
    assert not stack, f"{alert_name}: unclosed delimiters {stack!r} in {expr!r}"

    for range_lit in re.findall(r"\[([^\]]+)\]", expr):
        cleaned = range_lit.strip()
        # Handle subquery syntax like [15m:1m]
        for part in cleaned.split(":"):
            if part:
                assert _DURATION_RE.fullmatch(part), f"{alert_name}: invalid PromQL duration [{range_lit}]"


def _parse_prometheus_families(text: str) -> dict[str, list[tuple[str, float]]]:
    """Parse Prometheus text exposition 0.0.4 and assert every metric family has a single TYPE header."""
    seen_types: set[str] = set()
    samples: dict[str, list[tuple[str, float]]] = {}
    for line in text.splitlines():
        if not line or line.startswith("# HELP "):
            continue
        if line.startswith("# TYPE "):
            parts = line.split()
            assert len(parts) == 4, f"malformed TYPE line: {line!r}"
            name, family = parts[2], parts[3]
            assert family in {"counter", "gauge", "histogram", "summary", "untyped"}
            assert name not in seen_types, f"duplicate # TYPE block for metric {name}"
            seen_types.add(name)
            samples.setdefault(name, [])
            continue
        assert not line.startswith("#"), f"unexpected comment line: {line!r}"
        metric_part, raw_val = line.rsplit(" ", 1)
        val = float(raw_val)
        if "{" in metric_part:
            name, labels = metric_part.split("{", 1)
            labels = "{" + labels
        else:
            name, labels = metric_part, ""
        samples.setdefault(name, []).append((labels, val))
    return samples


# --------------------------------------------------------------------- bounded labels & helpers


def test_provider_label_normalization_is_strictly_bounded():
    assert observability_metrics.normalize_provider_label("replicate") == "replicate"
    assert observability_metrics.normalize_provider_label("FAL") == "fal"
    assert observability_metrics.normalize_provider_label("fal-ai") == "fal"
    assert observability_metrics.normalize_provider_label("openrouter") == "openrouter"
    assert observability_metrics.normalize_provider_label("anthropic/claude-3-5-sonnet") == "anthropic"
    assert observability_metrics.normalize_provider_label("claude-3-7-sonnet") == "anthropic"
    assert observability_metrics.normalize_provider_label("openai/gpt-4o-mini") == "openai"
    assert observability_metrics.normalize_provider_label("google/gemini-2.5-pro") == "google"
    assert observability_metrics.normalize_provider_label("fish-audio") == "fish_audio"
    assert observability_metrics.normalize_provider_label("deepgram") == "deepgram"
    assert observability_metrics.normalize_provider_label(None, entry_kind="agent") == "agent"
    assert observability_metrics.normalize_provider_label(None, entry_kind="provider") == "other"

    # High-cardinality or untrusted inputs must ALWAYS collapse into "other".
    for bad in (
        str(uuid.uuid4()),
        "tenant-12345678",
        "https://api.replicate.com/v1/predictions?token=secret",
        "custom-unknown-vendor/model-v99",
        "",
    ):
        normalized = observability_metrics.normalize_provider_label(bad)
        assert normalized == "other"
        assert normalized in observability_metrics.KNOWN_BUDGET_PROVIDERS


def test_queue_depth_rejects_unbounded_queue_names():
    for q in observability_metrics.CELERY_QUEUES:
        observability_metrics.set_queue_depth(q, 3)
    with pytest.raises(ValueError, match="unsupported queue label"):
        observability_metrics.set_queue_depth("tenant-123-queue", 1)


def test_sync_counter_floor_and_sync_gauge_max_are_monotonic():
    reg = observability.Registry()
    counter = reg.counter("test_monotonic_total", "Test counter.", ("provider",))
    gauge = reg.gauge("test_ts_seconds", "Test gauge.", ("loop",))

    observability_metrics.sync_counter_floor(counter, 1.5, provider="replicate")
    observability_metrics.sync_counter_floor(counter, 0.5, provider="replicate")
    observability_metrics.sync_counter_floor(counter, 2.25, provider="replicate")
    assert 'test_monotonic_total{provider="replicate"} 2.25\n' in reg.render()

    observability_metrics.sync_gauge_max(gauge, 1000.0, loop="reaper")
    observability_metrics.sync_gauge_max(gauge, 900.0, loop="reaper")
    observability_metrics.sync_gauge_max(gauge, 1200.5, loop="reaper")
    assert 'test_ts_seconds{loop="reaper"} 1200.5\n' in reg.render()


def test_redis_queue_depth_and_supervisor_heartbeat_bridge():
    fake = _FakeRedis(
        lists={"render": 12, "fast": 4, "publish": 2},
        hashes={
            observability_metrics.WORKER_LOOP_REDIS_KEY: {
                b"reaper": b"1760000123.5",
                b"webhook": b"1760000456.0",
                b"untrusted-tenant-loop": b"9999999999.0",
            }
        },
    )
    now = time.time() + 10.0
    observability_metrics.publish_worker_loop_heartbeat("agent-schedules", now, redis_client=fake)
    # Unknown loop names must not be persisted into Redis.
    observability_metrics.publish_worker_loop_heartbeat("evil-random-loop", now, redis_client=fake)
    assert b"evil-random-loop" not in fake.hashes[observability_metrics.WORKER_LOOP_REDIS_KEY]

    observability_metrics._refresh_redis_metrics(Settings(celery_eager=False), redis_client=fake)
    rendered = observability.render_prometheus()
    assert 'vs_queue_depth{queue="render"} 12\n' in rendered
    assert 'vs_queue_depth{queue="fast"} 4\n' in rendered
    assert 'vs_queue_depth{queue="publish"} 2\n' in rendered
    assert 'worker_loop_last_run_timestamp_seconds{loop="agent-schedules"}' in rendered
    assert "untrusted-tenant-loop" not in rendered

    # Failing Redis must degrade cleanly without raising.
    failing = _FailingRedis()
    observability_metrics.publish_worker_loop_heartbeat("reaper", now, redis_client=failing)
    observability_metrics._refresh_redis_metrics(Settings(celery_eager=False), redis_client=failing)


def test_worker_supervise_publishes_heartbeat_hook(monkeypatch):
    published: list[tuple[str, float]] = []
    monkeypatch.setattr(
        observability_metrics,
        "publish_worker_loop_heartbeat",
        lambda name, ts, **_kw: published.append((name, ts)),
    )
    worker.supervise("reaper", lambda: None, 0, passes=1)
    assert len(published) == 1
    assert published[0][0] == "reaper"
    assert published[0][1] > 0


# --------------------------------------------------------------------- GET /metrics DB integration


@pytest.mark.db
def test_metrics_endpoint_exposes_budget_queue_deferred_and_supervisor_metrics(client, make_tenant, monkeypatch):
    tid_a, _ = make_tenant("obs-a", plan="free")
    tid_b, _ = make_tenant("obs-b", plan="free")

    # Seed settled spend, an overage, uncertain entries, and deferred jobs across two tenants.
    with session_scope() as db:
        db.add_all(
            [
                AgentLedgerEntry(
                    entry_kind="provider",
                    tenant_id=uuid.UUID(tid_a),
                    state="settled",
                    provider="replicate",
                    model="flux",
                    price_version="v1",
                    reserved_micros=2_000_000,
                    actual_micros=1_500_000,
                    provider_meta={"cap_overage": "exceeded job cap", "cap_scope": "job"},
                ),
                AgentLedgerEntry(
                    entry_kind="provider",
                    tenant_id=uuid.UUID(tid_b),
                    state="settled",
                    provider="anthropic/claude-3-5-sonnet",
                    model="anthropic/claude-3-5-sonnet",
                    price_version="v1",
                    reserved_micros=1_000_000,
                    actual_micros=750_000,
                ),
                AgentLedgerEntry(
                    entry_kind="provider",
                    tenant_id=uuid.UUID(tid_a),
                    state="settled",
                    provider=f"https://bad.test/{tid_a[:12]}",
                    model="mystery",
                    price_version="v1",
                    reserved_micros=500_000,
                    actual_micros=250_000,
                ),
                AgentLedgerEntry(
                    entry_kind="provider",
                    tenant_id=uuid.UUID(tid_a),
                    state="uncertain",
                    provider="fal",
                    model="kling",
                    price_version="v1",
                    reserved_micros=3_000_000,
                ),
                AgentLedgerEntry(
                    entry_kind="agent",
                    tenant_id=uuid.UUID(tid_b),
                    state="uncertain",
                    provider=None,
                    model="claude-sonnet",
                    price_version="v1",
                    reserved_micros=500_000,
                ),
            ]
        )
        running = Job(
            tenant_id=uuid.UUID(tid_a),
            topic="running slot",
            status=JobStatus.RUNNING,
            started_at=utcnow(),
            heartbeat_at=utcnow(),
        )
        waiting = Job(
            tenant_id=uuid.UUID(tid_a),
            topic="deferred slot",
            status=JobStatus.QUEUED,
            options={jobs.DEFER_COUNT_KEY: 4},
        )
        db.add_all([running, waiting])
        db.flush()
        waiting_id = waiting.id

    # Exercise live JobDeferred increment via jobs.claim().
    with pytest.raises(jobs.JobDeferred):
        jobs.claim(waiting_id)

    monkeypatch.setenv("VS_METRICS_TOKEN", "obs-alerts-token")
    get_settings.cache_clear()
    try:
        res = client.get("/metrics", headers={"Authorization": "Bearer obs-alerts-token"})
    finally:
        monkeypatch.delenv("VS_METRICS_TOKEN")
        get_settings.cache_clear()

    assert res.status_code == 200
    text = res.text
    families = _parse_prometheus_families(text)

    # Bounded-cardinality check: raw tenant/job UUIDs and URLs must NEVER leak into /metrics.
    assert tid_a not in text
    assert tid_b not in text
    assert str(waiting_id) not in text
    assert "bad.test" not in text

    # Budget settled USD by bounded provider label.
    settled = dict(families["vs_budget_settled_usd_total"])
    assert settled['{provider="replicate"}'] >= 1.5
    assert settled['{provider="anthropic"}'] >= 0.75
    assert settled['{provider="other"}'] >= 0.25
    for label_str in settled:
        match = re.fullmatch(r'\{provider="([^"]+)"\}', label_str)
        assert match is not None and match.group(1) in observability_metrics.KNOWN_BUDGET_PROVIDERS

    # Uncertain entries gauge, settlement overage counter, deferred jobs counter.
    assert dict(families["vs_budget_uncertain_entries"])[""] >= 2
    assert dict(families["vs_budget_overage_total"])[""] >= 1
    assert dict(families["vs_jobs_deferred_total"])[""] >= 5

    # Per-queue depth gauges strictly bounded to render, fast, publish.
    queues = dict(families["vs_queue_depth"])
    assert set(queues) == {'{queue="render"}', '{queue="fast"}', '{queue="publish"}'}


# --------------------------------------------------------------------- Prometheus rule YAML validation


def test_prometheus_alert_rule_files_are_valid_yaml_and_promql():
    seen_alerts: set[str] = set()
    by_file: dict[Path, dict[str, dict[str, Any]]] = {}

    for path in (APP_ALERTS_PATH, SERVER_RULES_PATH):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict) and isinstance(doc.get("groups"), list), f"{path}: missing groups list"
        seen_groups: set[str] = set()
        alerts_map: dict[str, dict[str, Any]] = {}
        for group in doc["groups"]:
            gname = group.get("name")
            assert isinstance(gname, str) and gname, f"{path}: group missing name"
            assert gname not in seen_groups, f"{path}: duplicate group {gname}"
            seen_groups.add(gname)
            if "interval" in group:
                assert _DURATION_RE.fullmatch(str(group["interval"])), f"{path}:{gname}: invalid interval"
            rules = group.get("rules")
            assert isinstance(rules, list) and rules, f"{path}:{gname}: empty rules"
            for rule in rules:
                name = rule.get("alert")
                assert isinstance(name, str) and name, f"{path}:{gname}: rule missing alert name"
                assert name not in seen_alerts, f"duplicate alert name across rule files: {name}"
                seen_alerts.add(name)
                alerts_map[name] = rule

                _assert_balanced_promql(str(rule.get("expr", "")), name)
                if "for" in rule:
                    assert _DURATION_RE.fullmatch(str(rule["for"])), f"{name}: invalid for duration {rule['for']!r}"

                labels = rule.get("labels")
                assert isinstance(labels, dict) and labels.get("severity") in _VALID_SEVERITIES, (
                    f"{name}: invalid severity {labels!r}"
                )
                annotations = rule.get("annotations")
                assert isinstance(annotations, dict), f"{name}: missing annotations"
                assert annotations.get("summary"), f"{name}: missing summary"
                assert annotations.get("description"), f"{name}: missing description"
                if name != "Watchdog":
                    assert annotations.get("runbook"), f"{name}: missing runbook annotation"
                for field, text in annotations.items():
                    s = str(text)
                    assert s.count("{{") == s.count("}}"), f"{name}.{field}: unbalanced Go template braces"
        by_file[path] = alerts_map

    # Verify required app alerts exist and target the right metrics.
    app_alerts = by_file[APP_ALERTS_PATH]
    for required in (
        "APIDown",
        "High5xxRate",
        "SlowRequests",
        "QueueBacklog",
        "JobsFailing",
        "NoWorkers",
        "WorkerSupervisorStale",
        "DeferredJobStarvation",
        "CeleryQueueStarvation",
        "BudgetUncertainBacklog",
        "BudgetBurnSpike",
        "BudgetCapOverage",
    ):
        assert required in app_alerts, f"missing expected app alert {required}"

    assert "worker_loop_last_run_timestamp_seconds" in app_alerts["WorkerSupervisorStale"]["expr"]
    assert "300" in app_alerts["WorkerSupervisorStale"]["expr"]
    assert "vs_budget_uncertain_entries" in app_alerts["BudgetUncertainBacklog"]["expr"]
    assert "vs_budget_settled_usd_total" in app_alerts["BudgetBurnSpike"]["expr"]
    assert "vs_budget_overage_total" in app_alerts["BudgetCapOverage"]["expr"]
    assert "vs_jobs_deferred_total" in app_alerts["DeferredJobStarvation"]["expr"]
    assert "vs_queue_depth" in app_alerts["CeleryQueueStarvation"]["expr"]

    # Verify container memory headroom alert exists in deploy/server/monitoring/rules.yml.
    server_alerts = by_file[SERVER_RULES_PATH]
    assert "WorkerMemoryNearLimit" in server_alerts
    mem_expr = server_alerts["WorkerMemoryNearLimit"]["expr"]
    assert "vs_container_memory_usage_bytes" in mem_expr
    assert "vs_container_memory_limit_bytes" in mem_expr
    assert "0.85" in mem_expr
    assert "worker" in mem_expr

    # If promtool is installed locally, also run official Prometheus rule validation.
    promtool = shutil.which("promtool")
    if promtool:
        for path in (APP_ALERTS_PATH, SERVER_RULES_PATH):
            proc = subprocess.run([promtool, "check", "rules", str(path)], capture_output=True, text=True, check=False)
            assert proc.returncode == 0, f"promtool failed on {path}:\n{proc.stdout}\n{proc.stderr}"


# --------------------------------------------------------------------- vs-container-metrics.sh & runbook


def test_container_metrics_script_emits_memory_usage_and_limit_bytes(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
if [[ "$1" == "stats" ]]; then
  printf 'video-studio-worker-1\t2.5GiB / 2.93GiB\\n'
  printf 'video-studio-worker-fast-1\t450MiB / 500MiB\\n'
  printf 'video-studio-api-1\t200MB / 1GB\\n'
  exit 0
fi
if [[ "$1" == "inspect" ]]; then
  name="${!#}"
  case "$name" in
    video-studio-worker-1) echo "true 0 healthy 3145728000" ;;
    video-studio-worker-fast-1) echo "true 1 healthy 524288000" ;;
    video-studio-api-1) echo "true 0 healthy 0" ;;
    *) exit 1 ;;
  esac
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    out_dir = tmp_path / "textfile"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "VS_TEXTFILE_DIR": str(out_dir),
        "VS_SKIP_REBOOT_METRIC": "1",
    }
    proc = subprocess.run(
        ["bash", str(CONTAINER_METRICS_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"script failed: {proc.stderr}"

    prom = (out_dir / "vs_containers.prom").read_text(encoding="utf-8")
    families = _parse_prometheus_families(prom)

    usage = dict(families["vs_container_memory_usage_bytes"])
    limit = dict(families["vs_container_memory_limit_bytes"])
    running = dict(families["vs_container_running"])

    assert running['{service="worker"}'] == 1
    assert usage['{service="worker"}'] == 2_684_354_560  # 2.5 GiB
    assert limit['{service="worker"}'] == 3_145_728_000  # 3000 MiB from .HostConfig.Memory
    assert usage['{service="worker"}'] / limit['{service="worker"}'] > 0.85

    assert usage['{service="worker-fast"}'] == 471_859_200  # 450 MiB
    assert limit['{service="worker-fast"}'] == 524_288_000  # 500 MiB
    assert usage['{service="worker-fast"}'] / limit['{service="worker-fast"}'] > 0.85

    # When .HostConfig.Memory is 0, limit falls back to parsed docker stats right-hand value (1GB = 1e9).
    assert usage['{service="api"}'] == 200_000_000
    assert limit['{service="api"}'] == 1_000_000_000

    # Missing containers report 0 cleanly.
    assert running['{service="web"}'] == 0
    assert usage['{service="web"}'] == 0
    assert limit['{service="web"}'] == 0


def test_operations_runbook_documents_every_new_alert():
    doc = OPERATIONS_DOC.read_text(encoding="utf-8")
    for alert in (
        "WorkerSupervisorStale",
        "DeferredJobStarvation",
        "CeleryQueueStarvation",
        "BudgetUncertainBacklog",
        "BudgetBurnSpike",
        "BudgetCapOverage",
        "WorkerMemoryNearLimit",
    ):
        assert f"**{alert}**" in doc, f"docs/OPERATIONS.md missing triage entry for {alert}"
