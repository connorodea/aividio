"""Tests for GET /v1/jobs/{id}/events SSE, Redis stream/pub-sub, opt-in job.stage webhooks, and Client.job_events()."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import socket
import threading
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
import redis
from fastapi import Header, HTTPException, Request
from fastapi.testclient import TestClient

from video_studio import api, job_events, jobs, webhooks
from video_studio.client import Client, ClientConfig, ClientError
from video_studio.config import get_settings
from video_studio.db import ApiKey, Job, JobStatus, WebhookSecret, get_session


class _InMemoryRedisBroker:
    """In-memory Redis stream + pub/sub backend mimicking redis-py sync and redis.asyncio clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self._ttls: dict[str, int] = {}
        self._seq: int = 0
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict]]]] = {}

    def xadd(self, key: str, fields: dict[str, str], *, maxlen: int | None = None, approximate: bool = False) -> str:
        with self._lock:
            self._seq += 1
            sid = f"{int(time.time() * 1000)}-{self._seq}"
            entries = self._streams.setdefault(key, [])
            entries.append((sid, {k: str(v) for k, v in fields.items()}))
            if maxlen is not None and len(entries) > maxlen:
                del entries[: len(entries) - maxlen]
            return sid

    def expire(self, key: str, ttl: int) -> bool:
        with self._lock:
            self._ttls[key] = ttl
            return True

    def xrange(self, key: str, min: str = "-", max: str = "+") -> list[tuple[str, dict[str, str]]]:
        with self._lock:
            entries = list(self._streams.get(key, []))
        min_t = None if min == "-" else job_events.parse_stream_id(min)
        max_t = None if max == "+" else job_events.parse_stream_id(max)
        out = []
        for sid, fields in entries:
            cur = job_events.parse_stream_id(sid)
            if cur is None:
                continue
            if min_t is not None and cur < min_t:
                continue
            if max_t is not None and cur > max_t:
                continue
            out.append((sid, dict(fields)))
        return out

    def xrevrange(
        self, key: str, max: str = "+", min: str = "-", count: int | None = None
    ) -> list[tuple[str, dict[str, str]]]:
        items = list(reversed(self.xrange(key, min=min, max=max)))
        return items[:count] if count is not None else items

    def publish(self, channel: str, message: str) -> int:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
        payload = {"type": "message", "channel": channel, "data": message}
        for loop, queue in subs:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, payload)
        return len(subs)

    def register(self, channel: str, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict]) -> None:
        with self._lock:
            self._subscribers.setdefault(channel, []).append((loop, queue))

    def unregister(self, channel: str, queue: asyncio.Queue[dict]) -> None:
        with self._lock:
            subs = self._subscribers.get(channel, [])
            self._subscribers[channel] = [(lp, q) for lp, q in subs if q is not queue]

    def async_client(self) -> _FakeAsyncRedis:
        return _FakeAsyncRedis(self)


class _FakeAsyncPubSub:
    def __init__(self, broker: _InMemoryRedisBroker) -> None:
        self._broker = broker
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        self._channels: set[str] = set()

    async def subscribe(self, channel: str) -> None:
        loop = asyncio.get_running_loop()
        self._channels.add(channel)
        self._broker.register(channel, loop, self._queue)

    async def unsubscribe(self, channel: str) -> None:
        self._channels.discard(channel)
        self._broker.unregister(channel, self._queue)

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.0) -> dict | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout or 0.01)
        except TimeoutError:
            return None

    async def aclose(self) -> None:
        for ch in list(self._channels):
            self._broker.unregister(ch, self._queue)
        self._channels.clear()


class _FakeAsyncRedis:
    def __init__(self, broker: _InMemoryRedisBroker) -> None:
        self._broker = broker

    def pubsub(self) -> _FakeAsyncPubSub:
        return _FakeAsyncPubSub(self._broker)

    async def xrange(self, key: str, min: str = "-", max: str = "+") -> list[tuple[str, dict[str, str]]]:
        return self._broker.xrange(key, min=min, max=max)

    async def xrevrange(
        self, key: str, max: str = "+", min: str = "-", count: int | None = None
    ) -> list[tuple[str, dict[str, str]]]:
        return self._broker.xrevrange(key, max=max, min=min, count=count)

    async def aclose(self) -> None:
        return None


def _parse_sse_text(raw: str) -> tuple[list[dict], int]:
    """Parse raw SSE text into (events, heartbeat_count)."""
    events: list[dict] = []
    heartbeats = 0
    eid: str | None = None
    etype: str | None = None
    data_lines: list[str] = []
    for line in raw.splitlines():
        if line == "":
            if data_lines:
                payload = json.loads("\n".join(data_lines))
                events.append({"id": eid, "event": etype, "data": payload})
            eid, etype, data_lines = None, None, []
            continue
        if line.startswith(":"):
            heartbeats += 1
            continue
        field, _, val = line.partition(":")
        val = val[1:] if val.startswith(" ") else val
        if field == "id":
            eid = val
        elif field == "event":
            etype = val
        elif field == "data":
            data_lines.append(val)
    return events, heartbeats


@pytest.fixture
def fake_redis(monkeypatch):
    broker = _InMemoryRedisBroker()
    monkeypatch.setattr(job_events, "get_sync_redis", lambda: broker)
    monkeypatch.setattr(job_events, "get_async_redis", broker.async_client)
    return broker


def _install_fake_auth(
    monkeypatch, *, tenant_jobs: dict[tuple[uuid.UUID, uuid.UUID], Job], valid_keys: dict[str, uuid.UUID]
):
    """Override get_session + current_tenant + _owned_job for unit tests without Postgres, tracking DB closure."""
    state = {"opened": 0, "closed": 0, "active": 0}

    def fake_get_session():
        state["opened"] += 1
        state["active"] += 1
        try:
            yield SimpleNamespace(is_fake=True)
        finally:
            state["closed"] += 1
            state["active"] -= 1

    def fake_current_tenant(
        request: Request,
        db: api.DbSession,
        authorization: str | None = Header(default=None, include_in_schema=False),
    ):
        _ = request, db
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        tok = authorization[7:].strip()
        tid = valid_keys.get(tok)
        if tid is None:
            raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"})
        return tid

    def fake_owned_job(db, tenant_id, job_id):
        job = tenant_jobs.get((tenant_id, job_id))
        if job is None:
            raise HTTPException(404, "job not found")
        return job

    monkeypatch.setitem(api.app.dependency_overrides, get_session, fake_get_session)
    monkeypatch.setitem(api.app.dependency_overrides, api.current_tenant, fake_current_tenant)
    monkeypatch.setattr(api, "_owned_job", fake_owned_job)
    return state


def _make_job_obj(
    tenant_id: uuid.UUID,
    *,
    status: JobStatus = JobStatus.RUNNING,
    stage: str | None = "script",
    progress: float = 0.1,
    detail: str | None = "writing script",
    error: str | None = None,
    result: dict | None = None,
) -> Job:
    return Job(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        topic="How tides work",
        template="bold",
        kind="video",
        status=status,
        stage=stage,
        progress=progress,
        detail=detail,
        error=error,
        result=result,
        created_at=datetime.now(UTC),
    )


# ---------- 1. Unit tests: stream ID parsing, formatting, bounded XADD ----------


def test_stream_id_parsing_and_sse_formatting():
    assert job_events.parse_stream_id("1700000000000-4") == (1700000000000, 4)
    assert job_events.normalize_stream_id("1700000000000") == "1700000000000-0"
    assert job_events.normalize_stream_id("not-an-id") is None
    assert job_events.normalize_stream_id("") is None

    frame = job_events.format_sse("job.stage", {"stage": "media", "progress": 0.2}, event_id="100-1")
    assert frame.startswith("id: 100-1\nevent: job.stage\ndata: ")
    assert frame.endswith("\n\n")


def test_publish_enforces_stream_maxlen_and_sets_ttl(fake_redis, monkeypatch):
    monkeypatch.setattr(job_events, "STREAM_MAXLEN", 5)
    jid = uuid.uuid4()
    ids = [
        job_events.publish_job_event(jid, "job.progress", status="running", stage="render", progress=i / 10)
        for i in range(12)
    ]
    assert all(ids)
    entries = fake_redis.xrange(job_events.stream_key(jid))
    assert len(entries) == 5
    assert [sid for sid, _ in entries] == ids[-5:]
    assert fake_redis._ttls[job_events.stream_key(jid)] == job_events.STREAM_TTL_S


def test_publish_swallows_redis_errors_without_failing_job(monkeypatch):
    class BrokenRedis:
        def xadd(self, *_a, **_k):
            raise redis.exceptions.ConnectionError("redis down")

    monkeypatch.setattr(job_events, "get_sync_redis", lambda: BrokenRedis())
    assert job_events.publish_job_event(uuid.uuid4(), "job.stage", status="running", stage="media") is None


# ---------- 2. Unit tests: SSE route auth, tenant isolation, DB connection release ----------


def test_sse_auth_and_tenant_isolation(fake_redis, monkeypatch):
    t1, t2 = uuid.uuid4(), uuid.uuid4()
    j1 = _make_job_obj(t1, status=JobStatus.SUCCEEDED, stage=None, progress=1.0, detail="done")
    _install_fake_auth(monkeypatch, tenant_jobs={(t1, j1.id): j1}, valid_keys={"k1": t1, "k2": t2})
    try:
        with TestClient(api.app) as tc:
            assert tc.get(f"/v1/jobs/{j1.id}/events").status_code == 401
            assert tc.get(f"/v1/jobs/{j1.id}/events", headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert tc.get(f"/v1/jobs/{j1.id}/events", headers={"Authorization": "Bearer k2"}).status_code == 404
            assert tc.get(f"/v1/jobs/{uuid.uuid4()}/events", headers={"Authorization": "Bearer k1"}).status_code == 404
            assert tc.get("/v1/jobs/not-a-uuid/events", headers={"Authorization": "Bearer k1"}).status_code == 422

            r = tc.get(f"/v1/jobs/{j1.id}/events", headers={"Authorization": "Bearer k1"})
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            assert r.headers["cache-control"] == "no-cache"
            assert r.headers["x-accel-buffering"] == "no"
            events, _ = _parse_sse_text(r.text)
            assert len(events) == 1
            assert events[0]["event"] == "job.succeeded"
            assert events[0]["data"]["status"] == "succeeded"
    finally:
        api.app.dependency_overrides.pop(get_session, None)


def test_sse_releases_db_connection_before_streaming_and_emits_heartbeats(fake_redis, monkeypatch):
    t1 = uuid.uuid4()
    j1 = _make_job_obj(t1, status=JobStatus.RUNNING, stage="script", progress=0.1)
    db_state = _install_fake_auth(monkeypatch, tenant_jobs={(t1, j1.id): j1}, valid_keys={"k1": t1})
    monkeypatch.setattr(job_events, "HEARTBEAT_INTERVAL_S", 0.05)
    monkeypatch.setattr(job_events, "POLL_TIMEOUT_S", 0.02)

    observed_active_during_stream: list[int] = []
    real_stream_events = job_events.stream_events

    async def spy_stream(*args, **kwargs):
        observed_active_during_stream.append(db_state["active"])
        async for chunk in real_stream_events(*args, **kwargs):
            observed_active_during_stream.append(db_state["active"])
            yield chunk

    monkeypatch.setattr(job_events, "stream_events", spy_stream)

    def publisher():
        # Wait long enough for at least one 50ms heartbeat before sending stage + terminal events.
        time.sleep(0.14)
        job_events.publish_job_event(j1.id, "job.stage", status="running", stage="media", progress=0.25, detail="media")
        time.sleep(0.02)
        job_events.publish_job_event(
            j1.id, "job.progress", status="running", stage="render", progress=0.8, detail="encoding 80%"
        )
        time.sleep(0.02)
        job_events.publish_job_event(
            j1.id,
            "job.succeeded",
            status="succeeded",
            stage=None,
            progress=1.0,
            detail="done",
            result={"duration_ms": 5000},
        )

    thread = threading.Thread(target=publisher, daemon=True)
    try:
        with TestClient(api.app) as tc:
            thread.start()
            r = tc.get(f"/v1/jobs/{j1.id}/events", headers={"Authorization": "Bearer k1"})
            thread.join(timeout=5)
            assert r.status_code == 200
            events, heartbeats = _parse_sse_text(r.text)
            assert heartbeats >= 1, f"expected heartbeat comments, got raw:\n{r.text}"
            names = [e["event"] for e in events]
            assert names == ["job.running", "job.stage", "job.progress", "job.succeeded"]
            assert events[-1]["data"]["result"] == {"duration_ms": 5000}
            assert db_state["opened"] == 1 and db_state["closed"] == 1
            assert observed_active_during_stream and all(c == 0 for c in observed_active_during_stream)
    finally:
        api.app.dependency_overrides.pop(get_session, None)


def test_sse_last_event_id_resumes_from_redis_stream_without_duplicates(fake_redis, monkeypatch):
    t1 = uuid.uuid4()
    j1 = _make_job_obj(t1, status=JobStatus.RUNNING, stage="media", progress=0.3)
    _install_fake_auth(monkeypatch, tenant_jobs={(t1, j1.id): j1}, valid_keys={"k1": t1})
    monkeypatch.setattr(job_events, "POLL_TIMEOUT_S", 0.02)

    id1 = job_events.publish_job_event(j1.id, "job.stage", status="running", stage="research", progress=0.05)
    id2 = job_events.publish_job_event(j1.id, "job.stage", status="running", stage="script", progress=0.15)
    id3 = job_events.publish_job_event(j1.id, "job.progress", status="running", stage="media", progress=0.35)

    def finish_later():
        time.sleep(0.08)
        job_events.publish_job_event(
            j1.id, "job.succeeded", status="succeeded", stage=None, progress=1.0, detail="done"
        )

    thread = threading.Thread(target=finish_later, daemon=True)
    try:
        with TestClient(api.app) as tc:
            thread.start()
            r = tc.get(
                f"/v1/jobs/{j1.id}/events",
                headers={"Authorization": "Bearer k1", "Last-Event-ID": id1},
            )
            thread.join(timeout=5)
            assert r.status_code == 200
            events, _ = _parse_sse_text(r.text)
            assert [e["id"] for e in events[:2]] == [id2, id3]
            assert [e["event"] for e in events] == ["job.stage", "job.progress", "job.succeeded"]
            assert all(e["id"] != id1 for e in events)
    finally:
        api.app.dependency_overrides.pop(get_session, None)


def test_sse_last_event_id_on_already_terminal_job_replays_missed_and_closes(fake_redis, monkeypatch):
    t1 = uuid.uuid4()
    j1 = _make_job_obj(t1, status=JobStatus.FAILED, stage="render", progress=0.7, error="ffmpeg failed")
    _install_fake_auth(monkeypatch, tenant_jobs={(t1, j1.id): j1}, valid_keys={"k1": t1})

    id1 = job_events.publish_job_event(j1.id, "job.stage", status="running", stage="render", progress=0.5)
    id2 = job_events.publish_job_event(j1.id, "job.progress", status="running", stage="render", progress=0.7)
    id3 = job_events.publish_job_event(
        j1.id, "job.failed", status="failed", stage="render", progress=0.7, error="ffmpeg failed"
    )
    try:
        with TestClient(api.app) as tc:
            r = tc.get(
                f"/v1/jobs/{j1.id}/events",
                headers={"Authorization": "Bearer k1", "Last-Event-ID": id1},
            )
            assert r.status_code == 200
            events, _ = _parse_sse_text(r.text)
            assert [e["id"] for e in events] == [id2, id3]
            assert events[-1]["event"] == "job.failed"
            assert events[-1]["data"]["error"] == "ffmpeg failed"
    finally:
        api.app.dependency_overrides.pop(get_session, None)


# ---------- 3. Integration test against real Redis (XADD MAXLEN, XRANGE resume, PUB/SUB live) ----------


def test_real_redis_sse_live_and_last_event_id_resume(monkeypatch):
    url = get_settings().redis_url
    probe = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1.0, socket_timeout=1.0)
    try:
        probe.ping()
    except Exception:
        pytest.skip(f"local Redis not reachable at {url}")

    t1 = uuid.uuid4()
    j1 = _make_job_obj(t1, status=JobStatus.RUNNING, stage="research", progress=0.05)
    _install_fake_auth(monkeypatch, tenant_jobs={(t1, j1.id): j1}, valid_keys={"k1": t1})
    monkeypatch.setattr(job_events, "POLL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(job_events, "HEARTBEAT_INTERVAL_S", 0.2)

    skey = job_events.stream_key(j1.id)
    try:
        # Publish two initial events into real Redis stream before connecting.
        id1 = job_events.publish_job_event(j1.id, "job.stage", status="running", stage="research", progress=0.05)
        id2 = job_events.publish_job_event(j1.id, "job.stage", status="running", stage="script", progress=0.15)
        assert id1 and id2

        def publish_live():
            time.sleep(0.1)
            job_events.publish_job_event(
                j1.id, "job.progress", status="running", stage="render", progress=0.65, detail="encoding"
            )
            time.sleep(0.05)
            job_events.publish_job_event(
                j1.id, "job.succeeded", status="succeeded", stage=None, progress=1.0, detail="done"
            )

        thread = threading.Thread(target=publish_live, daemon=True)
        with TestClient(api.app) as tc:
            thread.start()
            r = tc.get(
                f"/v1/jobs/{j1.id}/events",
                headers={"Authorization": "Bearer k1", "Last-Event-ID": id1},
            )
            thread.join(timeout=5)
        assert r.status_code == 200
        events, _ = _parse_sse_text(r.text)
        assert [e["event"] for e in events] == ["job.stage", "job.progress", "job.succeeded"]
        assert events[0]["id"] == id2
        assert events[0]["data"]["stage"] == "script"
        assert events[1]["data"]["progress"] == pytest.approx(0.65)
        assert events[2]["data"]["status"] == "succeeded"
        assert probe.xlen(skey) == 4
        assert probe.ttl(skey) > 0
    finally:
        api.app.dependency_overrides.pop(get_session, None)
        probe.delete(skey)
        probe.close()


# ---------- 4. Unit tests: jobs._set / _emit_update event publishing & webhook trigger ----------


def test_jobs_set_skips_heartbeat_and_publishes_stage_progress_terminal(monkeypatch):
    jid = uuid.uuid4()
    published: list[tuple] = []
    stage_hooks: list[tuple] = []

    monkeypatch.setattr(
        job_events,
        "publish_job_event",
        lambda job_id, event, **kw: published.append((job_id, event, kw)) or "1-1",
    )
    monkeypatch.setattr(
        webhooks,
        "enqueue_stage_webhook",
        lambda job_id, stage, settings, **kw: stage_hooks.append((job_id, stage, kw)) or uuid.uuid4(),
    )

    class _FakeExecResult:
        def __init__(self, row):
            self._row = row

        def one_or_none(self):
            return self._row

    rows = [
        (JobStatus.RUNNING, "media", 0.1, "fetching visuals", None, None),
        (JobStatus.RUNNING, "media", 0.5, "halfway", None, None),
        (JobStatus.SUCCEEDED, None, 1.0, "done", None, {"duration_ms": 4200}),
    ]

    class _FakeDB:
        def execute(self, stmt):
            if "RETURNING" in str(stmt):
                return _FakeExecResult(rows.pop(0))
            return _FakeExecResult(None)

    from contextlib import contextmanager

    @contextmanager
    def _fake_scope():
        yield _FakeDB()

    monkeypatch.setattr(jobs, "session_scope", _fake_scope)

    # Heartbeat stamp must NOT publish an SSE event or stage webhook.
    jobs._set(jid, heartbeat_at=datetime.now(UTC))
    assert published == [] and stage_hooks == []

    # Stage change publishes job.stage AND enqueues opt-in job.stage webhook.
    jobs._set(jid, stage="media")
    assert published[-1][1] == "job.stage"
    assert published[-1][2]["stage"] == "media"
    assert len(stage_hooks) == 1 and stage_hooks[0][1] == "media"

    # Progress update publishes job.progress, NOT a stage webhook.
    jobs._set(jid, progress=0.5, detail="halfway")
    assert published[-1][1] == "job.progress"
    assert len(stage_hooks) == 1

    # Terminal transition publishes job.succeeded, NOT a stage webhook.
    jobs._set(jid, status=JobStatus.SUCCEEDED, progress=1.0, stage=None, detail="done", result={"duration_ms": 4200})
    assert published[-1][1] == "job.succeeded"
    assert published[-1][2]["result"] == {"duration_ms": 4200}
    assert len(stage_hooks) == 1


# ---------- 5. Unit tests: opt-in job.stage webhooks (signing, SSRF, config resolution, delivery) ----------


def test_job_create_webhook_events_validation():
    # webhook_events without webhook_url is rejected.
    with pytest.raises(ValueError, match="webhook_events requires webhook_url"):
        api.JobCreate(topic="How tides work", webhook_events=["job.stage"])

    # Valid combinations deduplicate cleanly.
    jc = api.JobCreate(
        topic="How tides work",
        webhook_url="https://hooks.example.com/v",
        webhook_events=["job.stage", "job.stage"],
    )
    assert jc.webhook_events == ["job.stage"]


def test_stage_events_opt_in_precedence():
    t_id = uuid.uuid4()
    k_id = uuid.uuid4()

    class FakeDB:
        def __init__(self, key_flag: bool, secret_flag: bool) -> None:
            self._key = ApiKey(id=k_id, tenant_id=t_id, key_hash="h", stage_webhooks=key_flag)
            self._secret = WebhookSecret(tenant_id=t_id, sealed="v1:x", stage_events=secret_flag)

        def get(self, model, pk):
            if model is ApiKey and pk == k_id:
                return self._key
            if model is WebhookSecret and pk == t_id:
                return self._secret
            return None

    req = SimpleNamespace(state=SimpleNamespace(api_key_id=k_id))
    base_url = "https://hooks.example.com/video"

    # Default off
    body_default = api.JobCreate(topic="How tides work", webhook_url=base_url)
    assert api._resolve_stage_events(FakeDB(False, False), t_id, req, body_default) is False

    # Opt-in per API key
    assert api._resolve_stage_events(FakeDB(True, False), t_id, req, body_default) is True

    # Opt-in per tenant webhook config
    assert api._resolve_stage_events(FakeDB(False, True), t_id, req, body_default) is True

    # Explicit per-job opt-in overrides key/tenant off
    body_opt_in = api.JobCreate(topic="How tides work", webhook_url=base_url, webhook_events=["job.stage"])
    assert api._resolve_stage_events(FakeDB(False, False), t_id, req, body_opt_in) is True

    # Explicit per-job terminal-only overrides key/tenant on
    body_opt_out = api.JobCreate(topic="How tides work", webhook_url=base_url, webhook_events=["job.terminal"])
    assert api._resolve_stage_events(FakeDB(True, True), t_id, req, body_opt_out) is False


def test_stage_webhook_payload_and_signed_delivery_and_ssrf(monkeypatch):
    from video_studio.providers import netguard

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(webhooks, "_test_transport", httpx.MockTransport(handler))

    job = _make_job_obj(uuid.uuid4(), status=JobStatus.RUNNING, stage="narration", progress=0.4, detail="narrating")
    did = uuid.uuid4()
    secret = "whsec_stage_test_secret"
    doc = webhooks.stage_payload(did, job, get_settings(), stage="narration", progress=0.4, detail="narrating")

    assert doc["id"] == str(did)
    assert doc["event"] == "job.stage"
    assert doc["stage"] == "narration"
    assert doc["progress"] == pytest.approx(0.4)
    assert doc["job"]["id"] == str(job.id)
    assert doc["job"]["events_url"].endswith(f"/v1/jobs/{job.id}/events")

    code, err, retry = webhooks.send_signed("https://hooks.example.com/stage?a=1", secret, did, "job.stage", doc)
    assert (code, err, retry) == (200, None, False)
    req = calls[0]
    assert req.headers["x-vs-event"] == "job.stage"
    assert req.headers["x-vs-delivery"] == str(did)
    assert req.headers["host"] == "hooks.example.com"
    assert req.url.host == "93.184.215.14"
    fields = dict(p.split("=", 1) for p in req.headers["x-vs-signature"].split(","))
    expected = hmac.new(secret.encode(), f"{fields['t']}.".encode() + req.content, hashlib.sha256).hexdigest()
    assert fields["v1"] == expected

    # Internal host refused without retry through the exact same SSRF guard.
    monkeypatch.setattr(
        netguard, "_resolve", lambda h, p, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
    )
    code2, err2, retry2 = webhooks.send_signed("https://hooks.example.com/stage", secret, did, "job.stage", doc)
    assert (code2, err2, retry2) == (None, "host is not public", False)


def test_webhook_config_routes_unit(monkeypatch):
    t_id = uuid.uuid4()
    k1_id, k2_id = uuid.uuid4(), uuid.uuid4()
    keys = {
        "k1": ApiKey(id=k1_id, tenant_id=t_id, key_hash="h1", stage_webhooks=False),
        "k2": ApiKey(id=k2_id, tenant_id=t_id, key_hash="h2", stage_webhooks=False),
    }
    secrets_store: dict[uuid.UUID, WebhookSecret] = {}

    class FakeDB:
        def get(self, model, pk):
            if model is ApiKey:
                return next((k for k in keys.values() if k.id == pk), None)
            if model is WebhookSecret:
                return secrets_store.get(pk)
            return None

        def commit(self):
            return None

    fake_db = FakeDB()

    def fake_session():
        yield fake_db

    def fake_tenant(request: Request, authorization: str | None = Header(default=None)):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        tok = authorization[7:].strip()
        if tok not in keys:
            raise HTTPException(401, "invalid API key")
        request.state.api_key_id = keys[tok].id
        return t_id

    api.app.dependency_overrides[get_session] = fake_session
    api.app.dependency_overrides[api.current_tenant] = fake_tenant
    try:
        with TestClient(api.app) as tc:
            # Initial config: off and unconfigured.
            r = tc.get("/v1/webhooks/config", headers={"Authorization": "Bearer k1"})
            assert r.status_code == 200
            assert r.json() == {"configured": False, "stage_events": False, "key_stage_events": False}

            # Enabling tenant stage_events without a signing secret is 422.
            r = tc.put("/v1/webhooks/config", json={"stage_events": True}, headers={"Authorization": "Bearer k1"})
            assert r.status_code == 422

            # Empty body is 422.
            r = tc.put("/v1/webhooks/config", json={}, headers={"Authorization": "Bearer k1"})
            assert r.status_code == 422

            # Opt-in per key works independently per API key.
            r = tc.put("/v1/webhooks/config", json={"key_stage_events": True}, headers={"Authorization": "Bearer k1"})
            assert r.status_code == 200
            assert r.json() == {"configured": False, "stage_events": False, "key_stage_events": True}
            r2 = tc.get("/v1/webhooks/config", headers={"Authorization": "Bearer k2"})
            assert r2.json() == {"configured": False, "stage_events": False, "key_stage_events": False}

            # Once signing secret exists, tenant stage_events can be enabled.
            secrets_store[t_id] = WebhookSecret(tenant_id=t_id, sealed="v1:abc", stage_events=False)
            r3 = tc.put("/v1/webhooks/config", json={"stage_events": True}, headers={"Authorization": "Bearer k2"})
            assert r3.status_code == 200
            assert r3.json() == {"configured": True, "stage_events": True, "key_stage_events": False}
    finally:
        api.app.dependency_overrides.pop(get_session, None)
        api.app.dependency_overrides.pop(api.current_tenant, None)


# ---------- 6. DB integration test for stage webhooks (runs when Postgres is reachable) ----------


@pytest.mark.db
@pytest.mark.usefixtures("only_own_webhooks")
def test_stage_webhooks_end_to_end_with_postgres(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    calls: list[httpx.Request] = []
    monkeypatch.setattr(
        webhooks,
        "_test_transport",
        httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200)),
    )

    _, headers = make_tenant("stage-hooks")
    secret = client.post("/v1/webhooks/secret", headers=headers).json()["secret"]
    second_key = client.post("/v1/keys", headers=headers).json()["api_key"]
    headers_key2 = {"Authorization": f"Bearer {second_key}"}

    # Enable stage webhooks only on key 1.
    r = client.put("/v1/webhooks/config", json={"key_stage_events": True}, headers=headers)
    assert r.status_code == 200 and r.json()["key_stage_events"] is True

    # Job from key 1 opts in automatically; job from key 2 stays terminal-only.
    url = "https://hooks.example.com/video"
    j1 = client.post("/v1/jobs", json={"topic": "How tides work", "webhook_url": url}, headers=headers).json()
    j2 = client.post("/v1/jobs", json={"topic": "How clouds form", "webhook_url": url}, headers=headers_key2).json()

    assert client.get(f"/v1/jobs/{j1['id']}/webhook", headers=headers).json()["stage_events"] is True
    assert client.get(f"/v1/jobs/{j2['id']}/webhook", headers=headers_key2).json()["stage_events"] is False

    # Stage transitions enqueue job.stage webhook ONLY for j1.
    assert webhooks.enqueue_stage_webhook(uuid.UUID(j1["id"]), "media", get_settings(), progress=0.2) is not None
    assert webhooks.enqueue_stage_webhook(uuid.UUID(j2["id"]), "media", get_settings(), progress=0.2) is None

    assert webhooks.deliver_stage_due(get_settings()) == 1
    assert webhooks.deliver_stage_due(get_settings()) == 0
    assert len(calls) == 1
    req = calls[0]
    assert req.headers["x-vs-event"] == "job.stage"
    fields = dict(p.split("=", 1) for p in req.headers["x-vs-signature"].split(","))
    want = hmac.new(secret.encode(), f"{fields['t']}.".encode() + req.content, hashlib.sha256).hexdigest()
    assert fields["v1"] == want
    body = json.loads(req.content)
    assert body["event"] == "job.stage" and body["stage"] == "media" and body["job"]["id"] == j1["id"]


@pytest.mark.db
def test_sse_end_to_end_with_postgres_and_redis_releases_pool_connection(client, make_tenant, monkeypatch):
    """Real Postgres auth/isolation + Redis pub/sub + cancel closes SSE; zero DB connections held while streaming."""
    from video_studio.db import get_engine

    url = get_settings().redis_url
    probe = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1.0, socket_timeout=1.0)
    try:
        probe.ping()
    except Exception:
        pytest.skip(f"local Redis not reachable at {url}")

    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr(job_events, "POLL_TIMEOUT_S", 0.05)

    _, headers1 = make_tenant("sse-t1")
    _, headers2 = make_tenant("sse-t2")

    job = client.post("/v1/jobs", json={"topic": "How tides work"}, headers=headers1).json()
    job_id = job["id"]
    skey = job_events.stream_key(job_id)

    try:
        # Auth & tenant isolation against real Postgres.
        assert client.get(f"/v1/jobs/{job_id}/events").status_code == 401
        assert client.get(f"/v1/jobs/{job_id}/events", headers=headers2).status_code == 404

        checked_out_during_stream: list[int] = []
        real_stream = job_events.stream_events

        stream_started = threading.Event()

        async def spy_stream(*args, **kwargs):
            checked_out_during_stream.append(get_engine().pool.checkedout())
            stream_started.set()
            async for chunk in real_stream(*args, **kwargs):
                checked_out_during_stream.append(get_engine().pool.checkedout())
                yield chunk

        monkeypatch.setattr(job_events, "stream_events", spy_stream)

        def cancel_soon():
            # Wait for the SSE stream to be live (not a fixed sleep), so a loaded machine cannot race it.
            assert stream_started.wait(timeout=30), "SSE stream never started"
            time.sleep(0.05)
            jobs._set(uuid.UUID(job_id), stage="script")
            time.sleep(0.05)
            r = client.post(f"/v1/jobs/{job_id}/cancel", headers=headers1)
            assert r.status_code == 200 and r.json()["status"] == "cancelled"

        thread = threading.Thread(target=cancel_soon, daemon=True)
        thread.start()
        r = client.get(f"/v1/jobs/{job_id}/events", headers=headers1)
        thread.join(timeout=30)

        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        events, _ = _parse_sse_text(r.text)
        names = [e["event"] for e in events]
        assert names[0] == "job.queued"
        assert "job.stage" in names
        assert names[-1] == "job.cancelled"
        assert checked_out_during_stream and checked_out_during_stream[0] == 0
    finally:
        probe.delete(skey)
        probe.close()


# ---------- 7. Unit tests: Client.job_events() generator ----------


def test_client_job_events_parses_sse_skips_heartbeats_and_sends_last_event_id():
    seen_headers: dict[str, str] = {}
    sse_body = (
        ": heartbeat\n\n"
        "id: 100-1\n"
        "event: job.stage\n"
        'data: {"event":"job.stage","job_id":"j-1","status":"running","stage":"media","progress":0.2}\n\n'
        ": heartbeat\n\n"
        "id: 100-2\n"
        "event: job.succeeded\n"
        'data: {"job_id":"j-1","status":"succeeded","progress":1.0}\n\n'
    )

    def handle(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        assert request.url.path == "/v1/jobs/j-1/events"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body.encode())

    http = httpx.Client(
        base_url="http://testserver",
        headers={"Authorization": "Bearer k1"},
        transport=httpx.MockTransport(handle),
    )
    c = Client(ClientConfig("http://testserver", "k1"), http=http)
    events = list(c.job_events("j-1", last_event_id="100-0", timeout_s=5.0))

    assert seen_headers.get("accept") == "text/event-stream"
    assert seen_headers.get("last-event-id") == "100-0"
    assert len(events) == 2
    assert events[0]["id"] == "100-1" and events[0]["event"] == "job.stage" and events[0]["stage"] == "media"
    assert events[1]["id"] == "100-2" and events[1]["event"] == "job.succeeded" and events[1]["status"] == "succeeded"


def test_client_job_events_raises_client_error_on_http_error():
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "job not found"})

    http = httpx.Client(
        base_url="http://testserver",
        headers={"Authorization": "Bearer k1"},
        transport=httpx.MockTransport(handle),
    )
    c = Client(ClientConfig("http://testserver", "k1"), http=http)
    with pytest.raises(ClientError) as exc_info:
        list(c.job_events("missing-job"))
    assert exc_info.value.status == 404
    assert "job not found" in str(exc_info.value)


def test_stage_events_without_http_request_uses_tenant_default():
    tenant_id = uuid.uuid4()
    body = api.JobCreate(topic="How tides work", webhook_url="https://hooks.example.com/video")

    class FakeDB:
        def get(self, model, pk):
            assert model is WebhookSecret and pk == tenant_id
            return WebhookSecret(tenant_id=tenant_id, sealed="v1:x", stage_events=True)

    assert api._resolve_stage_events(FakeDB(), tenant_id, None, body) is True
