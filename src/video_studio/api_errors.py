"""Uniform machine-readable error envelope and FastAPI exception handlers.

Every native 4xx/5xx API response returns:
    {
      "detail": <legacy detail string, validation list, or object>,
      "error": {
        "code": "<stable snake_case code>",
        "message": "<human-readable summary>",
        "status": 422,
        "retryable": false,
        "request_id": "<X-Request-ID value>",
        "details": {...}  // optional, omitted when absent
      }
    }

The top-level ``detail`` field is kept verbatim for backward compatibility with
existing clients. Validation errors always pass through ``validation_errors.public_errors``
so submitted values (secrets, tokens, URLs with credentials) are never echoed back.
Unhandled exceptions return HTTP 500 with a generic message and never leak stack traces.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

from video_studio.observability import _REQUEST_ID_RE, request_id_var
from video_studio.validation_errors import public_errors

log = logging.getLogger(__name__)

_SNAKE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
RETRYABLE_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class ErrorCodeSpec:
    """Catalog metadata for a stable machine-readable API error code."""

    code: str
    status: int
    retryable: bool
    summary: str


ERROR_CATALOG: tuple[ErrorCodeSpec, ...] = (
    ErrorCodeSpec("bad_request", 400, False, "Malformed or invalid request."),
    ErrorCodeSpec("unauthorized", 401, False, "Missing, invalid, or revoked authentication credentials."),
    ErrorCodeSpec("payment_required", 402, False, "Billing or payment action is required."),
    ErrorCodeSpec("forbidden", 403, False, "Authenticated caller is not permitted to perform this action."),
    ErrorCodeSpec("not_found", 404, False, "Requested resource does not exist or is not visible to this tenant."),
    ErrorCodeSpec("method_not_allowed", 405, False, "HTTP method is not allowed for this route."),
    ErrorCodeSpec("request_timeout", 408, True, "The request timed out before completion."),
    ErrorCodeSpec("conflict", 409, False, "Resource state conflict or duplicate resource."),
    ErrorCodeSpec("idempotency_conflict", 409, False, "Idempotency-Key reused with different parameters or in-flight."),
    ErrorCodeSpec("gone", 410, False, "Resource or artifacts were permanently deleted or expired."),
    ErrorCodeSpec("payload_too_large", 413, False, "Uploaded file, chunk, or request body exceeds size limits."),
    ErrorCodeSpec("unsupported_media_type", 415, False, "Unsupported Content-Type header."),
    ErrorCodeSpec("validation_error", 422, False, "Request input failed schema, domain, or storage validation."),
    ErrorCodeSpec("rate_limited", 429, True, "Per-key request rate limit exceeded; wait Retry-After seconds."),
    ErrorCodeSpec("concurrency_limit_reached", 429, True, "Plan max concurrent unfinished jobs reached."),
    ErrorCodeSpec("quota_exceeded", 429, True, "Plan monthly quota, budget, queue cap, or resource limit exceeded."),
    ErrorCodeSpec("client_error", 400, False, "Other 4xx client error."),
    ErrorCodeSpec("internal_error", 500, True, "Unexpected server error."),
    ErrorCodeSpec("bad_gateway", 502, True, "Upstream dependency or provider returned an invalid response."),
    ErrorCodeSpec("service_unavailable", 503, True, "Feature disabled or upstream service temporarily unavailable."),
    ErrorCodeSpec("database_unavailable", 503, True, "Database connection failed; wait Retry-After seconds."),
    ErrorCodeSpec("server_busy", 503, True, "Server in-flight limit or DB connection pool exhausted."),
    ErrorCodeSpec("storage_unavailable", 503, True, "Server storage directory is not writable."),
    ErrorCodeSpec("gateway_timeout", 504, True, "Upstream dependency timed out."),
)

ERROR_CODES: frozenset[str] = frozenset(spec.code for spec in ERROR_CATALOG)

_STATUS_TO_CODE: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    402: "payment_required",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    408: "request_timeout",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}


class ErrorBody(BaseModel):
    """Structured machine-readable error payload included on every 4xx/5xx response."""

    code: str = Field(description="Stable snake_case error code (see docs/ERRORS.md).")
    message: str = Field(description="Human-readable summary of the error.")
    status: int = Field(ge=400, le=599, description="HTTP status code.")
    retryable: bool = Field(description="Whether retrying the same request later may succeed.")
    request_id: str = Field(description="Request identifier matching the X-Request-ID response header.")
    details: dict[str, Any] | None = Field(
        default=None,
        description="Optional structured context (validation field errors, conflict info, or retry metadata).",
    )


class ErrorResponse(BaseModel):
    """Uniform API error envelope, preserving legacy top-level `detail` for backward compatibility."""

    detail: Any = Field(description="Legacy error detail (string, validation error list, or object).")
    error: ErrorBody


class APIError(HTTPException):
    """HTTPException carrying an explicit error code, retryable flag, and optional structured details."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        code: str | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
        detail: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message if detail is None else detail, headers=headers)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details


def finite(value: Any) -> Any:
    """Replace non-finite floats (NaN/Infinity) with strings so JSON encoding never fails."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [finite(v) for v in value]
    return value


def resolve_request_id(request: Request | None = None, *, scope: dict[str, Any] | None = None) -> str:
    """Return the active request ID, falling back to scope state, a valid X-Request-ID header, or a new UUID hex."""
    rid = request_id_var.get()
    if rid:
        return rid
    if request is not None:
        state_rid = getattr(request.state, "request_id", None)
        if isinstance(state_rid, str) and state_rid:
            return state_rid
        candidate = request.headers.get("x-request-id")
        if candidate and _REQUEST_ID_RE.fullmatch(candidate):
            return candidate
    if scope is not None:
        state = scope.get("state")
        if isinstance(state, dict):
            state_rid = state.get("request_id")
            if isinstance(state_rid, str) and state_rid:
                return state_rid
        if "headers" in scope:
            candidate = Headers(scope=scope).get("x-request-id")
            if candidate and _REQUEST_ID_RE.fullmatch(candidate):
                return candidate
    return uuid.uuid4().hex


def _status_phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Internal Server Error" if status_code >= 500 else "Request Error"


def infer_error_code(status_code: int, message: str, headers: dict[str, str] | None = None) -> str:
    """Map an HTTP status code, message, and response headers to a stable snake_case error code."""
    lower_msg = message.lower()
    lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
    if status_code == 409 and "idempotency key" in lower_msg:
        return "idempotency_conflict"
    if status_code == 429:
        if "rate limit" in lower_msg or "x-ratelimit-remaining" in lower_headers:
            return "rate_limited"
        if "concurrency limit" in lower_msg:
            return "concurrency_limit_reached"
        if any(
            token in lower_msg
            for token in ("quota", "budget", "plan", "limit", "allowed", "already in progress", "too many")
        ):
            return "quota_exceeded"
        return "rate_limited"
    if status_code == 503:
        if "database unavailable" in lower_msg:
            return "database_unavailable"
        if "server busy" in lower_msg:
            return "server_busy"
        if "storage unavailable" in lower_msg:
            return "storage_unavailable"
        return "service_unavailable"
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    return "internal_error" if status_code >= 500 else "client_error"


def is_retryable(status_code: int) -> bool:
    return status_code in RETRYABLE_STATUSES


def _parse_retry_after(headers: dict[str, str] | None) -> int | None:
    if not headers:
        return None
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                parsed = int(float(value.strip()))
            except (TypeError, ValueError):
                return None
            return max(0, parsed)
    return None


def build_error_payload(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    detail: Any = None,
    retryable: bool | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct the JSON-serializable error envelope dict with legacy top-level `detail`."""
    error_obj: dict[str, Any] = {
        "code": code,
        "message": message,
        "status": status_code,
        "retryable": is_retryable(status_code) if retryable is None else bool(retryable),
        "request_id": request_id,
    }
    if details:
        error_obj["details"] = finite(jsonable_encoder(details))
    legacy_detail = message if detail is None else finite(jsonable_encoder(detail))
    return {"detail": legacy_detail, "error": error_obj}


def error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    detail: Any = None,
    retryable: bool | None = None,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a JSONResponse containing the error envelope and echoing X-Request-ID."""
    out_headers: dict[str, str] = dict(headers or {})
    if not any(k.lower() == "x-request-id" for k in out_headers):
        out_headers["X-Request-ID"] = request_id
    retry_after = _parse_retry_after(out_headers)
    merged_details = dict(details) if details else {}
    if retry_after is not None and "retry_after_s" not in merged_details:
        merged_details["retry_after_s"] = retry_after
    payload = build_error_payload(
        status_code=status_code,
        code=code,
        message=message,
        request_id=request_id,
        detail=detail,
        retryable=retryable,
        details=merged_details or None,
    )
    return JSONResponse(payload, status_code=status_code, headers=out_headers)


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Wrap FastAPI/Starlette HTTPException (including 404/405/429) in the error envelope."""
    status_code = exc.status_code
    headers = dict(exc.headers) if exc.headers else None
    rid = resolve_request_id(request)
    raw_detail = exc.detail

    explicit_code = exc.code if isinstance(exc, APIError) else None
    explicit_retryable = exc.retryable if isinstance(exc, APIError) else None
    details: dict[str, Any] | None = dict(exc.details) if isinstance(exc, APIError) and exc.details else None
    legacy_detail: Any = raw_detail

    if isinstance(exc, APIError) and exc.message:
        message = exc.message
    elif isinstance(raw_detail, str) and raw_detail:
        message = raw_detail
    elif isinstance(raw_detail, list):
        cleaned = finite(jsonable_encoder(raw_detail))
        legacy_detail = cleaned
        message = "Request validation failed" if status_code == 422 else _status_phrase(status_code)
        details = {**(details or {}), "errors": cleaned}
    elif isinstance(raw_detail, dict):
        msg_candidate = raw_detail.get("message") or raw_detail.get("detail")
        message = msg_candidate if isinstance(msg_candidate, str) and msg_candidate else _status_phrase(status_code)
        code_candidate = raw_detail.get("code")
        if explicit_code is None and isinstance(code_candidate, str) and _SNAKE_CODE_RE.fullmatch(code_candidate):
            explicit_code = code_candidate
        extra = {k: v for k, v in raw_detail.items() if k not in ("detail", "message", "code")}
        if extra:
            details = {**(details or {}), **extra}
    else:
        message = _status_phrase(status_code)
        legacy_detail = message

    code = explicit_code or infer_error_code(status_code, message, headers)
    return error_response(
        status_code=status_code,
        code=code,
        message=message,
        request_id=rid,
        detail=legacy_detail,
        retryable=explicit_retryable,
        details=details,
        headers=headers,
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return 422 validation errors in the error envelope without echoing submitted values."""
    cleaned = finite(jsonable_encoder(public_errors(exc.errors())))
    rid = resolve_request_id(request)
    return error_response(
        status_code=422,
        code="validation_error",
        message="Request validation failed",
        request_id=rid,
        detail=cleaned,
        retryable=False,
        details={"errors": cleaned},
    )


async def data_error_handler(request: Request, exc: DataError) -> JSONResponse:
    log.info("request value refused by the database: %s", type(exc.orig).__name__ if exc.orig else exc)
    rid = resolve_request_id(request)
    return error_response(
        status_code=422,
        code="validation_error",
        message="a value in this request cannot be stored",
        request_id=rid,
        retryable=False,
    )


async def operational_error_handler(request: Request, exc: OperationalError) -> JSONResponse:
    log.error("database unavailable: %s", type(exc.orig).__name__ if exc.orig else exc)
    rid = resolve_request_id(request)
    return error_response(
        status_code=503,
        code="database_unavailable",
        message="database unavailable",
        request_id=rid,
        retryable=True,
        headers={"Retry-After": "5"},
    )


async def pool_timeout_handler(request: Request, _exc: PoolTimeoutError) -> JSONResponse:
    from video_studio.backpressure import RETRY_AFTER_S

    log.error("database connection pool exhausted")
    rid = resolve_request_id(request)
    return error_response(
        status_code=503,
        code="server_busy",
        message="server busy, retry shortly",
        request_id=rid,
        retryable=True,
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


async def unhandled_exception_handler(request: Request, _exc: Exception) -> JSONResponse:
    """Catch all unhandled exceptions and return a safe 500 envelope with no stack trace leak."""
    rid = resolve_request_id(request)
    log.exception("unhandled exception", extra={"request_id": rid})
    return error_response(
        status_code=500,
        code="internal_error",
        message="internal server error",
        request_id=rid,
        retryable=True,
    )


def install(app: FastAPI) -> None:
    """Register all uniform error-envelope exception handlers on ``app``."""
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(DataError, data_error_handler)
    app.add_exception_handler(OperationalError, operational_error_handler)
    app.add_exception_handler(PoolTimeoutError, pool_timeout_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
