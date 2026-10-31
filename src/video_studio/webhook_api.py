"""Webhook routes (VS-07-009): the tenant's signing secret and one job's delivery state. Sending is in webhooks.py."""

import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select

from video_studio.api import DbSession, TenantId, _owned_job
from video_studio.config import get_settings
from video_studio.db import WebhookDelivery, WebhookSecret
from video_studio.observability import audit
from video_studio.tenant_secrets import SecretError
from video_studio.webhooks import rotate_secret

router = APIRouter()


class SecretCreated(BaseModel):
    secret: str
    created_at: datetime


class SecretState(BaseModel):
    configured: bool
    created_at: datetime | None = None


class DeliveryOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    url: str
    status: str
    attempts: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None


@router.post("/v1/webhooks/secret", status_code=status.HTTP_201_CREATED, response_model=SecretCreated)
def create_secret(tenant_id: TenantId, db: DbSession) -> SecretCreated:
    try:
        secret, created_at = rotate_secret(db, get_settings(), tenant_id)
    except SecretError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook secrets are not available") from exc
    db.commit()
    audit("webhook.secret_rotated")
    return SecretCreated(secret=secret, created_at=created_at)


@router.get("/v1/webhooks/secret", response_model=SecretState)
def secret_state(tenant_id: TenantId, db: DbSession) -> SecretState:
    row = db.get(WebhookSecret, tenant_id)
    return SecretState(configured=row is not None, created_at=row.created_at if row else None)


@router.get("/v1/jobs/{job_id}/webhook", response_model=DeliveryOut)
def job_webhook(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DeliveryOut:
    _owned_job(db, tenant_id, job_id)
    row = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == job_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this job has no webhook")
    out = DeliveryOut.model_validate(row, from_attributes=True)
    return out if row.status == "pending" else out.model_copy(update={"next_attempt_at": None})
