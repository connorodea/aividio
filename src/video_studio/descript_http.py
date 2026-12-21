"""Error responses for the alternate editing API. Native Studio routes keep their own errors."""

from http import HTTPStatus
from typing import Annotated, TypeVar
from uuid import UUID

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, BeforeValidator
from pydantic.json_schema import SkipJsonSchema
from starlette.exceptions import HTTPException

from video_studio.config import get_settings

_Value = TypeVar("_Value")


def _provided(value):
    if value is None:
        raise ValueError("Omit optional fields without values.")
    return value


# A missing optional field uses its default. The public contract does not accept JSON null.
OptionalField = Annotated[_Value | SkipJsonSchema[None], BeforeValidator(_provided)]


def project_url(project_id: UUID) -> str:
    return f"{get_settings().web_origin}/projects/{project_id}"


_CODES = {
    400: "invalid_input",
    401: "unauthorized",
    402: "payment_required",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "unprocessable_entity",
    429: "rate_limit_exceeded",
}


class DescriptError(BaseModel):
    error: str
    message: str


class DescriptHTTPError(HTTPException):
    """Propagates through request-scoped transactions before the public error body is sent."""


async def descript_http_error(request: Request, exc: DescriptHTTPError) -> JSONResponse:
    return JSONResponse(
        {"error": _CODES[exc.status_code], "message": exc.detail}, status_code=exc.status_code, headers=exc.headers
    )


def error_responses(*codes: int) -> dict:
    """Describe the same error body used by the handler, including bearer and quota headers."""
    responses = {code: {"description": HTTPStatus(code).phrase, "model": DescriptError} for code in {401, 429, *codes}}
    responses[401]["headers"] = {"WWW-Authenticate": {"schema": {"type": "string"}}}
    responses[429]["headers"] = {
        name: {"schema": {"type": "integer"}}
        for name in ("Retry-After", "X-RateLimit-Remaining", "X-RateLimit-Consumed")
    }
    return responses


class DescriptRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError:
                # Submitted values and extra field names can contain user data.
                raise DescriptHTTPError(400, "Invalid request parameters.") from None
            except HTTPException as exc:
                if exc.status_code not in _CODES:
                    raise
                raise DescriptHTTPError(exc.status_code, exc.detail, headers=exc.headers) from None

        return handle
