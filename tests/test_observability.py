import io
import json
import logging
import os
import stat
import threading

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


def test_audit_store_persists_redacted_hash_chained_records_and_binds_context(tmp_path, monkeypatch, json_log):
    audit_dir = tmp_path / "audit_sub"
    audit_path = audit_dir / "audit.jsonl"
    obs.configure_audit_store(None)
    monkeypatch.setenv("VS_AUDIT_LOG_PATH", str(audit_path))

    t_req = obs.request_id_var.set("req-audit-001")
    t_ten = obs.tenant_id_var.set("ten-42")
    t_job = obs.job_id_var.set("job-99")
    try:
        obs.audit(
            "job.created",
            plan="pro",
            api_key="vs_drop_this_secret",
            download_url="https://alice:pw123@example.test/v1/media/tok_abc?sig=secret_sig#frag",
            nested={"X-API-Key": "nested_secret_key", "safe_count": 3},
        )
        obs.audit("job.published", channel="youtube")
    finally:
        obs.request_id_var.reset(t_req)
        obs.tenant_id_var.reset(t_ten)
        obs.job_id_var.reset(t_job)
        monkeypatch.delenv("VS_AUDIT_LOG_PATH", raising=False)
        obs.configure_audit_store(None)

    assert audit_path.is_file()
    assert stat.S_IMODE(audit_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600

    raw = audit_path.read_text(encoding="utf-8")
    for leaked in ("vs_drop_this_secret", "pw123", "tok_abc", "secret_sig", "frag", "nested_secret_key"):
        assert leaked not in raw

    entries = obs.verify_audit_log(audit_path)
    assert len(entries) == 2
    assert entries[0]["seq"] == 1
    assert entries[0]["prev_hash"] == obs.GENESIS_AUDIT_HASH
    assert entries[0]["event"] == "job.created"
    assert entries[0]["context"] == {"request_id": "req-audit-001", "tenant_id": "ten-42", "job_id": "job-99"}
    assert "api_key" not in entries[0]["fields"]
    assert entries[0]["fields"]["download_url"] == "https://example.test/v1/media/[redacted]?[redacted]#[redacted]"
    assert entries[0]["fields"]["nested"] == {"X-API-Key": "[redacted]", "safe_count": 3}

    assert entries[1]["seq"] == 2
    assert entries[1]["prev_hash"] == entries[0]["hash"]
    assert entries[1]["event"] == "job.published"
    assert entries[1]["fields"] == {"channel": "youtube"}


def test_audit_store_recovers_chain_across_restart_and_concurrent_threads(tmp_path):
    audit_path = tmp_path / "concurrent_audit.jsonl"
    try:
        obs.configure_audit_store(audit_path)
        for i in range(3):
            obs.audit("boot.step", step=i)

        obs.configure_audit_store(None)
        restarted = obs.configure_audit_store(audit_path)
        assert restarted is not None

        barrier = threading.Barrier(10)

        def worker(tid: int) -> None:
            barrier.wait()
            for idx in range(6):
                obs.audit("worker.event", worker_id=tid, iteration=idx)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        obs.configure_audit_store(None)

    entries = obs.verify_audit_log(audit_path)
    assert len(entries) == 63
    assert [e["seq"] for e in entries] == list(range(1, 64))
    assert entries[3]["prev_hash"] == entries[2]["hash"]


def test_verify_audit_log_detects_mutation_deletion_and_truncation(tmp_path):
    audit_path = tmp_path / "tamper.jsonl"
    try:
        obs.configure_audit_store(audit_path)
        for idx in range(4):
            obs.audit("tenant.action", idx=idx)
    finally:
        obs.configure_audit_store(None)

    orig_lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(orig_lines) == 4

    # 1. Mutated field in middle line (line 2)
    mutated = list(orig_lines)
    rec2 = json.loads(mutated[1])
    rec2["fields"]["idx"] = 999
    mutated[1] = json.dumps(rec2, sort_keys=True, separators=(",", ":"))
    mutated_path = tmp_path / "mutated.jsonl"
    mutated_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")
    with pytest.raises(obs.AuditVerificationError) as exc_mut:
        obs.verify_audit_log(mutated_path)
    assert exc_mut.value.line_number == 2

    # 2. Deleted leading line (line 1 removed -> seq starts at 2 instead of 1)
    dropped_first = tmp_path / "dropped_first.jsonl"
    dropped_first.write_text("\n".join(orig_lines[1:]) + "\n", encoding="utf-8")
    with pytest.raises(obs.AuditVerificationError) as exc_first:
        obs.verify_audit_log(dropped_first)
    assert exc_first.value.line_number == 1

    # 3. Deleted middle line (line 2 removed -> line 2 now has seq 3 / wrong prev_hash)
    dropped_mid = tmp_path / "dropped_mid.jsonl"
    dropped_mid.write_text("\n".join([orig_lines[0], orig_lines[2], orig_lines[3]]) + "\n", encoding="utf-8")
    with pytest.raises(obs.AuditVerificationError) as exc_mid:
        obs.verify_audit_log(dropped_mid)
    assert exc_mid.value.line_number == 2

    # 4. Truncated trailing JSON line (line 4)
    truncated = tmp_path / "truncated.jsonl"
    truncated.write_text("\n".join([*orig_lines[:3], orig_lines[3][:-12]]), encoding="utf-8")
    with pytest.raises(obs.AuditVerificationError) as exc_trunc:
        obs.verify_audit_log(truncated)
    assert exc_trunc.value.line_number == 4


def test_audit_store_write_failure_logs_error_without_crashing_caller(tmp_path, monkeypatch, json_log):
    _, stream = json_log
    audit_path = tmp_path / "io_fail.jsonl"
    try:
        obs.configure_audit_store(audit_path)
        obs.audit("before.failure", ok=True)

        def fail_write(_fd: int, _data: bytes) -> int:
            raise OSError("simulated disk full")

        monkeypatch.setattr(os, "write", fail_write)
        obs.audit("during.failure", plan="enterprise")
    finally:
        obs.configure_audit_store(None)

    lines = _lines(stream)
    assert any(entry["msg"] == "during.failure" and entry["plan"] == "enterprise" for entry in lines)
    assert any(entry["level"] == "ERROR" and "audit store append failed" in entry["msg"] for entry in lines)
    assert len(obs.verify_audit_log(audit_path)) == 1
