"""Workspace-bound continuation cursors for the editing API's collection endpoints."""

import base64
import hmac
import json
import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, BeforeValidator

from video_studio.config import get_settings


class Pagination(BaseModel):
    next_cursor: str | None = None


_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _utc_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise ValueError("Expected an ISO 8601 timestamp.")
    stamp = datetime.fromisoformat(value.upper())
    if stamp.tzinfo is None:
        raise ValueError("The timestamp requires a UTC offset.")
    try:
        return stamp.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("The timestamp lies outside the supported range.") from exc


Timestamp = Annotated[datetime, BeforeValidator(_utc_timestamp)]


def _signature(scope: bytes, position: bytes) -> bytes:
    return hmac.digest(
        get_settings().signing_secret.encode(), b"descript-list-cursor-v1\0" + scope + position, "sha256"
    )


def encode_cursor(scope: bytes, value: str | datetime, item_id: UUID) -> str:
    if isinstance(value, datetime):
        value = value.astimezone(UTC).isoformat()
    position = json.dumps([value, str(item_id)], ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(_signature(scope, position) + position).decode()


def decode_cursor(cursor: str, scope: bytes, sort: str) -> tuple[str | datetime, UUID]:
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
        position = raw[32:]
        if not hmac.compare_digest(raw[:32], _signature(scope, position)):
            raise ValueError
        value, item_id = json.loads(position)
        if not isinstance(value, str) or not isinstance(item_id, str):
            raise ValueError
        return (value if sort in {"name", "text"} else _utc_timestamp(value), UUID(item_id))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Invalid pagination cursor.") from exc
