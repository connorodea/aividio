"""OpenAPI document: bearer-key security, tags and the shared error responses."""

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

PUBLIC_PATHS = {
    "/health",
    "/ready",
    "/metrics",
    "/llms.txt",
    "/v1/media/{token}",
    "/v1/studio/shared/{slug}",
    "/v1/billing/webhook",
}

DESCRIPTION = """Tenant-scoped video API. Workspace calls carry `Authorization: Bearer <API key>`.

Work that takes time (renders, edits, exports) answers `202` with a job; poll `GET /v1/jobs/{id}`
(`?wait_s=` long-polls) until `status` is final, then fetch `GET /v1/jobs/{id}/files`.
Calls are rate limited per key: a `429` carries `Retry-After`."""

_ERRORS = {
    "401": {"description": "Missing, invalid or revoked API key."},
    "429": {"description": "Rate limit exceeded; wait `Retry-After` seconds."},
}


def _tag(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if parts[:1] == ["v1"] and len(parts) > 1:
        return parts[1]
    return "ops"


def build(app: FastAPI) -> dict:
    schema = get_openapi(title=app.title, version=app.version, description=DESCRIPTION, routes=app.routes)
    if "/v1/creative/renders" in schema["paths"]:
        from video_studio.creative_render_job import RenderRequest

        request = RenderRequest.model_json_schema(ref_template="#/components/schemas/CreativeRender{model}")
        models = schema["components"].setdefault("schemas", {})
        for name, model in request.pop("$defs", {}).items():
            models[f"CreativeRender{name}"] = model
        models["CreativeRenderRequest"] = request
    schema["components"].setdefault("securitySchemes", {})["ApiKey"] = {
        "type": "http",
        "scheme": "bearer",
        "description": "API key issued for the tenant.",
    }
    for path, item in schema["paths"].items():
        for op in item.values():
            op["tags"] = [_tag(path)]
            if path in PUBLIC_PATHS:
                continue
            op["security"] = [{"ApiKey": []}]
            if path.startswith("/v1/descript/"):
                # DescriptRoute returns 400 for input errors. Keep intentional 422 operation responses.
                validation = op["responses"].get("422", {}).get("content", {}).get("application/json", {})
                if validation.get("schema", {}).get("$ref") == "#/components/schemas/HTTPValidationError":
                    del op["responses"]["422"]
            for code, response in _ERRORS.items():
                op["responses"].setdefault(code, response)
    return schema


def install(app: FastAPI) -> None:
    def openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = build(app)
        return app.openapi_schema

    app.openapi = openapi
