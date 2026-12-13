"""Per-request GraphQL context and the bridge from REST handlers to GraphQL errors."""

import dataclasses
import uuid
from collections.abc import Callable, Mapping
from typing import Any, get_args

import strawberry
from fastapi import HTTPException
from graphql import GraphQLError
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session
from strawberry.fastapi import BaseContext
from strawberry.scalars import JSON

_CODES = {
    400: "INVALID",
    401: "UNAUTHENTICATED",
    402: "PAYMENT_REQUIRED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    413: "TOO_LARGE",
    422: "INVALID",
    429: "RATE_LIMITED",
}
_JSON_ADAPTER = TypeAdapter(Any)


class ArgumentError(Exception):
    """An out-of-range or invalid GraphQL argument; keeps its message and carries no REST status code."""


class GqlContext(BaseContext):
    def __init__(
        self,
        tenant_id: uuid.UUID,
        db: Session,
        role: str = "owner",
        user_id: uuid.UUID | None = None,
        session_id: uuid.UUID | None = None,
    ) -> None:
        super().__init__()
        self.tenant_id = tenant_id
        self.db = db
        self.role = role
        self.user_id = user_id
        self.session_id = session_id


Info = strawberry.Info[GqlContext, None]


def _is_json_scalar(tp: Any) -> bool:
    return tp is JSON or JSON in get_args(tp)


def from_rest[T](cls: type[T], out: BaseModel | Mapping[str, Any], **overrides: Any) -> T:
    """Build a GraphQL type from a REST model or dict, reading by name only the fields the GraphQL type declares.

    A REST field the GraphQL type does not declare is ignored, so a field added to the REST response cannot
    crash a resolver. JSON scalar values are serialized with Pydantic's JSON mode so embedded datetimes, UUIDs
    or enums match FastAPI's JSON output instead of failing json.dumps.
    """
    declared = dataclasses.fields(cls)
    known = {f.name for f in declared}
    data: dict[str, Any] = {k: v for k, v in overrides.items() if k not in known}
    is_map = isinstance(out, Mapping)
    for f in declared:
        val = overrides[f.name] if f.name in overrides else (out[f.name] if is_map else getattr(out, f.name))
        if val is not None and _is_json_scalar(f.type):
            val = _JSON_ADAPTER.dump_python(val, mode="json")
        data[f.name] = val
    return cls(**data)


def _validation_detail(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(p) for p in err.get("loc", ()))
        msg = err.get("msg", "invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "invalid request"


def body[M: BaseModel](model: type[M], **fields: Any) -> M:
    """Build a REST request body; UNSET fields stay omitted, and validation errors never echo raw inputs."""
    try:
        return model(**{k: v for k, v in fields.items() if v is not strawberry.UNSET})
    except ValidationError as exc:
        raise GraphQLError(_validation_detail(exc), extensions={"code": "INVALID", "status": 422}) from None


def _rollback(args: tuple[Any, ...], kw: dict[str, Any]) -> None:
    for item in (*args, *kw.values()):
        if isinstance(item, Session):
            item.rollback()


def rest[T](fn: Callable[..., T], *args: Any, **kw: Any) -> T:
    """Call a REST handler; translate REST/DB errors to GraphQL errors and roll back any aborted DB work."""
    try:
        return fn(*args, **kw)
    except HTTPException as exc:
        _rollback(args, kw)
        code = _CODES.get(exc.status_code, "SERVER_ERROR" if exc.status_code >= 500 else "ERROR")
        raise GraphQLError(str(exc.detail), extensions={"code": code, "status": exc.status_code}) from None
    except DataError:
        _rollback(args, kw)
        raise GraphQLError(
            "a value in this request cannot be stored",
            extensions={"code": "INVALID", "status": 422},
        ) from None
    except OperationalError:
        _rollback(args, kw)
        raise GraphQLError(
            "database unavailable",
            extensions={"code": "SERVER_ERROR", "status": 503},
        ) from None
    except PoolTimeoutError:
        _rollback(args, kw)
        raise GraphQLError(
            "server busy, retry shortly",
            extensions={"code": "SERVER_ERROR", "status": 503},
        ) from None
    except Exception:
        _rollback(args, kw)
        raise
