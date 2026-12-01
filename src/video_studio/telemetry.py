"""Optional Sentry error tracking with strict privacy: no request bodies, cookies, auth headers or API keys leave."""

import contextlib
import hashlib
import logging
import re
from typing import Any

from video_studio import __version__
from video_studio.observability import redact_publication_links

_SENSITIVE_HEADERS = {"authorization", "cookie", "x-api-key", "stripe-signature"}
# API keys, Stripe keys, bearer headers and signed media download tokens (/v1/media/<payload>.<mac>).
_TOKEN_RE = re.compile(
    r"vs_[A-Za-z0-9_-]{16,}|sk_(?:live|test)_[A-Za-z0-9]+|Bearer\s+\S+|(?<=/v1/media/)[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
)
_REDACTED = "[redacted]"


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_publication_links(_TOKEN_RE.sub(_REDACTED, value))
    if isinstance(value, dict):
        return {
            key: _REDACTED
            if str(key).lower().replace("_", "") in {"slug", "publishedprojectslug", "ticket"}
            else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(_redact(item) for item in value)
    return value


def _is_client_error(hint: dict[str, Any] | None) -> bool:
    """True for HTTPException with a 4xx status: expected client errors, not bugs."""
    from starlette.exceptions import HTTPException

    exc_info = (hint or {}).get("exc_info")
    exc = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
    return isinstance(exc, HTTPException) and exc.status_code < 500


def scrub(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Sentry before_send hook: drop 4xx HTTP errors, strip sensitive request data, redact tokens anywhere."""
    try:
        if _is_client_error(hint):
            return None
        request = event.get("request")
        if isinstance(request, dict):
            headers = request.get("headers")
            if isinstance(headers, dict):
                request["headers"] = {
                    k: v for k, v in headers.items() if not (isinstance(k, str) and k.lower() in _SENSITIVE_HEADERS)
                }
            request.pop("cookies", None)
            request.pop("data", None)
        return _redact(event)
    except Exception:
        # Never let telemetry break the app; an event we cannot scrub is an event we do not send.
        return None


def init_telemetry(component: str, settings: Any = None) -> bool:
    """Start Sentry for `component` ("api" or "worker") when a DSN is configured; returns whether it started."""
    dsn = getattr(settings, "sentry_dsn", "") if settings is not None else ""
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    integrations: list[Any] = [LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)]
    if component == "api":
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        integrations += [FastApiIntegration(), StarletteIntegration()]
    elif component == "worker":
        from sentry_sdk.integrations.celery import CeleryIntegration

        integrations.append(CeleryIntegration())

    sentry_sdk.init(
        dsn=dsn,
        integrations=integrations,
        release=f"video-studio@{__version__}",
        environment=getattr(settings, "sentry_environment", "production"),
        traces_sample_rate=getattr(settings, "sentry_traces_sample_rate", 0.05),
        send_default_pii=False,
        server_name=component,
        max_breadcrumbs=50,
        before_send=scrub,
        before_send_transaction=scrub,
    )
    return True


@contextlib.contextmanager
def job_isolation_scope():
    """Run within an isolated Sentry scope if sentry_sdk is available, else a no-op context.

    Setup failures fall back cleanly, but errors raised inside the body are never caught here.
    """
    with contextlib.ExitStack() as stack:
        with contextlib.suppress(Exception):
            import sentry_sdk

            scope_factory = getattr(sentry_sdk, "isolation_scope", None)
            if callable(scope_factory):
                stack.enter_context(scope_factory())
        yield


def set_job_context(job_id: str, tenant_id: str | None) -> None:
    """Tag events with the job id and a one-way hash of the tenant id (never the raw id)."""
    with contextlib.suppress(Exception):
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            return
        sentry_sdk.set_tag("job_id", job_id)
        if tenant_id:
            sentry_sdk.set_tag("tenant", hashlib.sha256(tenant_id.encode()).hexdigest()[:12])
