import io
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_studio import observability as obs


@pytest.fixture
def json_log():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(obs.JsonFormatter())
    logger = logging.getLogger("vs-test")
    logger.handlers, logger.propagate, logger.level = [handler], False, logging.INFO
    audit = logging.getLogger("video_studio.audit")
    audit.handlers, audit.propagate, audit.level = [handler], False, logging.INFO
    yield logger, stream
    audit.handlers, audit.propagate = [], True


def _lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_json_log_line_with_context_and_exception(json_log):
    logger, stream = json_log
    token = obs.request_id_var.set("req-12345678")
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed", extra={"stage": "render"})
    finally:
        obs.request_id_var.reset(token)
    (entry,) = _lines(stream)
    assert entry["level"] == "ERROR" and entry["msg"] == "failed" and entry["stage"] == "render"
    assert entry["request_id"] == "req-12345678" and "ValueError: boom" in entry["exc"]
    assert entry["ts"].endswith("+00:00")


def test_audit_drops_secret_fields(json_log):
    _, stream = json_log
    obs.audit("job.created", job_id="j1", api_key="vs_secret", password="x")
    lines = _lines(stream)
    assert "vs_secret" not in json.dumps(lines)
    event = next(entry for entry in lines if entry["msg"] == "job.created")
    assert event["job_id"] == "j1" and "api_key" not in event
    assert any("dropped audit fields" in entry["msg"] for entry in lines)


def test_prometheus_counter_and_histogram_format():
    reg = obs.Registry()
    c = reg.counter("demo_total", "Demo counter.", ("kind",))
    h = reg.histogram("demo_seconds", "Demo latency.")
    c.inc("a")
    c.labels(kind='quo"te').inc(2)
    h.observe(0.02)
    h.observe(3)
    text = reg.render()
    assert "# TYPE demo_total counter\n" in text
    assert 'demo_total{kind="a"} 1\n' in text
    assert 'demo_total{kind="quo\\"te"} 2\n' in text
    assert 'demo_seconds_bucket{le="0.01"} 0\n' in text
    assert 'demo_seconds_bucket{le="0.025"} 1\n' in text
    assert 'demo_seconds_bucket{le="+Inf"} 2\n' in text
    assert "demo_seconds_sum 3.02\n" in text and "demo_seconds_count 2\n" in text
    with pytest.raises(ValueError):
        c.inc("a", amount=-1)


def test_middleware_request_id_and_route_template():
    app = FastAPI()
    app.add_middleware(obs.RequestContextMiddleware)

    @app.get("/items/{item_id}")
    def item(item_id: str):
        return {"rid": obs.request_id_var.get()}

    client = TestClient(app)
    r = client.get("/items/abc", headers={"X-Request-ID": "trace-ABC.123"})
    assert r.headers["x-request-id"] == "trace-ABC.123" and r.json()["rid"] == "trace-ABC.123"
    bad = client.get("/items/xyz", headers={"X-Request-ID": "bad id!"})
    assert bad.headers["x-request-id"] != "bad id!" and len(bad.headers["x-request-id"]) == 32
    text = obs.render_prometheus()
    assert 'route="/items/{item_id}"' in text
    assert "/items/abc" not in text


@pytest.mark.db
def test_api_metrics_endpoint(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    monkeypatch.setenv("VS_METRICS_TOKEN", "m-token")
    get_settings.cache_clear()
    _, h = make_tenant()
    client.post("/v1/jobs", json={"topic": "metrics topic"}, headers=h)
    try:
        text = client.get("/metrics", headers={"Authorization": "Bearer m-token"}).text
    finally:
        monkeypatch.delenv("VS_METRICS_TOKEN")
        get_settings.cache_clear()
    assert 'video_studio_jobs{status="queued"}' in text
    assert 'http_requests_total{method="POST",route="/v1/jobs",status="202"}' in text


@pytest.mark.db
def test_metrics_token(client, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_METRICS_TOKEN", "m-token")
    get_settings.cache_clear()
    try:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer m-token"}).status_code == 200
        # a non-ASCII header must be a refusal, not a TypeError from compare_digest
        assert client.get("/metrics", headers={"Authorization": b"Bearer \xe9"}).status_code == 401
    finally:
        monkeypatch.delenv("VS_METRICS_TOKEN")
        get_settings.cache_clear()


@pytest.mark.db
@pytest.mark.parametrize("auth", [None, "Bearer ", "Bearer anything"])
def test_metrics_refused_when_no_token_is_configured(client, make_tenant, monkeypatch, auth):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_METRICS_TOKEN", "")
    get_settings.cache_clear()
    try:
        _, tenant_headers = make_tenant()
        headers = {"Authorization": auth} if auth else {}
        for h in (headers, tenant_headers):
            r = client.get("/metrics", headers=h)
            assert r.status_code == 503
            assert "VS_METRICS_TOKEN" in r.json()["detail"]
            assert "video_studio_jobs" not in r.text
    finally:
        monkeypatch.delenv("VS_METRICS_TOKEN")
        get_settings.cache_clear()
