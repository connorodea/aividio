"""Authenticated HTTP API for Zapier, Make, and n8n automation connectors & REST Hook subscriptions (VS-09-003).

Endpoints (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  GET    /v1/integrations/connectors                           list supported connectors, events, and status
  GET    /v1/integrations/connectors/{connector}               export schema-validated n8n/Make/Zapier definition
  POST   /v1/integrations/connectors/validate                  validate all connector definitions against this server
  POST   /v1/integrations/webhooks/verify                      verify an X-VS-Signature against this tenant's secret
  POST   /v1/webhooks/subscriptions                            register a REST Hook subscription (201)
  GET    /v1/webhooks/subscriptions                            list this tenant's active REST Hook subscriptions
  GET    /v1/webhooks/subscriptions/{subscription_id}          inspect one owned REST Hook subscription (404 other)
  DELETE /v1/webhooks/subscriptions/{subscription_id}          unsubscribe one owned REST Hook subscription (404 other)
  GET    /v1/webhooks/subscriptions/{subscription_id}/deliveries  list delivery logs for one owned subscription (404)
  POST   /v1/webhooks/subscriptions/{subscription_id}/test     dispatch a signed synthetic test event (404 other)
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from video_studio import automation_connectors as ac
from video_studio import templates, voices, webhooks
from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import TERMINAL, Job, WebhookSecret, session_scope
from video_studio.observability import audit
from video_studio.tenant_secrets import SecretError, open_

router = APIRouter()
log = logging.getLogger(__name__)

ConnectorName = Literal["zapier", "make", "n8n"]

_CONNECTOR_CATALOG: dict[str, dict[str, Any]] = {
    "n8n": {
        "name": "n8n",
        "display_name": "n8n Community Node",
        "package_name": "n8n-nodes-video-studio",
        "license": "MIT",
        "pricing": "free",
        "auth": "bearer_api_key",
        "actions": ["job:create", "job:get", "job:listFiles"],
        "triggers": ["videoStudioTrigger"],
        "marketplace_published": False,
    },
    "make": {
        "name": "make",
        "display_name": "Make Custom App",
        "package_name": "video-studio",
        "license": "MIT",
        "pricing": "free",
        "auth": "bearer_api_key",
        "actions": ["createJob", "getJob", "listTemplates", "listVoices"],
        "triggers": ["jobFinished"],
        "marketplace_published": False,
    },
    "zapier": {
        "name": "zapier",
        "display_name": "Zapier Platform App",
        "package_name": "video-studio",
        "license": "MIT",
        "pricing": "free",
        "auth": "bearer_api_key",
        "actions": ["create_job"],
        "triggers": ["job_finished"],
        "marketplace_published": False,
    },
}


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectorSummaryOut(BaseModel):
    name: str
    display_name: str
    package_name: str
    license: str
    pricing: str
    auth: str
    actions: list[str]
    triggers: list[str]
    marketplace_published: bool


class ConnectorsListOut(BaseModel):
    base_url: str
    connectors: list[ConnectorSummaryOut]
    supported_events: list[str]
    signature_header: str
    delivery_header: str
    event_header: str
    valid: bool
    template_count: int
    voice_count: int


class ConnectorDescriptorOut(BaseModel):
    connector: str
    base_url: str
    valid: bool
    descriptor: dict[str, Any]


class ConnectorValidateIn(_StrictIn):
    base_url: str | None = Field(default=None, max_length=ac.MAX_URL_LENGTH)


class ConnectorValidationOut(BaseModel):
    valid: bool
    base_url: str
    connectors: list[str]
    template_ids: list[str]
    voice_ids: list[str]
    events: list[str]


class WebhookVerifyIn(_StrictIn):
    signature: str = Field(min_length=1, max_length=512)
    body: str = Field(min_length=2, max_length=1_048_576)
    tolerance_s: int = Field(default=ac.DEFAULT_TOLERANCE_S, ge=1, le=3600)


class WebhookVerifyOut(BaseModel):
    valid: bool
    timestamp: int
    delivery_id: str | None = None
    event: str | None = None


class SubscriptionCreateIn(_StrictIn):
    connector: ConnectorName
    target_url: str = Field(min_length=8, max_length=ac.MAX_URL_LENGTH)
    events: list[str] = Field(default_factory=lambda: ["job.succeeded"], min_length=1, max_length=10)


class SubscriptionOut(BaseModel):
    id: str
    tenant_id: str
    connector: str
    target_url: str
    events: list[str]
    active: bool
    created_at: str


class SubscriptionDeleteOut(BaseModel):
    id: str
    unsubscribed: bool


class SubscriptionDeliveryOut(BaseModel):
    id: str
    subscription_id: str
    connector: str
    delivery_id: str
    event: str
    status: str
    status_code: int | None = None
    error: str | None = None
    target_url: str
    created_at: str


def _store(settings: Settings | None = None) -> ac.AutomationSubscriptionStore:
    cfg = settings or get_settings()
    return ac.AutomationSubscriptionStore(ac.default_store_path(cfg.data_dir))


def _effective_base_url(settings: Settings, override: str | None = None) -> str:
    if override is not None:
        return ac._validate_base_url(override)
    candidate = (settings.public_base_url or "").strip()
    if candidate.startswith("https://"):
        try:
            return ac._validate_base_url(candidate)
        except ac.AutomationConnectorError:
            pass
    return ac.DEFAULT_BASE_URL


def _server_voices(settings: Settings) -> list[voices.Voice]:
    installed = voices.installed(settings)
    if installed:
        return installed
    return ac.canonical_voices()


def _raise_for_connector_error(exc: ac.AutomationConnectorError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _open_tenant_webhook_secret(db: DbSession, settings: Settings, tenant_id: uuid.UUID) -> str:
    row = db.get(WebhookSecret, tenant_id)
    if row is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "create a signing secret first: POST /v1/webhooks/secret",
        )
    try:
        return open_(settings.signing_secret, tenant_id, row.sealed)
    except SecretError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook secrets are not available") from exc


@router.get("/v1/integrations/connectors", response_model=ConnectorsListOut)
def list_connectors(_tenant_id: TenantId) -> ConnectorsListOut:
    """List supported automation connectors (Zapier, Make, n8n), events, headers, and live parity status."""
    settings = get_settings()
    base = _effective_base_url(settings)
    resolved_voices = _server_voices(settings)
    n8n_pkg = ac.build_n8n_node_package(base, voices_list=resolved_voices)
    make_app = ac.build_make_custom_app(base, voices_list=resolved_voices)
    zapier_app = ac.build_zapier_app_definition(base, voices_list=resolved_voices)
    check = ac.validate_connector_descriptors(
        n8n_pkg=n8n_pkg,
        make_app=make_app,
        zapier_app=zapier_app,
        voices_list=resolved_voices,
    )
    return ConnectorsListOut(
        base_url=base,
        connectors=[ConnectorSummaryOut(**_CONNECTOR_CATALOG[k]) for k in ac.SUPPORTED_CONNECTORS],
        supported_events=list(ac.SUPPORTED_EVENTS),
        signature_header=ac.SIGNATURE_HEADER,
        delivery_header=ac.DELIVERY_HEADER,
        event_header=ac.EVENT_HEADER,
        valid=bool(check["valid"]),
        template_count=len(check["template_ids"]),
        voice_count=len(check["voice_ids"]),
    )


@router.get("/v1/integrations/connectors/{connector}", response_model=ConnectorDescriptorOut)
def get_connector(
    connector: str,
    _tenant_id: TenantId,
    base_url: str | None = Query(default=None, max_length=ac.MAX_URL_LENGTH),
) -> ConnectorDescriptorOut:
    """Export the schema-validated Zapier, Make, or n8n connector descriptor tailored to this server."""
    if connector not in ac.SUPPORTED_CONNECTORS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "connector not found")
    settings = get_settings()
    try:
        base = _effective_base_url(settings, base_url)
        resolved_voices = _server_voices(settings)
        n8n_pkg = ac.build_n8n_node_package(base, voices_list=resolved_voices)
        make_app = ac.build_make_custom_app(base, voices_list=resolved_voices)
        zapier_app = ac.build_zapier_app_definition(base, voices_list=resolved_voices)
        check = ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=make_app,
            zapier_app=zapier_app,
            voices_list=resolved_voices,
        )
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    mapping = {"n8n": n8n_pkg, "make": make_app, "zapier": zapier_app}
    return ConnectorDescriptorOut(
        connector=connector,
        base_url=base,
        valid=bool(check["valid"]),
        descriptor=mapping[connector],
    )


@router.post("/v1/integrations/connectors/validate", response_model=ConnectorValidationOut)
def validate_connectors(
    _tenant_id: TenantId,
    body: ConnectorValidateIn | None = None,
) -> ConnectorValidationOut:
    """Validate Zapier, Make, and n8n connector descriptors against this server's templates and voices."""
    settings = get_settings()
    override = body.base_url if body is not None else None
    try:
        base = _effective_base_url(settings, override)
        resolved_voices = _server_voices(settings)
        n8n_pkg = ac.build_n8n_node_package(base, voices_list=resolved_voices)
        make_app = ac.build_make_custom_app(base, voices_list=resolved_voices)
        zapier_app = ac.build_zapier_app_definition(base, voices_list=resolved_voices)
        check = ac.validate_connector_descriptors(
            n8n_pkg=n8n_pkg,
            make_app=make_app,
            zapier_app=zapier_app,
            voices_list=resolved_voices,
        )
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    return ConnectorValidationOut(
        valid=bool(check["valid"]),
        base_url=base,
        connectors=list(check["connectors"]),
        template_ids=list(check["template_ids"]),
        voice_ids=list(check["voice_ids"]),
        events=list(check["events"]),
    )


@router.post("/v1/integrations/webhooks/verify", response_model=WebhookVerifyOut)
def verify_webhook(
    body: WebhookVerifyIn,
    tenant_id: TenantId,
    db: DbSession,
) -> WebhookVerifyOut:
    """Verify an X-VS-Signature header and raw JSON payload against the authenticated tenant's webhook secret."""
    settings = get_settings()
    secret = _open_tenant_webhook_secret(db, settings, tenant_id)
    try:
        verified_ts = ac.verify_webhook_signature(
            secret,
            body.signature,
            body.body,
            tolerance_s=body.tolerance_s,
        )
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)

    delivery_id: str | None = None
    event_name: str | None = None
    try:
        parsed = json.loads(body.body)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("id"), str):
                delivery_id = parsed["id"]
            if isinstance(parsed.get("event"), str):
                event_name = parsed["event"]
    except ValueError:
        pass
    return WebhookVerifyOut(valid=True, timestamp=verified_ts, delivery_id=delivery_id, event=event_name)


@router.post("/v1/webhooks/subscriptions", status_code=status.HTTP_201_CREATED, response_model=SubscriptionOut)
def create_subscription(
    body: SubscriptionCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> SubscriptionOut:
    """Register a tenant-owned REST Hook subscription for Zapier, Make, or n8n."""
    settings = get_settings()
    # Require an active signing secret before accepting REST Hook subscriptions (same policy as POST /v1/jobs).
    _open_tenant_webhook_secret(db, settings, tenant_id)
    try:
        row = _store(settings).subscribe(
            str(tenant_id),
            connector=body.connector,
            target_url=body.target_url,
            events=body.events,
        )
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    audit("webhook.subscription_created", subscription_id=row["id"], connector=row["connector"], events=row["events"])
    return SubscriptionOut(**row)


@router.get("/v1/webhooks/subscriptions", response_model=list[SubscriptionOut])
def list_subscriptions(
    tenant_id: TenantId,
    connector: ConnectorName | None = None,
) -> list[SubscriptionOut]:
    """List this tenant's active REST Hook subscriptions, optionally filtered by connector."""
    settings = get_settings()
    try:
        rows = _store(settings).list_subscriptions(str(tenant_id), connector=connector)
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    return [SubscriptionOut(**r) for r in rows]


@router.get("/v1/webhooks/subscriptions/{subscription_id}", response_model=SubscriptionOut)
def get_subscription(
    subscription_id: str,
    tenant_id: TenantId,
) -> SubscriptionOut:
    """Inspect one owned REST Hook subscription. Returns 404 for unknown or another tenant's subscription."""
    settings = get_settings()
    try:
        row = _store(settings).get_subscription(str(tenant_id), subscription_id)
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    return SubscriptionOut(**row)


@router.delete("/v1/webhooks/subscriptions/{subscription_id}", response_model=SubscriptionDeleteOut)
def delete_subscription(
    subscription_id: str,
    tenant_id: TenantId,
) -> SubscriptionDeleteOut:
    """Unsubscribe / deactivate one owned REST Hook subscription. Returns 404 for another tenant's subscription."""
    settings = get_settings()
    try:
        row = _store(settings).unsubscribe(str(tenant_id), subscription_id)
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    audit("webhook.subscription_deleted", subscription_id=row["id"])
    return SubscriptionDeleteOut(**row)


@router.get(
    "/v1/webhooks/subscriptions/{subscription_id}/deliveries",
    response_model=list[SubscriptionDeliveryOut],
)
def list_subscription_deliveries(
    subscription_id: str,
    tenant_id: TenantId,
) -> list[SubscriptionDeliveryOut]:
    """List sanitized delivery records for one owned REST Hook subscription (404 for another tenant)."""
    settings = get_settings()
    try:
        rows = _store(settings).list_deliveries(str(tenant_id), subscription_id=subscription_id)
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    return [SubscriptionDeliveryOut(**r) for r in rows]


@router.post(
    "/v1/webhooks/subscriptions/{subscription_id}/test",
    response_model=SubscriptionDeliveryOut,
)
def test_subscription(
    subscription_id: str,
    tenant_id: TenantId,
    db: DbSession,
) -> SubscriptionDeliveryOut:
    """Send a signed synthetic `job.succeeded` test event to one owned REST Hook subscription."""
    settings = get_settings()
    store = _store(settings)
    # Check tenant ownership FIRST so cross-tenant callers always get 404 before secret validation.
    try:
        sub = store.get_subscription(str(tenant_id), subscription_id)
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)

    secret = _open_tenant_webhook_secret(db, settings, tenant_id)
    base = _effective_base_url(settings)
    sample_job_id = str(uuid.uuid4())
    now_iso = ac._utcnow_iso()
    event_name = sub["events"][0] if sub["events"] else "job.succeeded"
    sample_job = {
        "id": sample_job_id,
        "status": "succeeded" if event_name == "job.succeeded" else event_name.split(".", 1)[-1],
        "topic": "Automation connector test event",
        "template": templates.DEFAULT_TEMPLATE,
        "error": None,
        "duration_ms": 15000,
        "created_at": now_iso,
        "finished_at": now_iso,
        "url": f"{base}/v1/jobs/{sample_job_id}",
        "files_url": f"{base}/v1/jobs/{sample_job_id}/files",
        "test": True,
    }
    try:
        outcomes = store.dispatch_job_event(
            str(tenant_id),
            event=event_name,
            job_payload=sample_job,
            signing_secret=secret,
            subscription_id=subscription_id,
            transport=webhooks._test_transport,
        )
    except ac.AutomationConnectorError as exc:
        _raise_for_connector_error(exc)
    if not outcomes:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "subscription not found")
    audit(
        "webhook.subscription_tested",
        subscription_id=subscription_id,
        status=outcomes[0]["status"],
        status_code=outcomes[0]["status_code"],
    )
    return SubscriptionDeliveryOut(**outcomes[0])


def deliver_due_subscriptions(
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Fan out newly finished jobs to matching active REST Hook subscriptions (Zapier, Make, n8n).

    Idempotent per (subscription_id, job_id). Returns the number of webhook deliveries attempted.
    Does no database work when no tenant has active subscriptions.
    """
    store_path = ac.default_store_path(settings.data_dir)
    if not store_path.exists():
        return 0

    store = ac.AutomationSubscriptionStore(store_path)
    tenant_ids = store.list_active_tenants_with_subscriptions()
    if not tenant_ids:
        return 0

    effective_transport = transport if transport is not None else webhooks._test_transport
    dispatched = 0

    for raw_tid in tenant_ids:
        try:
            tenant_uuid = uuid.UUID(raw_tid)
        except ValueError:
            continue
        subs = store.list_subscriptions(raw_tid)
        if not subs:
            continue

        earliest_sub_at: datetime | None = None
        for sub in subs:
            try:
                created_dt = datetime.fromisoformat(sub["created_at"])
            except ValueError:
                continue
            if earliest_sub_at is None or created_dt < earliest_sub_at:
                earliest_sub_at = created_dt

        with session_scope() as db:
            secret_row = db.get(WebhookSecret, tenant_uuid)
            if secret_row is None:
                continue
            try:
                secret = open_(settings.signing_secret, tenant_uuid, secret_row.sealed)
            except SecretError:
                log.warning("automation subscriptions for tenant %s: signing secret unavailable", tenant_uuid)
                continue

            q = select(Job).where(Job.tenant_id == tenant_uuid, Job.status.in_(TERMINAL))
            if earliest_sub_at is not None:
                q = q.where(Job.finished_at.is_not(None), Job.finished_at >= earliest_sub_at)
            jobs = db.scalars(q.order_by(Job.finished_at.asc()).limit(100)).all()
            for job in jobs:
                db.expunge(job)

        for job in jobs:
            raw_event = f"job.{job.status.value}"
            try:
                canonical_event = ac._normalize_event(raw_event)
            except ac.AutomationConnectorError:
                continue
            doc = webhooks.payload(uuid.uuid4(), job, settings)
            job_payload = doc["job"]
            for sub in subs:
                if canonical_event not in sub["events"]:
                    continue
                try:
                    sub_created = datetime.fromisoformat(sub["created_at"])
                except ValueError:
                    sub_created = None
                if sub_created is not None and job.finished_at is not None and job.finished_at < sub_created:
                    continue
                if store.has_job_dispatch(sub["id"], str(job.id)):
                    continue
                outcomes = store.dispatch_job_event(
                    raw_tid,
                    event=canonical_event,
                    job_payload=job_payload,
                    signing_secret=secret,
                    subscription_id=sub["id"],
                    job_id=str(job.id),
                    transport=effective_transport,
                )
                dispatched += len(outcomes)

    return dispatched
