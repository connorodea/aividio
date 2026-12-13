"""Live job progress over Server-Sent Events (SSE) backed by Redis pub/sub and a bounded Redis stream.

Workers publish stage, progress, and terminal transitions to a per-job Redis stream (`XADD` with `MAXLEN`) and
pub/sub channel (`PUBLISH`). `GET /v1/jobs/{job_id}/events` authenticates and checks job ownership in a short-lived
database session that closes before streaming begins, so no pooled database connection is ever held while streaming.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any

import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from video_studio.config import get_settings
from video_studio.db import TERMINAL, Job, get_session, session_scope, utcnow

log = logging.getLogger(__name__)

router = APIRouter()

STREAM_MAXLEN = 200
STREAM_TTL_S = 3600
HEARTBEAT_INTERVAL_S = 15.0
POLL_TIMEOUT_S = 1.0

TERMINAL_STATUSES = frozenset(s.value for s in TERMINAL)
TERMINAL_EVENTS = frozenset(f"job.{s}" for s in TERMINAL_STATUSES)
HEARTBEAT_COMMENT = ": heartbeat\n\n"

_STREAM_ID_RE = re.compile(r"^(\d+)(?:-(\d+))?$")

_SYNC_REDIS: tuple[str, redis.Redis] | None = None


def channel_key(job_id: uuid.UUID | str) -> str:
    return f"vs:job:{job_id}:events"


def stream_key(job_id: uuid.UUID | str) -> str:
    return f"vs:job:{job_id}:stream"


def parse_stream_id(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    match = _STREAM_ID_RE.match(raw.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def normalize_stream_id(raw: str | None) -> str | None:
    parsed = parse_stream_id(raw)
    if parsed is None:
        return None
    return f"{parsed[0]}-{parsed[1]}"


def get_sync_redis() -> redis.Redis:
    """Shared sync Redis client for publishing job events from workers and API routes."""
    global _SYNC_REDIS
    url = get_settings().redis_url
    if _SYNC_REDIS is None or _SYNC_REDIS[0] != url:
        client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )
        _SYNC_REDIS = (url, client)
    return _SYNC_REDIS[1]


def get_async_redis() -> aioredis.Redis:
    """Create an async Redis client for one SSE subscription (closed when the stream ends)."""
    return aioredis.Redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
    )


def build_event_payload(
    event: str,
    job_id: uuid.UUID | str,
    *,
    status: str,
    stage: str | None = None,
    progress: float = 0.0,
    detail: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    timestamp: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event": event,
        "job_id": str(job_id),
        "status": status,
        "stage": stage,
        "progress": float(progress),
        "detail": detail,
        "error": error,
        "result": result,
        "timestamp": timestamp or utcnow().isoformat(),
    }
    if event_id is not None:
        payload["id"] = event_id
    return payload


def format_sse(event: str, data: dict[str, Any], event_id: str | None = None) -> str:
    """Format one Server-Sent Events frame."""
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    raw = json.dumps(data, separators=(",", ":"), default=str)
    for chunk in raw.splitlines() or [""]:
        lines.append(f"data: {chunk}")
    return "\n".join(lines) + "\n\n"


def publish_job_event(
    job_id: uuid.UUID | str,
    event: str,
    *,
    status: str,
    stage: str | None = None,
    progress: float = 0.0,
    detail: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    timestamp: str | None = None,
) -> str | None:
    """Append a job event to the job's bounded Redis stream and broadcast it on pub/sub.

    Returns the Redis stream ID on success, or None if Redis is unavailable. Never raises so a Redis blip
    cannot fail a running job.
    """
    payload = build_event_payload(
        event,
        job_id,
        status=status,
        stage=stage,
        progress=progress,
        detail=detail,
        error=error,
        result=result,
        timestamp=timestamp,
    )
    raw = json.dumps(payload, separators=(",", ":"), default=str)
    skey = stream_key(job_id)
    ckey = channel_key(job_id)
    try:
        client = get_sync_redis()
        stream_id = client.xadd(
            skey,
            {"event": event, "payload": raw},
            maxlen=STREAM_MAXLEN,
            approximate=False,
        )
        if isinstance(stream_id, bytes):
            stream_id = stream_id.decode()
        client.expire(skey, STREAM_TTL_S)
        envelope = {**payload, "id": stream_id}
        client.publish(ckey, json.dumps(envelope, separators=(",", ":"), default=str))
        return str(stream_id)
    except Exception:
        log.warning("job %s: failed to publish %s event to Redis", job_id, event, exc_info=True)
        return None


@dataclass(frozen=True)
class JobSnapshot:
    id: uuid.UUID
    tenant_id: uuid.UUID
    status: str
    stage: str | None
    progress: float
    detail: str | None
    error: str | None
    result: dict[str, Any] | None

    @classmethod
    def from_job(cls, job: Job) -> JobSnapshot:
        detail = job.detail
        error = job.error
        if job.kind == "studio_import":
            from video_studio.studio.import_source import public_text

            detail = public_text(detail, "Importing media")
            error = public_text(error, "The media import failed.")
        return cls(
            id=job.id,
            tenant_id=job.tenant_id,
            status=job.status.value,
            stage=job.stage,
            progress=float(job.progress or 0.0),
            detail=detail,
            error=error,
            result=job.result,
        )


@contextmanager
def _short_db_session(request: Request) -> Iterator[Session]:
    """Open a DB session (honoring FastAPI dependency overrides in tests) and close it immediately on exit."""
    override = request.app.dependency_overrides.get(get_session)
    if override is None:
        with session_scope() as db:
            yield db
        return
    gen = override()
    db = next(gen)
    try:
        yield db
    finally:
        try:
            next(gen)
        except StopIteration:
            pass
        finally:
            close = getattr(gen, "close", None)
            if callable(close):
                close()


def _authorize_and_snapshot(request: Request, authorization: str | None, job_id: uuid.UUID) -> JobSnapshot:
    from video_studio.api import _owned_job, current_tenant

    with _short_db_session(request) as db:
        tenant_id = current_tenant(request, db, authorization)
        job = _owned_job(db, tenant_id, job_id)
        return JobSnapshot.from_job(job)


def _decode_stream_entry(entry_id: str | bytes, fields: dict[Any, Any]) -> tuple[str, str, dict[str, Any]] | None:
    sid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
    raw_event = fields.get("event") if "event" in fields else fields.get(b"event")
    raw_payload = fields.get("payload") if "payload" in fields else fields.get(b"payload")
    if isinstance(raw_event, bytes):
        raw_event = raw_event.decode()
    if isinstance(raw_payload, bytes):
        raw_payload = raw_payload.decode()
    if not raw_payload:
        return None
    try:
        data = json.loads(raw_payload)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    event_name = str(raw_event or data.get("event") or "job.progress")
    data["id"] = sid
    data.setdefault("event", event_name)
    return sid, event_name, data


async def _close_async_resource(resource: Any) -> None:
    if resource is None:
        return
    aclose = getattr(resource, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(resource, "close", None)
    if callable(close):
        res = close()
        if asyncio.iscoroutine(res):
            await res


async def stream_events(
    request: Request,
    snapshot: JobSnapshot,
    *,
    last_event_id: str | None = None,
    heartbeat_s: float | None = None,
    poll_timeout_s: float | None = None,
) -> AsyncIterator[str]:
    """Yield SSE frames for a job until it reaches a terminal state or the client disconnects.

    No DB connection is acquired or held inside this generator.
    """
    hb_interval = HEARTBEAT_INTERVAL_S if heartbeat_s is None else heartbeat_s
    poll_timeout = POLL_TIMEOUT_S if poll_timeout_s is None else poll_timeout_s
    skey = stream_key(snapshot.id)
    ckey = channel_key(snapshot.id)

    resume_id = normalize_stream_id(last_event_id)
    last_sent: tuple[int, int] | None = parse_stream_id(resume_id)

    def should_emit(entry_id: str | None) -> bool:
        nonlocal last_sent
        parsed = parse_stream_id(entry_id)
        if parsed is not None:
            if last_sent is not None and parsed <= last_sent:
                return False
            last_sent = parsed
        return True

    def is_terminal(event_name: str, data: dict[str, Any]) -> bool:
        return event_name in TERMINAL_EVENTS or data.get("status") in TERMINAL_STATUSES

    # Terminal job at connection time: replay any missed stream entries, ensure a terminal event is sent, then close.
    if snapshot.status in TERMINAL_STATUSES:
        r = None
        saw_terminal = False
        try:
            r = get_async_redis()
            if resume_id is not None:
                entries = await r.xrange(skey, min=resume_id, max="+")
                for entry_id, fields in entries:
                    decoded = _decode_stream_entry(entry_id, fields)
                    if decoded is None:
                        continue
                    sid, ev_name, data = decoded
                    if not should_emit(sid):
                        continue
                    yield format_sse(ev_name, data, event_id=sid)
                    if is_terminal(ev_name, data):
                        saw_terminal = True
                        break
            else:
                latest = await r.xrevrange(skey, max="+", min="-", count=1)
                if latest:
                    decoded = _decode_stream_entry(*latest[0])
                    if decoded is not None:
                        sid, ev_name, data = decoded
                        if is_terminal(ev_name, data) and should_emit(sid):
                            yield format_sse(ev_name, data, event_id=sid)
                            saw_terminal = True
        except Exception:
            log.debug("job %s: Redis unavailable while serving terminal snapshot", snapshot.id, exc_info=True)
        finally:
            try:
                await _close_async_resource(r)
            except Exception:
                log.debug("job %s: error closing async Redis client", snapshot.id, exc_info=True)
        if not saw_terminal:
            ev_name = f"job.{snapshot.status}"
            data = build_event_payload(
                ev_name,
                snapshot.id,
                status=snapshot.status,
                stage=snapshot.stage,
                progress=snapshot.progress,
                detail=snapshot.detail,
                error=snapshot.error,
                result=snapshot.result,
            )
            yield format_sse(ev_name, data)
        return

    # Non-terminal job: subscribe BEFORE reading the stream so no event is missed between replay and live listen.
    r = get_async_redis()
    pubsub = r.pubsub()
    try:
        await pubsub.subscribe(ckey)

        if resume_id is not None:
            entries = await r.xrange(skey, min=resume_id, max="+")
            for entry_id, fields in entries:
                decoded = _decode_stream_entry(entry_id, fields)
                if decoded is None:
                    continue
                sid, ev_name, data = decoded
                if not should_emit(sid):
                    continue
                yield format_sse(ev_name, data, event_id=sid)
                if is_terminal(ev_name, data):
                    return
        else:
            latest = await r.xrevrange(skey, max="+", min="-", count=1)
            latest_decoded = _decode_stream_entry(*latest[0]) if latest else None
            if latest_decoded is not None:
                sid, ev_name, data = latest_decoded
                if is_terminal(ev_name, data):
                    if should_emit(sid):
                        yield format_sse(ev_name, data, event_id=sid)
                    return
                if should_emit(sid):
                    yield format_sse(ev_name, data, event_id=sid)
            else:
                ev_name = f"job.{snapshot.status}"
                data = build_event_payload(
                    ev_name,
                    snapshot.id,
                    status=snapshot.status,
                    stage=snapshot.stage,
                    progress=snapshot.progress,
                    detail=snapshot.detail,
                    error=snapshot.error,
                    result=snapshot.result,
                )
                yield format_sse(ev_name, data)

        last_activity = time.monotonic()
        while True:
            if await request.is_disconnected():
                break
            remaining = hb_interval - (time.monotonic() - last_activity)
            if remaining <= 0:
                yield HEARTBEAT_COMMENT
                last_activity = time.monotonic()
                continue
            wait_s = min(poll_timeout, max(0.01, remaining))
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=wait_s)
            if msg is not None and msg.get("type") == "message":
                raw_data = msg.get("data")
                if isinstance(raw_data, bytes):
                    raw_data = raw_data.decode()
                if not isinstance(raw_data, str):
                    continue
                try:
                    data = json.loads(raw_data)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                sid = data.get("id")
                if sid is not None:
                    sid = str(sid)
                if not should_emit(sid):
                    continue
                ev_name = str(data.get("event") or "job.progress")
                yield format_sse(ev_name, data, event_id=sid)
                last_activity = time.monotonic()
                if is_terminal(ev_name, data):
                    break
            elif time.monotonic() - last_activity >= hb_interval:
                yield HEARTBEAT_COMMENT
                last_activity = time.monotonic()
    finally:
        try:
            await pubsub.unsubscribe(ckey)
        except Exception:
            log.debug("job %s: error unsubscribing from Redis channel", snapshot.id, exc_info=True)
        try:
            await _close_async_resource(pubsub)
        except Exception:
            log.debug("job %s: error closing Redis pubsub", snapshot.id, exc_info=True)
        try:
            await _close_async_resource(r)
        except Exception:
            log.debug("job %s: error closing async Redis client", snapshot.id, exc_info=True)


@router.get("/v1/jobs/{job_id}/events")
async def get_job_events(
    job_id: uuid.UUID,
    request: Request,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """Stream live stage, progress, and terminal events for a job as Server-Sent Events (text/event-stream).

    Authenticates and checks job ownership in a short-lived DB session that closes before streaming starts.
    Supports `Last-Event-ID` resume from the job's bounded Redis stream, sends a `: heartbeat` comment every
    15 seconds, and closes once the job reaches a terminal state (`succeeded`, `failed`, or `cancelled`).
    """
    snapshot = await run_in_threadpool(_authorize_and_snapshot, request, authorization, job_id)
    return StreamingResponse(
        stream_events(request, snapshot, last_event_id=last_event_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
