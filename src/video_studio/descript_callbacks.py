"""Descript terminal job callbacks delivered by the native webhook worker."""

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from video_studio import webhooks
from video_studio.config import get_settings
from video_studio.db import Job, WebhookDelivery, WebhookSecret
from video_studio.descript_http import OptionalField
from video_studio.tenant_secrets import SecretError, open_, seal

CallbackUrl = OptionalField[Annotated[str, Field(min_length=1, max_length=2048, json_schema_extra={"format": "uri"})]]


def check_callback_replay(db, job_id, tenant_id, requested: str | None) -> None:
    sealed = db.scalar(
        select(WebhookDelivery.descript_target).where(
            WebhookDelivery.job_id == job_id, WebhookDelivery.tenant_id == tenant_id
        )
    )
    try:
        original = open_(get_settings().signing_secret, tenant_id, sealed) if sealed else None
    except SecretError:
        raise HTTPException(409, "The original callback can no longer be replayed.") from None
    if requested != original:
        raise HTTPException(409, "Idempotency key reused with a different callback.")


def attach_callback(db, job: Job, url: str | None) -> None:
    """Called before the new job commits, under its tenant's admission lock."""
    if url is None:
        return
    if webhooks.url_shape_problem(url) or url != url.strip() or not url.isprintable() or "#" in url:
        raise HTTPException(400, "Provide a valid public HTTPS callback URL without credentials or a fragment.")
    parts = urlsplit(url)
    settings = get_settings()
    try:
        if db.get(WebhookSecret, job.tenant_id) is None:
            webhooks.ensure_secret(db, settings, job.tenant_id)
        problem = webhooks.target_problem(db, job.tenant_id, url)
        if problem:
            raise HTTPException(400, problem.replace("webhook_url", "callback_url"))
        target = seal(settings.signing_secret, job.tenant_id, url)
    except SecretError:
        raise HTTPException(503, "Job callbacks are temporarily unavailable.") from None
    db.flush()
    db.add(
        WebhookDelivery(job_id=job.id, tenant_id=job.tenant_id, url=f"https://{parts.netloc}", descript_target=target)
    )
