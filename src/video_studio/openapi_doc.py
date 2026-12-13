"""OpenAPI document: bearer-key security, tags and the shared error responses."""

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from video_studio.api_errors import ErrorResponse
from video_studio.config import PRODUCTION_PUBLIC_BASE_URL, get_settings

PUBLIC_PATHS = {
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

DESCRIPTION = """Tenant-scoped video API. Workspace calls carry `Authorization: Bearer <API key>`.

Work that takes time (renders, edits, exports) answers `202` with a job; poll `GET /v1/jobs/{id}`
(`?wait_s=` long-polls) until `status` is final, then fetch `GET /v1/jobs/{id}/files`.
Calls are rate limited per key: a `429` carries `Retry-After`.
All native 4xx/5xx responses return the `ErrorResponse` envelope (with `X-Request-ID`; see `docs/ERRORS.md`)."""


def _error_content() -> dict:
    return {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}


def _auth_errors() -> dict[str, dict]:
    return {
        "401": {
            "description": "Missing, invalid or revoked API key.",
            "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
            "content": _error_content(),
        },
        "429": {
            "description": "Rate limit, concurrency limit, or quota exceeded; wait `Retry-After` seconds.",
            "headers": {
                "Retry-After": {
                    "description": "Seconds to wait before retrying.",
                    "schema": {"type": "integer"},
                }
            },
            "content": _error_content(),
        },
    }


def _universal_errors() -> dict[str, dict]:
    return {
        "500": {"description": "Internal server error.", "content": _error_content()},
        "default": {"description": "Error response envelope (see docs/ERRORS.md).", "content": _error_content()},
    }


def _tag(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if parts[:1] == ["v1"] and len(parts) > 1:
        return parts[1]
    return "ops"


def _request_schema(schema: dict, request_model, prefix: str) -> None:
    request = request_model.model_json_schema(ref_template="#/components/schemas/" + prefix + "{model}")
    models = schema["components"].setdefault("schemas", {})
    for name, model in request.pop("$defs", {}).items():
        models[f"{prefix}{name}"] = model
    models[f"{prefix}Request"] = request


def _register_error_schemas(schema: dict) -> None:
    models = schema.setdefault("components", {}).setdefault("schemas", {})
    error_schema = ErrorResponse.model_json_schema(ref_template="#/components/schemas/{model}")
    for name, model in error_schema.pop("$defs", {}).items():
        models[name] = model
    models["ErrorResponse"] = error_schema


def _attach_error_schemas(op: dict, *, is_descript: bool) -> None:
    responses = op.setdefault("responses", {})
    if is_descript:
        # DescriptRoute returns 400 for input errors and publishes an exact Descript-compatible
        # response map; strip FastAPI's auto-generated 422 without injecting extra 500/default entries.
        validation = responses.get("422", {}).get("content", {}).get("application/json", {})
        if validation.get("schema", {}).get("$ref") == "#/components/schemas/HTTPValidationError":
            del responses["422"]
        return
    validation = responses.get("422", {}).get("content", {}).get("application/json", {})
    if validation.get("schema", {}).get("$ref") == "#/components/schemas/HTTPValidationError":
        responses["422"] = {"description": "Validation Error", "content": _error_content()}
    for code, resp in list(responses.items()):
        if code.isdigit() and 400 <= int(code) <= 599 and "content" not in resp:
            resp["content"] = _error_content()
    for code, response in _universal_errors().items():
        responses.setdefault(code, response)


def _servers() -> list[dict[str, str]]:
    configured = get_settings().public_base_url.rstrip("/")
    if configured == PRODUCTION_PUBLIC_BASE_URL:
        return [{"url": PRODUCTION_PUBLIC_BASE_URL, "description": "Production"}]
    return [
        {"url": configured, "description": "Configured server"},
        {"url": PRODUCTION_PUBLIC_BASE_URL, "description": "Production"},
    ]


def build(app: FastAPI) -> dict:
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=DESCRIPTION,
        routes=app.routes,
        servers=_servers(),
    )
    _register_error_schemas(schema)
    if "/v1/creative/renders" in schema["paths"]:
        from video_studio.creative_render_job import RenderRequest

        _request_schema(schema, RenderRequest, "CreativeRender")
    if "/v1/creative/batches" in schema["paths"]:
        from video_studio.creative_batch_api import BatchRequest

        _request_schema(schema, BatchRequest, "CreativeBatch")
    schema["components"].setdefault("securitySchemes", {})["ApiKey"] = {
        "type": "http",
        "scheme": "bearer",
        "description": "API key issued for the tenant.",
    }
    for path, item in schema["paths"].items():
        is_descript = path.startswith("/v1/descript/")
        for op in item.values():
            op["tags"] = [_tag(path)]
            _attach_error_schemas(op, is_descript=is_descript)
            if path in PUBLIC_PATHS:
                continue
            op["security"] = [{"ApiKey": []}]
            for code, response in _auth_errors().items():
                op["responses"].setdefault(code, response)
    return schema


def install(app: FastAPI) -> None:
    def openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = build(app)
        return app.openapi_schema

    app.openapi = openapi
