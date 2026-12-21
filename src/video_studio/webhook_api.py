"""Webhook routes (VS-07-009): the tenant's signing secret and one job's delivery state. Sending is in webhooks.py."""

import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select

from video_studio.api import DbSession, TenantId, _owned_job, _unprocessable
from video_studio.config import get_settings
from video_studio.db import ApiKey, WebhookDelivery, WebhookSecret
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
    stage_events: bool = False
    status: str
    attempts: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None


class WebhookConfigOut(BaseModel):
    configured: bool
    stage_events: bool
    key_stage_events: bool


class WebhookConfigUpdate(BaseModel):
    stage_events: bool | None = None
    key_stage_events: bool | None = None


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


def _webhook_config_out(db: DbSession, tenant_id: uuid.UUID, request: Request) -> WebhookConfigOut:
    secret_row = db.get(WebhookSecret, tenant_id)
    key_id = getattr(request.state, "api_key_id", None)
    key_row = db.get(ApiKey, key_id) if key_id is not None else None
    return WebhookConfigOut(
        configured=secret_row is not None,
        stage_events=bool(secret_row.stage_events) if secret_row is not None else False,
        key_stage_events=bool(key_row.stage_webhooks) if key_row is not None else False,
    )


@router.get("/v1/webhooks/config", response_model=WebhookConfigOut)
def get_webhook_config(tenant_id: TenantId, request: Request, db: DbSession) -> WebhookConfigOut:
    """Opt-in webhook event configuration for this tenant and the authenticating API key."""
    return _webhook_config_out(db, tenant_id, request)


@router.put("/v1/webhooks/config", response_model=WebhookConfigOut)
def update_webhook_config(
    body: WebhookConfigUpdate, tenant_id: TenantId, request: Request, db: DbSession
) -> WebhookConfigOut:
    """Opt into or out of `job.stage` webhooks at the tenant webhook config or API key level."""
    if body.stage_events is None and body.key_stage_events is None:
        raise _unprocessable("stage_events", "provide stage_events or key_stage_events")
    if body.stage_events is not None:
        secret_row = db.get(WebhookSecret, tenant_id)
        if secret_row is None:
            raise _unprocessable("stage_events", "create a signing secret first: POST /v1/webhooks/secret")
        secret_row.stage_events = body.stage_events
    if body.key_stage_events is not None:
        key_id = getattr(request.state, "api_key_id", None)
        key_row = db.get(ApiKey, key_id) if key_id is not None else None
        if key_row is not None:
            key_row.stage_webhooks = body.key_stage_events
    db.commit()
    out = _webhook_config_out(db, tenant_id, request)
    audit("webhook.config_updated", stage_events=out.stage_events, key_stage_events=out.key_stage_events)
    return out


@router.get("/v1/jobs/{job_id}/webhook", response_model=DeliveryOut)
def job_webhook(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DeliveryOut:
    _owned_job(db, tenant_id, job_id)
    row = db.scalar(select(WebhookDelivery).where(WebhookDelivery.job_id == job_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this job has no webhook")
    out = DeliveryOut.model_validate(row, from_attributes=True)
    return out if row.status == "pending" else out.model_copy(update={"next_attempt_at": None})
