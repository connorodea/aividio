"""Job completion webhooks (VS-07-009): a signed POST to the tenant's URL once a job reaches a terminal state.

The delivery row is committed with the job, and the worker's sweep picks up rows whose job has finished. That covers
every way a job can end (worker, cancel, reaper, enqueue failure) without a hook in each, and survives a crash:
delivery is at-least-once, so receivers dedupe on the X-VS-Delivery header.

A tenant picks the URL and the worker shares a network with Postgres and Redis, so every send resolves the host through
netguard and connects to the checked address (no second lookup for DNS rebinding), never follows a redirect, and stores
only a status code or a fixed error word, so the API is not an oracle for what the worker can reach.
"""

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from video_studio.config import Settings
from video_studio.db import (
    TERMINAL,
    Job,
    WebhookDelivery,
    WebhookEventDelivery,
    WebhookSecret,
    session_scope,
    utcnow,
)
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.tenant_secrets import SecretError, open_, seal
from video_studio.usage import CREATIVE_RENDER_KIND

log = logging.getLogger(__name__)

# Seconds to wait after each failed attempt; the attempt after the last one is final.
BACKOFF_S = (30, 120, 600, 3600, 21600)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
TIMEOUT_S = 10.0
# httpx's timeout is per read, so a receiver dripping one byte at a time would never hit it; this bounds the whole send.
DEADLINE_S = 30.0
BATCH = 10
# A claimed row is not picked up again for this long; longer than a whole batch at the deadline, so workers do not
# double send, and short enough that a crash mid-send only delays the retry.
LEASE_S = 600
SECRET_PREFIX = "whsec_"  # noqa: S105

_test_transport: httpx.BaseTransport | None = None


def url_shape_problem(url: str) -> str | None:
    """What is wrong with the URL itself. No network here: this runs while the request body is parsed."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        return "webhook_url is not a valid URL"
    if parts.scheme != "https" or not parts.hostname:
        return "webhook_url must be an https URL"
    if parts.username or parts.password:
        return "webhook_url must not contain a username or password"
    return None


def target_problem(db: Session, tenant_id: uuid.UUID, url: str) -> str | None:
    """Why a job cannot use this URL now: no signing secret, or a host that is not public."""
    if db.get(WebhookSecret, tenant_id) is None:
        return "create a signing secret first: POST /v1/webhooks/secret"
    parts = urlsplit(url)
    try:
        netguard.public_addresses(parts.hostname, parts.port or 443)
    except ProviderError as exc:
        return (
            "webhook_url host cannot be resolved" if exc.retryable else "webhook_url must resolve to public addresses"
        )
    return None


def url_of(db: Session, job_id: uuid.UUID) -> str | None:
    return db.scalar(select(WebhookDelivery.url).where(WebhookDelivery.job_id == job_id))


def stage_events_of(db: Session, job_id: uuid.UUID) -> bool:
    return bool(db.scalar(select(WebhookDelivery.stage_events).where(WebhookDelivery.job_id == job_id)))


def rotate_secret(db: Session, settings: Settings, tenant_id: uuid.UUID) -> tuple[str, datetime]:
    """A new signing secret for the tenant, replacing the old one at once. The caller commits."""
    plain = SECRET_PREFIX + secrets.token_urlsafe(32)
    sealed = seal(settings.signing_secret, tenant_id, plain)
    now = utcnow()
    db.execute(
        insert(WebhookSecret)
        .values(tenant_id=tenant_id, sealed=sealed, created_at=now)
        .on_conflict_do_update(index_elements=[WebhookSecret.tenant_id], set_={"sealed": sealed, "created_at": now})
    )
    return plain, now


def ensure_secret(db: Session, settings: Settings, tenant_id: uuid.UUID) -> None:
    """First-use signing for compatible clients. Preserve secrets chosen by existing native clients."""
    value = seal(settings.signing_secret, tenant_id, SECRET_PREFIX + secrets.token_urlsafe(32))
    db.execute(insert(WebhookSecret).values(tenant_id=tenant_id, sealed=value).on_conflict_do_nothing())


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """The X-VS-Signature value. The timestamp is inside the MAC, so a receiver can refuse old replays."""
    mac = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def payload(delivery_id: uuid.UUID, job: Job, settings: Settings) -> dict:
    base = settings.public_base_url.rstrip("/")
    topic, error = job.topic, job.error
    if job.kind == "studio_import":
        from video_studio.studio.import_source import public_text

        topic = public_text(topic, "Media import")
        error = public_text(error, "The media import failed.")
    event = {
        "id": str(delivery_id),
        "event": f"job.{job.status.value}",
        "job": {
            "id": str(job.id),
            "status": job.status.value,
            "topic": topic,
            "template": job.template,
            "error": error,
            "duration_ms": (job.result or {}).get("duration_ms"),
            "created_at": job.created_at.isoformat(),
            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "url": f"{base}/v1/jobs/{job.id}",
            "files_url": f"{base}/v1/jobs/{job.id}/files",
        },
    }
    if job.kind == CREATIVE_RENDER_KIND and job.batch_id is not None:
        event["job"]["batch_id"] = str(job.batch_id)
        if error:
            event["job"]["error"] = "creative render failed"
    return event


def stage_payload(
    delivery_id: uuid.UUID,
    job: Job,
    settings: Settings,
    *,
    stage: str,
    progress: float | None = None,
    detail: str | None = None,
    timestamp: str | None = None,
) -> dict:
    """Typed `job.stage` webhook payload delivered when a job opts into stage webhooks."""
    base = settings.public_base_url.rstrip("/")
    topic = job.topic
    actual_detail = job.detail if detail is None else detail
    if job.kind == "studio_import":
        from video_studio.studio.import_source import public_text

        topic = public_text(topic, "Media import")
        actual_detail = public_text(actual_detail, "Importing media")
    actual_progress = float(job.progress if progress is None else progress)
    event = {
        "id": str(delivery_id),
        "event": "job.stage",
        "stage": stage,
        "progress": actual_progress,
        "detail": actual_detail,
        "timestamp": timestamp or utcnow().isoformat(),
        "job": {
            "id": str(job.id),
            "status": job.status.value,
            "stage": stage,
            "progress": actual_progress,
            "detail": actual_detail,
            "topic": topic,
            "template": job.template,
            "created_at": job.created_at.isoformat(),
            "url": f"{base}/v1/jobs/{job.id}",
            "events_url": f"{base}/v1/jobs/{job.id}/events",
        },
    }
    if job.kind == CREATIVE_RENDER_KIND and job.batch_id is not None:
        event["job"]["batch_id"] = str(job.batch_id)
    return event


def send_signed(
    url: str,
    secret: str,
    delivery_id: uuid.UUID,
    event_name: str,
    document: dict,
) -> tuple[int | None, str | None, bool]:
    """Serialize, sign with X-VS-Signature, and deliver one webhook through the SSRF-checked path."""
    body = json.dumps(document, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "VideoStudio-Webhook/1",
        "X-VS-Delivery": str(delivery_id),
        "X-VS-Event": event_name,
        "X-VS-Signature": sign(secret, int(time.time()), body),
    }
    return _attempt(url, body, headers)


def _post(url: str, body: bytes, headers: dict[str, str]) -> int:
    """POST to the address netguard checked, keeping the host for TLS verification and the Host header."""
    parts = urlsplit(url)
    port = parts.port or 443
    ip = netguard.public_addresses(parts.hostname, port)[0]
    netloc = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False, transport=_test_transport) as http:
        # stream: the receiver's body is never read, so it cannot make the worker hold a large response.
        with http.stream(
            "POST",
            target,
            content=body,
            headers={**headers, "Host": parts.netloc},
            extensions={"sni_hostname": parts.hostname},
        ) as resp:
            return resp.status_code


def _post_within_deadline(url: str, body: bytes, headers: dict[str, str]) -> int:
    """_post on its own daemon thread. One that outlives the deadline is abandoned: it ends when the receiver hangs up,
    and each delivery has a fixed number of attempts, so a tenant cannot make these pile up without limit."""
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["code"] = _post(url, body, headers)
        except Exception as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, name="webhook-send", daemon=True)
    thread.start()
    thread.join(DEADLINE_S)
    if thread.is_alive():
        raise httpx.TimeoutException("webhook send passed its deadline")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["code"]


def _attempt(url: str, body: bytes, headers: dict[str, str]) -> tuple[int | None, str | None, bool]:
    """(status code, error word, retry?). A refused address never gets better by retrying."""
    try:
        code = _post_within_deadline(url, body, headers)
    except ProviderError as exc:
        return None, "host cannot be resolved" if exc.retryable else "host is not public", exc.retryable
    except httpx.TimeoutException:
        return None, "timed out", True
    except httpx.HTTPError:
        return None, "connection failed", True
    if 200 <= code < 300:
        return code, None, False
    return code, "redirect not followed" if 300 <= code < 400 else "non-2xx response", True


def _claim(now: datetime) -> list[dict]:
    """Lease the due rows of finished jobs. SKIP LOCKED plus the lease keeps several workers from double sending."""
    with session_scope() as db:
        rows = db.execute(
            select(WebhookDelivery, Job)
            .join(Job, Job.id == WebhookDelivery.job_id)
            .where(
                WebhookDelivery.status == "pending",
                WebhookDelivery.next_attempt_at <= now,
                Job.status.in_(TERMINAL),
            )
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(BATCH)
            .with_for_update(of=WebhookDelivery, skip_locked=True)
        ).all()
        claimed = []
        for delivery, job in rows:
            if delivery.attempts >= MAX_ATTEMPTS:  # a worker died during the last attempt
                delivery.status = "failed"
                continue
            delivery.attempts += 1
            delivery.next_attempt_at = now + timedelta(seconds=LEASE_S)
            claimed.append(
                {
                    "id": delivery.id,
                    "tenant_id": delivery.tenant_id,
                    "url": delivery.url,
                    "descript_target": delivery.descript_target,
                    "attempts": delivery.attempts,
                    "sealed": db.scalar(
                        select(WebhookSecret.sealed).where(WebhookSecret.tenant_id == delivery.tenant_id)
                    ),
                    "job": job,
                }
            )
        db.flush()
        for item in claimed:
            db.expunge(item["job"])
        return claimed


def _record(delivery_id: uuid.UUID, attempts: int, code: int | None, error: str | None, retry: bool) -> str:
    now = utcnow()
    if error is None:
        status = "delivered"
    elif retry and attempts < MAX_ATTEMPTS:
        status = "pending"
    else:
        status = "failed"
    with session_scope() as db:
        delivery = db.get(WebhookDelivery, delivery_id, with_for_update=True)
        if delivery is None:  # the job was deleted while sending
            return status
        if delivery.attempts != attempts or delivery.status != "pending":
            return delivery.status
        delivery.status, delivery.last_status_code, delivery.last_error = status, code, error
        if status == "delivered":
            delivery.delivered_at = now
        elif status == "pending":
            delivery.next_attempt_at = now + timedelta(seconds=BACKOFF_S[attempts - 1])
    return status


def enqueue_stage_webhook(
    job_id: uuid.UUID,
    stage: str,
    settings: Settings,
    *,
    progress: float | None = None,
    detail: str | None = None,
    timestamp: str | None = None,
) -> uuid.UUID | None:
    """Queue a durable `job.stage` webhook delivery when this job opted into stage webhooks.

    Returns the delivery UUID if queued, or None when the job has no webhook or stage webhooks are off.
    Never raises so a webhook issue cannot fail a running job.
    """
    try:
        with session_scope() as db:
            row = db.execute(
                select(WebhookDelivery, Job)
                .join(Job, Job.id == WebhookDelivery.job_id)
                .where(
                    WebhookDelivery.job_id == job_id,
                    WebhookDelivery.stage_events.is_(True),
                    WebhookDelivery.descript_target.is_(None),
                )
            ).one_or_none()
            if row is None:
                return None
            delivery, job = row
            delivery_id = uuid.uuid4()
            document = stage_payload(
                delivery_id,
                job,
                settings,
                stage=stage,
                progress=progress,
                detail=detail,
                timestamp=timestamp,
            )
            db.add(
                WebhookEventDelivery(
                    id=delivery_id,
                    job_id=job.id,
                    tenant_id=delivery.tenant_id,
                    url=delivery.url,
                    event="job.stage",
                    payload=document,
                )
            )
            return delivery_id
    except Exception:
        log.warning("job %s: failed to enqueue job.stage webhook for stage %s", job_id, stage, exc_info=True)
        return None


def _claim_stage_events(now: datetime) -> list[dict]:
    """Lease due opt-in mid-job webhook events (such as job.stage) with SKIP LOCKED."""
    with session_scope() as db:
        rows = db.scalars(
            select(WebhookEventDelivery)
            .where(
                WebhookEventDelivery.status == "pending",
                WebhookEventDelivery.next_attempt_at <= now,
            )
            .order_by(WebhookEventDelivery.next_attempt_at, WebhookEventDelivery.created_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        claimed = []
        for delivery in rows:
            if delivery.attempts >= MAX_ATTEMPTS:
                delivery.status = "failed"
                continue
            delivery.attempts += 1
            delivery.next_attempt_at = now + timedelta(seconds=LEASE_S)
            claimed.append(
                {
                    "id": delivery.id,
                    "tenant_id": delivery.tenant_id,
                    "url": delivery.url,
                    "event": delivery.event,
                    "payload": delivery.payload,
                    "attempts": delivery.attempts,
                    "sealed": db.scalar(
                        select(WebhookSecret.sealed).where(WebhookSecret.tenant_id == delivery.tenant_id)
                    ),
                }
            )
        db.flush()
        return claimed


def _record_stage_event(delivery_id: uuid.UUID, attempts: int, code: int | None, error: str | None, retry: bool) -> str:
    now = utcnow()
    if error is None:
        status = "delivered"
    elif retry and attempts < MAX_ATTEMPTS:
        status = "pending"
    else:
        status = "failed"
    with session_scope() as db:
        delivery = db.get(WebhookEventDelivery, delivery_id, with_for_update=True)
        if delivery is None:
            return status
        if delivery.attempts != attempts or delivery.status != "pending":
            return delivery.status
        delivery.status, delivery.last_status_code, delivery.last_error = status, code, error
        if status == "delivered":
            delivery.delivered_at = now
        elif status == "pending":
            delivery.next_attempt_at = now + timedelta(seconds=BACKOFF_S[attempts - 1])
    return status


def deliver_stage_due(settings: Settings) -> int:
    """Send every due opt-in mid-job webhook event (`job.stage`) through the signed webhook path."""
    claimed = _claim_stage_events(utcnow())
    for item in claimed:
        try:
            if item["sealed"] is None:
                raise SecretError("no signing secret")
            secret = open_(settings.signing_secret, item["tenant_id"], item["sealed"])
        except SecretError:
            log.warning("stage webhook %s: signing secret unavailable", item["id"])
            _record_stage_event(item["id"], item["attempts"], None, "signing secret unavailable", True)
            continue
        code, error, retry = send_signed(item["url"], secret, item["id"], item["event"], item["payload"])
        status = _record_stage_event(item["id"], item["attempts"], code, error, retry)
        log.info("stage webhook %s attempt %d: %s (%s)", item["id"], item["attempts"], status, code or error)
    return len(claimed)


def deliver_due(settings: Settings) -> int:
    """One sweep: send every due terminal and stage webhook and record each outcome. Returns how many were attempted."""
    claimed = _claim(utcnow())
    for item in claimed:
        try:
            if item["sealed"] is None:
                raise SecretError("no signing secret")
            secret = open_(settings.signing_secret, item["tenant_id"], item["sealed"])
        except SecretError:
            # Never send unsigned; the tenant can create a new secret before the next attempt.
            log.warning("webhook %s: signing secret unavailable", item["id"])
            _record(item["id"], item["attempts"], None, "signing secret unavailable", True)
            continue
        job = item["job"]
        url = item["url"]
        if item["descript_target"]:
            from fastapi import HTTPException

            from video_studio.descript_jobs import get_job

            try:
                url = open_(settings.signing_secret, item["tenant_id"], item["descript_target"])
                with session_scope() as db:
                    document = get_job(job.id, item["tenant_id"], db).model_dump(mode="json", exclude_none=True)
            except SecretError:
                _record(item["id"], item["attempts"], None, "callback target unavailable", False)
                continue
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                _record(item["id"], item["attempts"], None, "job no longer available", False)
                continue
        else:
            document = payload(item["id"], job, settings)
        code, error, retry = send_signed(url, secret, item["id"], f"job.{item['job'].status.value}", document)
        status = _record(item["id"], item["attempts"], code, error, retry)
        # The URL can carry the tenant's own token, so it is not logged.
        log.info("webhook %s attempt %d: %s (%s)", item["id"], item["attempts"], status, code or error)
    stage_count = deliver_stage_due(settings)
    sub_count = 0
    try:
        from video_studio.automation_api import deliver_due_subscriptions

        sub_count = deliver_due_subscriptions(settings, transport=_test_transport)
    except Exception:
        log.warning("automation subscription webhook pass failed", exc_info=True)
    return len(claimed) + stage_count + sub_count
