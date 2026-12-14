"""Automated route-auth coverage gate and proxy-trust regression tests.

Inspects the live FastAPI dependency graph (`app.routes`, including every
included `APIRouter` and mounted sub-router) so no future PR can accidentally
expose an unauthenticated route. Every route must either:

1. Depend on `video_studio.api.current_tenant` (`TenantId`),
2. Be the `/metrics` endpoint protected by `VS_METRICS_TOKEN`, OR
3. Appear in `ROUTE_AUTH_ALLOWLIST` with an explicit auth mechanism and
   security rationale (`public_probe`, `signed_token`, `webhook_hmac`, or
   `loopback_preview`).

Also verifies dynamically that:
- registering an unauthenticated `/v1/_test_unauthed` route fails the gate,
- every `webhook_hmac` route rejects missing and forged signatures when its
  webhook secret is configured,
- `/metrics` rejects missing and invalid bearer tokens, and
- `deploy/server/compose.prod.yaml` does not trust `--forwarded-allow-ips *`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import BaseRoute, Mount, Route, WebSocketRoute

from video_studio.api import TenantId, app, current_tenant
from video_studio.config import get_settings
from video_studio.db import get_session

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PROD = REPO_ROOT / "deploy" / "server" / "compose.prod.yaml"

ALLOWED_MECHANISMS = frozenset({"public_probe", "public_auth", "signed_token", "webhook_hmac", "loopback_preview"})

# FastAPI dependencies that satisfy tenant/admin authentication.
AUTH_DEPENDENCY_CALLABLES: frozenset[Callable[..., Any]] = frozenset({current_tenant})

# Routes enforcing dedicated bearer-token auth inside the handler rather than `TenantId`.
METRICS_AUTH_ROUTES: frozenset[tuple[str, str]] = frozenset({("GET", "/metrics")})


@dataclass(frozen=True)
class AllowlistEntry:
    mechanism: str
    rationale: str


# Explicit, reviewed allowlist for routes that do not depend on `current_tenant`.
# Adding an entry here requires a security review of its auth boundary.
ROUTE_AUTH_ALLOWLIST: dict[tuple[str, str], AllowlistEntry] = {
    # --- Public probes, static docs, and non-tenant assets (public_probe) ---
    ("GET", "/health"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Liveness probe returning version and status only; no tenant data.",
    ),
    ("GET", "/ready"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Readiness probe checking DB/Redis/storage/config status; no tenant data.",
    ),
    ("GET", "/llms.txt"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Public API summary for LLM agents; no tenant data.",
    ),
    ("GET", "/v1/caption-styles/{style_id}/preview.png"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Static built-in caption style preview image used by dashboard <img> tags; no tenant data.",
    ),
    ("GET", "/v1/billing/plans"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Public subscription plan catalog for pricing page and CLI; no tenant data.",
    ),
    # --- Free zero-login public search-traffic tools (VS-09-005; per-IP rate-limited, no tenant data) ---
    ("GET", "/tools"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Public SEO index page for free zero-login video tools; no tenant data.",
    ),
    ("GET", "/tools/{tool_slug}"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Public SEO tool landing page for free zero-login video tools; no tenant data.",
    ),
    ("GET", "/v1/public-tools"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Public catalog of zero-login free tools and per-IP rate limits; no tenant data.",
    ),
    ("POST", "/v1/public-tools/script"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Zero-login script generator; per-IP rate-limited, offline fallback, no tenant data.",
    ),
    ("POST", "/v1/public-tools/hooks"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Zero-login hook generator; per-IP rate-limited, offline fallback, no tenant data.",
    ),
    ("POST", "/v1/public-tools/safe-zone/check"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Zero-login 9:16 safe-zone checker; per-IP rate-limited, stateless, no tenant data.",
    ),
    ("POST", "/v1/public-tools/safe-zone/guide.png"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Zero-login 9:16 safe-zone PNG guide; per-IP rate-limited, stateless, no tenant data.",
    ),
    ("POST", "/v1/public-tools/subtitles/convert"): AllowlistEntry(
        mechanism="public_probe",
        rationale="Zero-login SRT/VTT/TXT subtitle converter; per-IP rate-limited, stateless, no tenant data.",
    ),
    # --- Public self-serve authentication bootstrap routes (public_auth) ---
    ("POST", "/v1/auth/signup"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Self-serve account creation; IP+email rate-limited with anti-enumeration 202 response.",
    ),
    ("POST", "/v1/auth/login"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Email+password login; IP+email rate-limited with constant-time dummy password check.",
    ),
    ("POST", "/v1/auth/logout"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Browser session revocation; enforces verify_cookie_csrf whenever a session cookie is present.",
    ),
    ("POST", "/v1/auth/password-reset/request"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Self-serve password reset request; IP+email rate-limited with anti-enumeration response.",
    ),
    ("POST", "/v1/auth/oidc/{slug}/start"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Business-plan OIDC PKCE login initiation; IP rate-limited and stores single-use state/nonce.",
    ),
    ("POST", "/v1/auth/oidc/{slug}/callback"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Business-plan OIDC PKCE callback; single-use state, JWKS ID token verification, IP rate-limited.",
    ),
    ("POST", "/v1/auth/magic-link/request"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Passwordless magic sign-in link request; IP+email rate-limited with anti-enumeration 202 response.",
    ),
    ("POST", "/v1/auth/welcome/exchange"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Post-payment Polar checkout exchange; server-verifies checkout_id with Polar API, IP rate-limited.",
    ),
    ("POST", "/v1/billing/public-checkout"): AllowlistEntry(
        mechanism="public_auth",
        rationale="Public Polar hosted checkout initiation before account creation; IP rate-limited.",
    ),
    ("GET", "/openapi.json"): AllowlistEntry(
        mechanism="public_probe",
        rationale="FastAPI OpenAPI schema; public API specification with no tenant data.",
    ),
    ("GET", "/docs"): AllowlistEntry(
        mechanism="public_probe",
        rationale="FastAPI Swagger UI; public API documentation with no tenant data.",
    ),
    ("GET", "/docs/oauth2-redirect"): AllowlistEntry(
        mechanism="public_probe",
        rationale="FastAPI Swagger OAuth2 redirect helper; static page with no tenant data.",
    ),
    ("GET", "/redoc"): AllowlistEntry(
        mechanism="public_probe",
        rationale="FastAPI ReDoc UI; public API documentation with no tenant data.",
    ),
    # --- Inbound webhooks verified by HMAC signatures (webhook_hmac) ---
    ("POST", "/v1/billing/webhook"): AllowlistEntry(
        mechanism="webhook_hmac",
        rationale="Stripe webhook verified via Stripe-Signature HMAC-SHA256 (VS_STRIPE_WEBHOOK_SECRET).",
    ),
    ("POST", "/v1/billing/polar/webhook"): AllowlistEntry(
        mechanism="webhook_hmac",
        rationale="Polar webhook verified via Standard Webhooks HMAC-SHA256 (VS_POLAR_WEBHOOK_SECRET).",
    ),
    ("POST", "/v1/fish-agent/webhooks/inbound"): AllowlistEntry(
        mechanism="webhook_hmac",
        rationale="Fish Audio inbound call webhook verified via X-Fish-Webhook-Signature HMAC-SHA256.",
    ),
    ("POST", "/v1/fish-agent/webhooks/events"): AllowlistEntry(
        mechanism="webhook_hmac",
        rationale="Fish Audio post-call event webhook verified via X-Fish-Webhook-Signature HMAC-SHA256.",
    ),
    # --- Signed capability tokens & unlisted/public share tokens (signed_token) ---
    ("GET", "/v1/media/{token}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="HMAC-SHA256 signed download token binding tenant, job, filename, and expiry (storage.verify).",
    ),
    ("GET", "/v1/serve/media/{token}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="HMAC-SHA256 signed serve-asset download token verified by storage.verify(..., kind='serve_asset').",
    ),
    ("POST", "/v1/auth/verify-email"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Single-use hashed email verification token consumed atomically; IP rate-limited.",
    ),
    ("POST", "/v1/auth/password-reset/confirm"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Single-use hashed password reset token consumed atomically; IP rate-limited and revokes sessions.",
    ),
    ("POST", "/v1/auth/invites/accept"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Single-use hashed team invite token consumed atomically; IP rate-limited and creates session.",
    ),
    ("POST", "/v1/auth/magic-link/verify"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Single-use hashed passwordless magic sign-in token consumed atomically; IP rate-limited.",
    ),
    ("PUT", "/v1/studio/import-uploads/{job_id}/{artifact_id}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="3-hour HMAC-SHA256 signed PUT capability (?signature=vs_put_...) bound to job and artifact.",
    ),
    ("PUT", "/v1/studio/drive-media/uploads/{job_id}/{artifact_id}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="3-hour HMAC-SHA256 signed PUT capability (?signature=vs_put_...) bound to drive import item.",
    ),
    ("GET", "/v1/studio/shared/{slug}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Public/unlisted share page addressed by 128-bit slug; enforces shared visibility in _page.",
    ),
    ("GET", "/v1/studio/shared/{slug}/media/{token}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Shared publication media download; checks shared visibility and HMAC-SHA256 signed ticket.",
    ),
    ("GET", "/v1/studio/shared/{slug}/playback/{revision}"): AllowlistEntry(
        mechanism="signed_token",
        rationale="Shared publication playback; checks shared visibility and constant-time HMAC revision token.",
    ),
    # --- Direct-loopback local developer preview UI (loopback_preview) ---
    ("GET", "/fish-agent/preview"): AllowlistEntry(
        mechanism="loopback_preview",
        rationale="Local preview HTML; auto-connect CSRF cookie minted only on direct loopback without proxy headers.",
    ),
    ("GET", "/fish-agent/preview/feed"): AllowlistEntry(
        mechanism="loopback_preview",
        rationale="Preview feed requiring Bearer key or direct-loopback + CSRF (_resolve_preview_tenant).",
    ),
    ("POST", "/fish-agent/preview/session"): AllowlistEntry(
        mechanism="loopback_preview",
        rationale="Preview voice session requiring Bearer API key or direct-loopback + CSRF cookie/header.",
    ),
}


@dataclass(frozen=True)
class WebhookSignatureSpec:
    secret_attr: str
    secret_value: str
    signature_header: str
    bad_signature: str
    expected_reject_statuses: frozenset[int]


# Every route allowlisted as `webhook_hmac` must have a live verification spec below.
WEBHOOK_SIGNATURE_SPECS: dict[tuple[str, str], WebhookSignatureSpec] = {
    ("POST", "/v1/billing/webhook"): WebhookSignatureSpec(
        secret_attr="stripe_webhook_secret",
        secret_value="whsec_route_auth_coverage_stripe",
        signature_header="Stripe-Signature",
        bad_signature="t=1700000000,v1=" + "0" * 64,
        expected_reject_statuses=frozenset({400, 401}),
    ),
    ("POST", "/v1/billing/polar/webhook"): WebhookSignatureSpec(
        secret_attr="polar_webhook_secret",
        secret_value="polar_whs_route_auth_coverage_secret",
        signature_header="webhook-signature",
        bad_signature="v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        expected_reject_statuses=frozenset({401}),
    ),
    ("POST", "/v1/fish-agent/webhooks/inbound"): WebhookSignatureSpec(
        secret_attr="fish_webhook_secret",
        secret_value="whsec_route_auth_coverage_fish",
        signature_header="X-Fish-Webhook-Signature",
        bad_signature="t=1700000000,v1=" + "0" * 64,
        expected_reject_statuses=frozenset({401}),
    ),
    ("POST", "/v1/fish-agent/webhooks/events"): WebhookSignatureSpec(
        secret_attr="fish_webhook_secret",
        secret_value="whsec_route_auth_coverage_fish",
        signature_header="X-Fish-Webhook-Signature",
        bad_signature="t=1700000000,v1=" + "0" * 64,
        expected_reject_statuses=frozenset({401}),
    ),
}


@dataclass(frozen=True)
class InspectedRoute:
    method: str
    path: str
    endpoint_name: str
    dependencies: frozenset[Callable[..., Any]]


def _collect_dependant_callables(dependant: Dependant | None) -> set[Callable[..., Any]]:
    """Recursively gather every dependency callable in a FastAPI Dependant tree."""
    found: set[Callable[..., Any]] = set()
    if dependant is None:
        return found
    if dependant.call is not None:
        found.add(dependant.call)
    for sub in dependant.dependencies:
        found.update(_collect_dependant_callables(sub))
    return found


def _iter_expanded_routes(
    routes: Iterable[BaseRoute],
    prefix: str = "",
    inherited_deps: tuple[Any, ...] = (),
) -> Iterator[InspectedRoute]:
    """Expand `app.routes`, traversing FastAPI `_IncludedRouter` wrappers and `Mount`s."""
    for route in routes:
        # FastAPI >=0.159 stores included APIRouters as lazy `_IncludedRouter` wrappers.
        original_router = getattr(route, "original_router", None)
        include_context = getattr(route, "include_context", None)
        if original_router is not None and include_context is not None:
            sub_prefix = prefix + (getattr(include_context, "prefix", "") or "")
            sub_deps = inherited_deps + tuple(getattr(include_context, "dependencies", ()) or ())
            yield from _iter_expanded_routes(original_router.routes, sub_prefix, sub_deps)
            continue

        if isinstance(route, Mount) and getattr(route, "routes", None):
            yield from _iter_expanded_routes(route.routes, prefix + (route.path or ""), inherited_deps)
            continue

        deps: set[Callable[..., Any]] = set()
        if hasattr(route, "dependant"):
            deps.update(_collect_dependant_callables(route.dependant))
        for dep in inherited_deps:
            dep_fn = getattr(dep, "dependency", None)
            if dep_fn is not None:
                deps.add(dep_fn)

        full_path = prefix + getattr(route, "path", "")
        endpoint = getattr(route, "endpoint", None)
        endpoint_name = (
            f"{getattr(endpoint, '__module__', '')}.{getattr(endpoint, '__qualname__', repr(endpoint))}"
            if endpoint is not None
            else repr(route)
        )

        if isinstance(route, APIRoute):
            methods = sorted((route.methods or set()) - {"HEAD", "OPTIONS"})
            for method in methods or ["GET"]:
                yield InspectedRoute(method, full_path, endpoint_name, frozenset(deps))
        elif isinstance(route, (APIWebSocketRoute, WebSocketRoute)):
            yield InspectedRoute("WEBSOCKET", full_path, endpoint_name, frozenset(deps))
        elif isinstance(route, Route):
            methods = sorted((route.methods or set()) - {"HEAD", "OPTIONS"})
            for method in methods or ["GET"]:
                yield InspectedRoute(method, full_path, endpoint_name, frozenset(deps))
        else:
            yield InspectedRoute(type(route).__name__, full_path, endpoint_name, frozenset(deps))


def collect_app_routes(target_app: FastAPI) -> list[InspectedRoute]:
    return list(_iter_expanded_routes(target_app.routes))


def assert_all_routes_protected(
    target_app: FastAPI,
    *,
    allowlist: dict[tuple[str, str], AllowlistEntry] = ROUTE_AUTH_ALLOWLIST,
    check_stale_allowlist: bool = True,
) -> list[InspectedRoute]:
    """Assert every route on `target_app` has auth dependency coverage or an allowlist entry."""
    inspected = collect_app_routes(target_app)
    seen_keys: set[tuple[str, str]] = set()
    unprotected: list[str] = []
    redundant_allowlist: list[str] = []

    for route in inspected:
        key = (route.method, route.path)
        seen_keys.add(key)
        has_auth_dep = bool(route.dependencies & AUTH_DEPENDENCY_CALLABLES)
        is_metrics_auth = key in METRICS_AUTH_ROUTES

        if has_auth_dep or is_metrics_auth:
            if key in allowlist:
                redundant_allowlist.append(f"{route.method} {route.path} ({route.endpoint_name})")
            continue

        entry = allowlist.get(key)
        if entry is None:
            unprotected.append(f"{route.method} {route.path} ({route.endpoint_name})")
            continue

        assert entry.mechanism in ALLOWED_MECHANISMS, (
            f"Allowlist entry {key} has invalid mechanism {entry.mechanism!r}; "
            f"must be one of {sorted(ALLOWED_MECHANISMS)}"
        )
        assert entry.rationale.strip(), f"Allowlist entry {key} must document a non-empty rationale"

    assert not unprotected, (
        "Unauthenticated route(s) detected without current_tenant/metrics auth or explicit allowlist review:\n"
        + "\n".join(f"  - {item}" for item in sorted(unprotected))
    )
    assert not redundant_allowlist, (
        "Allowlist contains route(s) that already enforce auth dependency (remove from ROUTE_AUTH_ALLOWLIST):\n"
        + "\n".join(f"  - {item}" for item in sorted(redundant_allowlist))
    )
    if check_stale_allowlist:
        stale = sorted(set(allowlist) - seen_keys)
        assert not stale, f"ROUTE_AUTH_ALLOWLIST contains route(s) no longer registered on app: {stale}"
    return inspected


def test_all_routes_require_auth_or_are_explicitly_allowlisted() -> None:
    inspected = assert_all_routes_protected(app)
    tenant_authed = [r for r in inspected if r.dependencies & AUTH_DEPENDENCY_CALLABLES]
    # Sanity floor: ensures `_IncludedRouter` traversal inspected included routers, not just top-level routes.
    assert len(inspected) >= 200, f"Expected >=200 expanded routes, got {len(inspected)}"
    assert len(tenant_authed) >= 190, f"Expected >=190 tenant-authenticated routes, got {len(tenant_authed)}"


def test_dummy_unauthenticated_route_fails_coverage_gate() -> None:
    """Registering an unauthenticated `/v1/_test_unauthed` route must fail the gate."""
    saved_routes = list(app.router.routes)
    try:

        @app.get("/v1/_test_unauthed")
        def _dummy_unauthed() -> dict[str, bool]:
            return {"ok": True}

        with pytest.raises(AssertionError, match=r"GET /v1/_test_unauthed"):
            assert_all_routes_protected(app)
    finally:
        app.router.routes[:] = saved_routes
        if hasattr(app.router, "_mark_routes_changed"):
            app.router._mark_routes_changed()
        app.openapi_schema = None


def test_included_router_unauthenticated_route_fails_and_authed_route_passes() -> None:
    """Routes mounted via `include_router` are inspected through `_IncludedRouter` wrappers."""
    probe_app = FastAPI()
    authed_router = APIRouter(prefix="/v1")

    @authed_router.get("/_test_authed")
    def _authed(_tenant_id: TenantId) -> dict[str, bool]:
        return {"ok": True}

    probe_app.include_router(authed_router)
    assert_all_routes_protected(probe_app, check_stale_allowlist=False)

    unauthed_router = APIRouter(prefix="/v1")

    @unauthed_router.post("/_test_unauthed_router")
    def _unauthed() -> dict[str, bool]:
        return {"ok": True}

    probe_app.include_router(unauthed_router)
    with pytest.raises(AssertionError, match=r"POST /v1/_test_unauthed_router"):
        assert_all_routes_protected(probe_app, check_stale_allowlist=False)


def test_every_allowlisted_webhook_route_enforces_signature_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `webhook_hmac` allowlist entry must reject missing and forged signatures when secrets are set."""
    allowlisted_webhooks = {key for key, entry in ROUTE_AUTH_ALLOWLIST.items() if entry.mechanism == "webhook_hmac"}
    assert allowlisted_webhooks, "Expected at least one webhook_hmac route in ROUTE_AUTH_ALLOWLIST"
    assert set(WEBHOOK_SIGNATURE_SPECS) == allowlisted_webhooks, (
        "WEBHOOK_SIGNATURE_SPECS must stay in 1:1 sync with webhook_hmac entries in ROUTE_AUTH_ALLOWLIST: "
        f"missing={sorted(allowlisted_webhooks - set(WEBHOOK_SIGNATURE_SPECS))}, "
        f"extra={sorted(set(WEBHOOK_SIGNATURE_SPECS) - allowlisted_webhooks)}"
    )

    client = TestClient(app)
    settings = get_settings()
    payload = b'{"event_type":"ping","id":"evt_route_auth_test"}'

    for (method, path), spec in sorted(WEBHOOK_SIGNATURE_SPECS.items()):
        monkeypatch.setattr(settings, spec.secret_attr, spec.secret_value)

        missing_sig = client.request(
            method,
            path,
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert missing_sig.status_code in spec.expected_reject_statuses, (
            f"{method} {path} accepted request without {spec.signature_header}: {missing_sig.status_code}"
        )

        forged_sig = client.request(
            method,
            path,
            content=payload,
            headers={"Content-Type": "application/json", spec.signature_header: spec.bad_signature},
        )
        assert forged_sig.status_code in spec.expected_reject_statuses, (
            f"{method} {path} accepted forged {spec.signature_header}: {forged_sig.status_code}"
        )


def test_metrics_route_enforces_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/metrics` fails closed (503) when unconfigured and rejects missing/wrong tokens (401) when set."""

    def _dummy_session() -> Iterator[None]:
        yield None

    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_session] = _dummy_session
    try:
        client = TestClient(app)
        settings = get_settings()

        monkeypatch.setattr(settings, "metrics_token", "")
        assert client.get("/metrics").status_code == 503

        monkeypatch.setattr(settings, "metrics_token", "metrics-secret-for-route-gate")
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)


def test_compose_prod_restricts_uvicorn_forwarded_allow_ips() -> None:
    """Production compose must not run Uvicorn with `--forwarded-allow-ips *`."""
    import yaml

    data = yaml.safe_load(COMPOSE_PROD.read_text())
    cmd = data["services"]["api"]["command"]
    assert isinstance(cmd, list), "Expected list-form uvicorn command in deploy/server/compose.prod.yaml"
    assert "--proxy-headers" in cmd
    assert "--forwarded-allow-ips" in cmd
    idx = cmd.index("--forwarded-allow-ips")
    value = cmd[idx + 1]
    assert value != "*", "deploy/server/compose.prod.yaml must not trust --forwarded-allow-ips *"
    assert "VS_FORWARDED_ALLOW_IPS" in value
    assert "127.0.0.1" in value
