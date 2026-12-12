"""Refuse work the API cannot finish, so an overload ends in fast 503s instead of a stall.

A request can hold a database connection while it has no worker thread: the auth dependency, the route and the
session teardown each take a thread in turn, and the session stays in a transaction between them. With more requests
in flight than the pool has connections, every thread can end up blocked on the pool while the requests that hold the
connections wait for a thread. Keeping requests in flight at or below the pool size makes that state impossible.
"""

import json

from starlette.types import ASGIApp, Receive, Scope, Send

from video_studio.api_errors import build_error_payload, resolve_request_id

RETRY_AFTER_S = 1
_MESSAGE = "server busy, retry shortly"


class InflightLimitMiddleware:
    """Answers 503 past `limit` requests in flight. A limit of 0 turns it off. `exempt` paths use no database."""

    def __init__(self, app: ASGIApp, limit: int, exempt: tuple[str, ...] = ()) -> None:
        self.app = app
        self.limit = limit
        self.exempt = exempt
        self.inflight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.limit or scope["path"].startswith(self.exempt):
            await self.app(scope, receive, send)
            return
        if self.inflight >= self.limit:
            await _refuse(scope, send)
            return
        # The event loop runs this, so the counter needs no lock.
        self.inflight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.inflight -= 1


async def _refuse(scope: Scope, send: Send) -> None:
    rid = resolve_request_id(scope=scope)
    body = json.dumps(
        build_error_payload(
            status_code=503,
            code="server_busy",
            message=_MESSAGE,
            request_id=rid,
            retryable=True,
            details={"retry_after_s": RETRY_AFTER_S},
        )
    ).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"retry-after", str(RETRY_AFTER_S).encode()),
        (b"x-request-id", rid.encode()),
    ]
    await send({"type": "http.response.start", "status": 503, "headers": headers})
    await send({"type": "http.response.body", "body": body})
