from video_studio.api import app

PUBLIC = {
    "/health",
    "/ready",
    "/metrics",
    "/llms.txt",
    "/v1/media/{token}",
    "/v1/studio/shared/{slug}",
    "/v1/billing/webhook",
    "/v1/billing/plans",
    "/v1/auth/signup",
    "/v1/auth/login",
    "/v1/auth/logout",
    "/v1/auth/verify-email",
    "/v1/auth/password-reset/request",
    "/v1/auth/password-reset/confirm",
}


def _ops():
    for path, item in app.openapi()["paths"].items():
        for method, op in item.items():
            yield path, method, op


def test_bearer_scheme_is_declared():
    scheme = app.openapi()["components"]["securitySchemes"]["ApiKey"]
    assert scheme["type"] == "http" and scheme["scheme"] == "bearer"


def test_tenant_routes_require_the_key_and_public_routes_do_not():
    for path, method, op in _ops():
        if path in PUBLIC:
            assert not op.get("security"), f"{method} {path} must be public"
        else:
            assert op.get("security") == [{"ApiKey": []}], f"{method} {path} must require the key"


def test_every_operation_has_a_tag_and_the_error_responses():
    for path, method, op in _ops():
        assert op.get("tags"), f"{method} {path} has no tag"
        if path not in PUBLIC:
            assert {"401", "429"} <= set(op["responses"]), f"{method} {path} lacks 401/429"


def test_description_explains_auth_and_async_jobs():
    info = app.openapi()["info"]
    assert "Bearer" in info["description"] and "202" in info["description"]


def test_schema_is_built_once():
    assert app.openapi() is app.openapi()
