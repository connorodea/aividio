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


def test_signed_urls_are_redacted_in_messages_exceptions_and_nested_data(json_log):
    logger, stream = json_log
    signed = "https://alice:fake-password@example.test/media.mp4?X-Amz-Credential=fake-credential&X-Amz-Signature=fake-signature#fake-fragment"
    try:
        raise ValueError(f"could not fetch {signed}")
    except ValueError:
        logger.exception(
            "HTTP Request: GET %s",
            signed,
            extra={"data": {"nested": [signed, {"Authorization": "Bearer fake-bearer", "count": 2}]}},
        )
    (entry,) = _lines(stream)
    serialized = json.dumps(entry)
    for secret in ("alice", "fake-password", "fake-credential", "fake-signature", "fake-fragment", "fake-bearer"):
        assert secret not in serialized
    assert "https://example.test/media.mp4?[redacted]#[redacted]" in entry["msg"]
    assert "https://example.test/media.mp4?[redacted]#[redacted]" in entry["exc"]
    assert entry["data"]["nested"][1] == {"Authorization": "[redacted]", "count": 2}


def test_log_redaction_preserves_safe_urls_and_nonsecret_fields(json_log):
    logger, stream = json_log
    logger.info("Fetched %s", "https://example.test/path", extra={"data": {"token_count": 3, "ok": True}})
    (entry,) = _lines(stream)
    assert entry["msg"] == "Fetched https://example.test/path"
    assert entry["data"] == {"token_count": 3, "ok": True}


def test_malformed_credential_url_is_not_echoed(json_log):
    logger, stream = json_log
    logger.warning("Bad URL: %s", "https://fake-user:fake-pass@[broken?sig=fake-signature")
    (entry,) = _lines(stream)
    assert entry["msg"] == "Bad URL: [redacted URL]"


def test_media_path_tokens_are_redacted_in_messages_exceptions_and_nested_values(json_log):
    logger, stream = json_log
    token = "fake-media-token.signature"
    path = f"/v1/media/{token}"
    try:
        raise ValueError(f"failed to read {path}")
    except ValueError:
        logger.exception(
            "GET https://example.test%s?fake-query=value",
            path,
            extra={
                "data": {"urls": [f"https://example.test{path}", path, f"{path}?key=fake-query-secret#fake-fragment"]}
            },
        )
    (entry,) = _lines(stream)
    assert token not in json.dumps(entry)
    assert "fake-query-secret" not in json.dumps(entry)
    assert "fake-fragment" not in json.dumps(entry)
    assert "/v1/media/[redacted]?" in entry["msg"]
    assert "/v1/media/[redacted]" in entry["exc"]
    assert entry["data"]["urls"] == [
        "https://example.test/v1/media/[redacted]",
        "/v1/media/[redacted]",
        "/v1/media/[redacted]?[redacted]#[redacted]",
    ]


def test_media_redaction_does_not_remove_other_paths(json_log):
    logger, stream = json_log
    logger.info("GET /v1/mediator/keep /v1/jobs/keep https://example.test/v1/assets/keep")
    (entry,) = _lines(stream)
    assert entry["msg"] == "GET /v1/mediator/keep /v1/jobs/keep https://example.test/v1/assets/keep"


def test_api_key_header_variants_are_redacted_in_nested_fields(json_log):
    logger, stream = json_log
    names = ["X-API-Key", "X-Auth-Token", "X-Goog-Api-Key", "X-Amz-Security-Token", "access_token"]
    logger.info("headers", extra={"data": {"headers": {name: "fake-secret" for name in names}}})
    (entry,) = _lines(stream)
    assert "fake-secret" not in json.dumps(entry)
    assert all(entry["data"]["headers"][name] == "[redacted]" for name in names)


def test_uvicorn_access_formatter_redacts_media_token():
    from uvicorn.logging import AccessFormatter

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", "/v1/media/fake-path-token?sig=fake-query-token", "1.1", 200),
        None,
    )
    assert obs._AccessLogFilter().filter(record)
    line = AccessFormatter("%(message)s", use_colors=False).format(record)
    assert "fake-path-token" not in line and "fake-query-token" not in line
    assert "/v1/media/[redacted]?[redacted]" in line


def test_uvicorn_access_formatter_redacts_query_on_other_routes():
    from uvicorn.logging import AccessFormatter

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", "/v1/jobs?token=fake-query-token", "1.1", 200),
        None,
    )
    assert obs._AccessLogFilter().filter(record)
    line = AccessFormatter("%(message)s", use_colors=False).format(record)
    assert "fake-query-token" not in line
    assert "/v1/jobs?[redacted]" in line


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
