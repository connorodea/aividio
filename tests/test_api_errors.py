"""Tests for the uniform machine-readable API error envelope, request IDs, OpenAPI schema, and route sweep."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from video_studio import api_errors, openapi_doc
from video_studio.api import app as main_app
from video_studio.backpressure import InflightLimitMiddleware
from video_studio.observability import RequestContextMiddleware

_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _assert_envelope(
    resp,
    *,
    expected_status: int,
    expected_code: str | None = None,
    expected_retryable: bool | None = None,
    expect_details: bool | None = None,
) -> dict:
    assert resp.status_code == expected_status, resp.text
    body = resp.json()
    assert isinstance(body, dict), body
    assert "detail" in body, f"missing legacy detail in {body}"
    assert "error" in body and isinstance(body["error"], dict), f"missing error envelope in {body}"

    err = body["error"]
    required_keys = {"code", "message", "status", "retryable", "request_id"}
    assert required_keys <= set(err), f"missing required keys in {err}"
    assert set(err) <= required_keys | {"details"}, f"unexpected keys in {err}"
    assert isinstance(err["code"], str) and _SNAKE_RE.fullmatch(err["code"]), err["code"]
    assert isinstance(err["message"], str) and err["message"], err["message"]
    assert err["status"] == expected_status
    assert isinstance(err["retryable"], bool)
    assert isinstance(err["request_id"], str) and err["request_id"]

    header_rid = resp.headers.get("x-request-id")
    assert header_rid == err["request_id"], f"header {header_rid!r} != body {err['request_id']!r}"

    if expected_code is not None:
        assert err["code"] == expected_code
    if expected_retryable is not None:
        assert err["retryable"] is expected_retryable
    if expect_details is True:
        assert "details" in err and isinstance(err["details"], dict)
    elif expect_details is False:
        assert "details" not in err
    return body


def _make_isolated_app() -> FastAPI:
    app = FastAPI(title="Test Errors API", version="0.1.0")
    api_errors.install(app)
    app.add_middleware(RequestContextMiddleware)

    class Payload(BaseModel):
        topic: str = Field(min_length=3, max_length=50)
        speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)

    @app.get("/err/400")
    def err_400():
        raise HTTPException(400, "bad input")

    @app.get("/err/401")
    def err_401():
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/err/403")
    def err_403():
        raise HTTPException(403, "forbidden resource")

    @app.get("/err/404")
    def err_404():
        raise HTTPException(404, "job not found")

    @app.get("/err/409")
    def err_409():
        raise HTTPException(409, "job is already running")

    @app.get("/err/409-idempotency")
    def err_409_idem():
        raise HTTPException(409, "idempotency key reused with a different topic")

    @app.get("/err/409-dict")
    def err_409_dict():
        raise HTTPException(409, {"detail": "duplicate publication", "existing_id": "pub-123"})

    @app.get("/err/410")
    def err_410():
        raise HTTPException(410, "files were deleted")

    @app.get("/err/413")
    def err_413():
        raise HTTPException(413, "file is too large")

    @app.get("/err/422-list")
    def err_422_list():
        raise HTTPException(422, [{"type": "value_error", "loc": ["body", "voice"], "msg": "voice not installed"}])

    @app.post("/err/validate")
    def err_validate(body: Payload):
        return body.model_dump()

    @app.get("/err/429-rate")
    def err_429_rate():
        raise HTTPException(
            429,
            "rate limit exceeded",
            headers={"Retry-After": "12", "X-RateLimit-Remaining": "0", "X-RateLimit-Consumed": "30"},
        )

    @app.get("/err/429-concurrency")
    def err_429_concurrency():
        raise HTTPException(429, "concurrency limit reached", headers={"Retry-After": "30"})

    @app.get("/err/429-quota")
    def err_429_quota():
        raise HTTPException(429, "monthly render quota exceeded", headers={"Retry-After": "3600"})

    @app.get("/err/502")
    def err_502():
        raise HTTPException(502, "upstream provider error")

    @app.get("/err/503-storage")
    def err_503_storage():
        raise HTTPException(503, "storage unavailable", headers={"Retry-After": "30"})

    @app.get("/err/data-error")
    def err_data_error():
        raise DataError("SELECT 1", {}, ValueError("invalid utf8"))

    @app.get("/err/op-error")
    def err_op_error():
        raise OperationalError("SELECT 1", {}, ConnectionError("db down"))

    @app.get("/err/pool-timeout")
    def err_pool_timeout():
        raise PoolTimeoutError("QueuePool limit reached")

    @app.get("/err/500")
    def err_500():
        raise RuntimeError("SECRET_INTERNAL_TOKEN_9911 crashed in render.py")

    @app.get("/err/api-error")
    def err_api_error():
        raise api_errors.APIError(
            409,
            "custom conflict message",
            code="conflict",
            retryable=False,
            details={"resource_id": "res-42"},
        )

    return app


def test_http_exception_error_classes():
    client = TestClient(_make_isolated_app())

    body = _assert_envelope(
        client.get("/err/400"), expected_status=400, expected_code="bad_request", expected_retryable=False
    )
    assert body["detail"] == "bad input"

    r401 = client.get("/err/401")
    body = _assert_envelope(r401, expected_status=401, expected_code="unauthorized", expected_retryable=False)
    assert r401.headers["www-authenticate"] == "Bearer"
    assert body["detail"] == "missing bearer token"

    _assert_envelope(client.get("/err/403"), expected_status=403, expected_code="forbidden", expected_retryable=False)
    _assert_envelope(client.get("/err/404"), expected_status=404, expected_code="not_found", expected_retryable=False)
    _assert_envelope(
        client.get("/does-not-exist"), expected_status=404, expected_code="not_found", expected_retryable=False
    )
    _assert_envelope(
        client.delete("/err/400"), expected_status=405, expected_code="method_not_allowed", expected_retryable=False
    )
    _assert_envelope(client.get("/err/409"), expected_status=409, expected_code="conflict", expected_retryable=False)
    _assert_envelope(
        client.get("/err/409-idempotency"),
        expected_status=409,
        expected_code="idempotency_conflict",
        expected_retryable=False,
    )

    body_dict = _assert_envelope(
        client.get("/err/409-dict"),
        expected_status=409,
        expected_code="conflict",
        expected_retryable=False,
        expect_details=True,
    )
    assert body_dict["detail"] == {"detail": "duplicate publication", "existing_id": "pub-123"}
    assert body_dict["error"]["message"] == "duplicate publication"
    assert body_dict["error"]["details"] == {"existing_id": "pub-123"}

    _assert_envelope(client.get("/err/410"), expected_status=410, expected_code="gone", expected_retryable=False)
    _assert_envelope(
        client.get("/err/413"), expected_status=413, expected_code="payload_too_large", expected_retryable=False
    )

    body_422 = _assert_envelope(
        client.get("/err/422-list"),
        expected_status=422,
        expected_code="validation_error",
        expected_retryable=False,
        expect_details=True,
    )
    assert body_422["detail"] == [{"type": "value_error", "loc": ["body", "voice"], "msg": "voice not installed"}]
    assert body_422["error"]["details"]["errors"] == body_422["detail"]

    _assert_envelope(client.get("/err/502"), expected_status=502, expected_code="bad_gateway", expected_retryable=True)

    r503 = client.get("/err/503-storage")
    body_503 = _assert_envelope(
        r503, expected_status=503, expected_code="storage_unavailable", expected_retryable=True, expect_details=True
    )
    assert r503.headers["retry-after"] == "30"
    assert body_503["error"]["details"]["retry_after_s"] == 30

    body_api = _assert_envelope(
        client.get("/err/api-error"),
        expected_status=409,
        expected_code="conflict",
        expected_retryable=False,
        expect_details=True,
    )
    assert body_api["error"]["details"] == {"resource_id": "res-42"}


def test_request_validation_error_reuses_public_errors_and_never_echoes_secrets():
    client = TestClient(_make_isolated_app())
    secret = "TOP_SECRET_VALUE_8821"
    r = client.post("/err/validate", json={"topic": secret + "x" * 100})
    body = _assert_envelope(
        r, expected_status=422, expected_code="validation_error", expected_retryable=False, expect_details=True
    )
    assert secret not in r.text
    assert isinstance(body["detail"], list) and body["detail"]
    assert all(set(item) == {"loc", "msg", "type"} for item in body["detail"])
    assert body["error"]["details"]["errors"] == body["detail"]

    # Non-finite JSON value (NaN) must not crash JSON serialization.
    r_nan = client.post(
        "/err/validate",
        content='{"topic": "valid topic", "speed": NaN}',
        headers={"Content-Type": "application/json"},
    )
    _assert_envelope(r_nan, expected_status=422, expected_code="validation_error", expected_retryable=False)


def test_rate_limit_concurrency_and_quota_429_envelopes():
    client = TestClient(_make_isolated_app())

    r_rate = client.get("/err/429-rate")
    body_rate = _assert_envelope(
        r_rate, expected_status=429, expected_code="rate_limited", expected_retryable=True, expect_details=True
    )
    assert r_rate.headers["retry-after"] == "12"
    assert r_rate.headers["x-ratelimit-remaining"] == "0"
    assert body_rate["detail"] == "rate limit exceeded"
    assert body_rate["error"]["details"]["retry_after_s"] == 12

    r_conc = client.get("/err/429-concurrency")
    body_conc = _assert_envelope(
        r_conc,
        expected_status=429,
        expected_code="concurrency_limit_reached",
        expected_retryable=True,
        expect_details=True,
    )
    assert r_conc.headers["retry-after"] == "30"
    assert body_conc["error"]["details"]["retry_after_s"] == 30

    r_quota = client.get("/err/429-quota")
    body_quota = _assert_envelope(
        r_quota, expected_status=429, expected_code="quota_exceeded", expected_retryable=True, expect_details=True
    )
    assert r_quota.headers["retry-after"] == "3600"
    assert body_quota["error"]["details"]["retry_after_s"] == 3600


def test_sqlalchemy_exception_handlers():
    client = TestClient(_make_isolated_app())

    body_data = _assert_envelope(
        client.get("/err/data-error"), expected_status=422, expected_code="validation_error", expected_retryable=False
    )
    assert body_data["detail"] == "a value in this request cannot be stored"

    r_op = client.get("/err/op-error")
    body_op = _assert_envelope(
        r_op, expected_status=503, expected_code="database_unavailable", expected_retryable=True, expect_details=True
    )
    assert r_op.headers["retry-after"] == "5"
    assert body_op["error"]["details"]["retry_after_s"] == 5

    r_pool = client.get("/err/pool-timeout")
    body_pool = _assert_envelope(
        r_pool, expected_status=503, expected_code="server_busy", expected_retryable=True, expect_details=True
    )
    assert r_pool.headers["retry-after"] == "1"
    assert body_pool["error"]["details"]["retry_after_s"] == 1


def test_unhandled_exception_500_never_leaks_stack_trace_and_preserves_request_id():
    client = TestClient(_make_isolated_app(), raise_server_exceptions=False)

    # Client-supplied valid X-Request-ID is echoed on 500.
    r = client.get("/err/500", headers={"X-Request-ID": "trace-500-test.01"})
    body = _assert_envelope(
        r, expected_status=500, expected_code="internal_error", expected_retryable=True, expect_details=False
    )
    assert body["detail"] == "internal server error"
    assert body["error"]["message"] == "internal server error"
    assert body["error"]["request_id"] == "trace-500-test.01"
    assert r.headers["x-request-id"] == "trace-500-test.01"
    assert "SECRET_INTERNAL_TOKEN_9911" not in r.text
    assert "Traceback" not in r.text
    assert "RuntimeError" not in r.text

    # Omitted X-Request-ID still generates a valid ID and matches header + body.
    r2 = client.get("/err/500")
    body2 = _assert_envelope(
        r2, expected_status=500, expected_code="internal_error", expected_retryable=True, expect_details=False
    )
    assert len(body2["error"]["request_id"]) == 32


def test_x_request_id_generation_and_echo_on_errors():
    client = TestClient(_make_isolated_app())

    r_echo = client.get("/err/404", headers={"X-Request-ID": "req_valid-1234.56"})
    body_echo = _assert_envelope(r_echo, expected_status=404, expected_code="not_found")
    assert body_echo["error"]["request_id"] == "req_valid-1234.56"

    r_missing = client.get("/err/404")
    body_missing = _assert_envelope(r_missing, expected_status=404, expected_code="not_found")
    assert len(body_missing["error"]["request_id"]) == 32

    r_invalid = client.get("/err/404", headers={"X-Request-ID": "bad id with spaces!"})
    body_invalid = _assert_envelope(r_invalid, expected_status=404, expected_code="not_found")
    assert body_invalid["error"]["request_id"] != "bad id with spaces!"
    assert len(body_invalid["error"]["request_id"]) == 32


def test_inflight_limit_middleware_returns_error_envelope():
    async def run() -> None:
        async def noop(_scope, _receive, _send) -> None:
            return None

        mw = InflightLimitMiddleware(noop, limit=1)
        mw.inflight = 1
        sent: list[dict] = []

        async def send(msg: dict) -> None:
            sent.append(msg)

        async def receive() -> dict:
            return {"type": "http.request"}

        scope = {
            "type": "http",
            "path": "/v1/jobs",
            "headers": [(b"x-request-id", b"trace-overload-01")],
        }
        await mw(scope, receive, send)
        assert sent[0]["status"] == 503
        headers = dict(sent[0]["headers"])
        assert headers[b"retry-after"] == b"1"
        assert headers[b"x-request-id"] == b"trace-overload-01"
        payload = json.loads(sent[1]["body"])
        assert payload["detail"] == "server busy, retry shortly"
        assert payload["error"] == {
            "code": "server_busy",
            "message": "server busy, retry shortly",
            "status": 503,
            "retryable": True,
            "request_id": "trace-overload-01",
            "details": {"retry_after_s": 1},
        }

    asyncio.run(run())


def test_error_catalog_codes_are_snake_case_and_documented():
    docs_path = Path(__file__).resolve().parents[1] / "docs" / "ERRORS.md"
    assert docs_path.is_file(), "docs/ERRORS.md must exist"
    doc_text = docs_path.read_text()
    for spec in api_errors.ERROR_CATALOG:
        assert _SNAKE_RE.fullmatch(spec.code), f"error code not snake_case: {spec.code}"
        assert f"`{spec.code}`" in doc_text, f"error code {spec.code!r} missing from docs/ERRORS.md"


def test_openapi_declares_error_response_schema_on_all_routes():
    schema = openapi_doc.build(main_app)
    schemas = schema["components"]["schemas"]
    assert "ErrorResponse" in schemas
    assert "ErrorBody" in schemas
    body_props = schemas["ErrorBody"]["properties"]
    assert {"code", "message", "status", "retryable", "request_id", "details"} <= set(body_props)
    assert {"code", "message", "status", "retryable", "request_id"} == set(schemas["ErrorBody"]["required"])
    assert {"detail", "error"} <= set(schemas["ErrorResponse"]["properties"])

    for path, item in schema["paths"].items():
        is_descript = path.startswith("/v1/descript/")
        for method, op in item.items():
            responses = op["responses"]
            if is_descript:
                # Descript compatibility routes preserve their published OpenAPI response set.
                assert "500" not in responses, f"{method} {path} unexpectedly injected 500"
                assert "default" not in responses, f"{method} {path} unexpectedly injected default"
                for code in ("401", "429"):
                    ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
                    assert ref == "#/components/schemas/DescriptError", f"{method} {path} {code} ref={ref}"
                continue
            for code in ("500", "default"):
                assert code in responses, f"{method} {path} missing {code} response"
                ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
                assert ref == "#/components/schemas/ErrorResponse", f"{method} {path} {code} ref={ref}"
            if path not in openapi_doc.PUBLIC_PATHS:
                for code in ("401", "429"):
                    ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
                    assert ref == "#/components/schemas/ErrorResponse", f"{method} {path} {code} ref={ref}"
            if "422" in responses:
                ref = responses["422"]["content"]["application/json"]["schema"]["$ref"]
                assert ref == "#/components/schemas/ErrorResponse", f"{method} {path} 422 ref={ref}"


def test_sweep_unauthenticated_and_routing_errors_on_real_app():
    """Sweep a sample of real app routes without auth / with bad methods / unknown paths."""
    client = TestClient(main_app)
    cases = [
        ("GET", "/v1/does-not-exist", {}, 404, "not_found"),
        ("DELETE", "/health", {}, 405, "method_not_allowed"),
        ("GET", "/v1/jobs", {}, 401, "unauthorized"),
        ("POST", "/v1/jobs", {"json": {"topic": "hi"}}, 401, "unauthorized"),
        ("GET", "/v1/drafts", {}, 401, "unauthorized"),
        ("GET", "/v1/channels", {}, 401, "unauthorized"),
        ("GET", "/v1/presets", {}, 401, "unauthorized"),
        ("GET", "/v1/publications", {}, 401, "unauthorized"),
        ("GET", "/v1/uploads", {}, 401, "unauthorized"),
        ("GET", "/v1/keys", {}, 401, "unauthorized"),
        ("GET", "/v1/templates", {}, 401, "unauthorized"),
        ("GET", "/v1/voices", {}, 401, "unauthorized"),
        ("GET", "/v1/studio/projects", {}, 401, "unauthorized"),
        ("GET", "/v1/agent/conversations", {}, 401, "unauthorized"),
        ("GET", "/v1/creative/elements", {}, 401, "unauthorized"),
        ("GET", "/v1/assets", {}, 401, "unauthorized"),
        ("GET", "/v1/caption-styles", {}, 401, "unauthorized"),
        ("GET", "/v1/catalog/models", {}, 401, "unauthorized"),
        ("GET", "/v1/media/not-a-valid-token", {}, 403, "forbidden"),
    ]
    for method, path, kwargs, expected_status, expected_code in cases:
        rid = f"sweep-{method.lower()}-{abs(hash(path)) % 100000:05d}"
        resp = client.request(method, path, headers={"X-Request-ID": rid}, **kwargs)
        body = _assert_envelope(resp, expected_status=expected_status, expected_code=expected_code)
        assert body["error"]["request_id"] == rid


@pytest.mark.db
def test_sweep_authenticated_routes_with_bad_input(client, make_tenant):
    """Hit a broad sample of authenticated routes on the real app with bad input and assert the error envelope."""
    _, headers = make_tenant("err-sweep", plan="business")
    fake_uuid = "00000000-0000-4000-8000-000000000099"
    cases: list[tuple[str, str, dict, int, str]] = [
        ("POST", "/v1/jobs", {"json": {"topic": "x"}}, 422, "validation_error"),
        (
            "POST",
            "/v1/jobs",
            {"content": "{bad json", "headers": {"Content-Type": "application/json"}},
            422,
            "validation_error",
        ),
        ("GET", "/v1/jobs/not-a-uuid", {}, 422, "validation_error"),
        ("GET", f"/v1/jobs/{fake_uuid}", {}, 404, "not_found"),
        ("GET", "/v1/jobs?limit=99999", {}, 422, "validation_error"),
        ("POST", "/v1/drafts", {"json": {"topic": "a"}}, 422, "validation_error"),
        ("GET", f"/v1/drafts/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/channels", {"json": {"slug": "", "name": ""}}, 422, "validation_error"),
        ("GET", f"/v1/channels/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/presets", {"json": {}}, 422, "validation_error"),
        ("GET", f"/v1/presets/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/publications", {"json": {"job_id": "not-a-uuid"}}, 422, "validation_error"),
        ("GET", f"/v1/publications/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/uploads", {"json": {"filename": "", "size_bytes": -5}}, 422, "validation_error"),
        ("GET", f"/v1/uploads/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/clips/suggest", {"json": {}}, 422, "validation_error"),
        ("GET", "/v1/analytics?days=0", {}, 422, "validation_error"),
        ("GET", "/v1/catalog/types/no-such-type", {}, 404, "not_found"),
        ("GET", "/v1/caption-styles/no-such-style", {}, 404, "not_found"),
        ("GET", f"/v1/studio/projects/{fake_uuid}", {}, 404, "not_found"),
        ("POST", "/v1/keys/not-a-uuid/revoke", {}, 422, "validation_error"),
        ("POST", f"/v1/keys/{fake_uuid}/revoke", {}, 404, "not_found"),
    ]
    for idx, (method, path, kwargs, expected_status, expected_code) in enumerate(cases):
        extra_headers = dict(kwargs.pop("headers", {}))
        rid = f"auth-sweep-{idx:03d}"
        resp = client.request(method, path, headers={**headers, "X-Request-ID": rid, **extra_headers}, **kwargs)
        body = _assert_envelope(resp, expected_status=expected_status, expected_code=expected_code)
        assert body["error"]["request_id"] == rid


@pytest.mark.db
def test_real_rate_limit_429_returns_envelope_and_retry_after(client, make_tenant, monkeypatch):
    from video_studio import api
    from video_studio.ratelimit import LIMITS, Limit, MemoryRateLimiter

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    monkeypatch.setitem(LIMITS, "write", Limit(1, 0.01))
    monkeypatch.setattr(api, "_LIMITER", MemoryRateLimiter())
    _, h = make_tenant("rl-env", plan="business")

    first = client.post("/v1/jobs", json={"topic": "first allowed job"}, headers=h)
    assert first.status_code == 202
    second = client.post(
        "/v1/jobs",
        json={"topic": "second throttled job"},
        headers={**h, "X-Request-ID": "rl-envelope-01"},
    )
    body = _assert_envelope(
        second, expected_status=429, expected_code="rate_limited", expected_retryable=True, expect_details=True
    )
    assert body["detail"] == "rate limit exceeded"
    assert int(second.headers["Retry-After"]) >= 1
    assert body["error"]["details"]["retry_after_s"] == int(second.headers["Retry-After"])
    assert body["error"]["request_id"] == "rl-envelope-01"
