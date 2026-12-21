"""Tenant-owned delivery destinations REST API (`/v1/destinations/*`).

Routes:
  POST   /v1/destinations                                  Create an encrypted delivery destination
  GET    /v1/destinations                                  List this tenant's delivery destinations
  GET    /v1/destinations/deliveries/{delivery_id}         Inspect one delivery receipt
  POST   /v1/destinations/deliveries/{delivery_id}/retry   Trigger an immediate retry for a delivery
  GET    /v1/destinations/{destination_id}                 Show one destination (credentials redacted)
  PATCH  /v1/destinations/{destination_id}                 Update config/enabled or rotate credentials
  DELETE /v1/destinations/{destination_id}                 Delete a destination
  GET    /v1/destinations/{destination_id}/deliveries      List delivery receipts for a destination
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import Settings, get_settings
from video_studio.db import DestinationDelivery, TenantDestination, utcnow
from video_studio.destinations import (
    DestinationError,
    credential_key_names,
    execute_delivery,
    open_credentials,
    seal_credentials,
    validate_destination_spec,
)
from video_studio.storage import job_dir
from video_studio.tenant_secrets import SecretError

router = APIRouter()
log = logging.getLogger(__name__)

DestinationKind = Literal["s3", "r2", "gcs", "azure_blob", "mux", "vimeo", "http_push"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DestinationCreate(_StrictModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
    kind: DestinationKind
    config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True


class DestinationUpdate(_StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
    config: dict[str, Any] | None = None
    credentials: dict[str, str] | None = None
    enabled: bool | None = None


class DestinationOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: DestinationKind
    config: dict[str, Any]
    has_credentials: bool
    credential_keys: list[str]
    enabled: bool
    created_at: datetime
    updated_at: datetime


class DestinationDeliveryOut(BaseModel):
    id: uuid.UUID
    destination_id: uuid.UUID
    job_id: uuid.UUID
    serve_asset_id: uuid.UUID | None
    source_file: str
    remote_key: str | None
    remote_url: str | None
    status: str
    attempts: int
    next_attempt_at: datetime
    last_status_code: int | None
    last_error: str | None
    receipt: dict[str, Any] | None
    delivered_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _dest_out(row: TenantDestination, settings: Settings) -> DestinationOut:
    keys = credential_key_names(settings.signing_secret, row.tenant_id, row.credentials_sealed)
    return DestinationOut(
        id=row.id,
        name=row.name,
        kind=row.kind,  # type: ignore[arg-type]
        config=dict(row.config or {}),
        has_credentials=bool(row.credentials_sealed),
        credential_keys=keys,
        enabled=bool(row.enabled),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _delivery_out(row: DestinationDelivery) -> DestinationDeliveryOut:
    return DestinationDeliveryOut(
        id=row.id,
        destination_id=row.destination_id,
        job_id=row.job_id,
        serve_asset_id=row.serve_asset_id,
        source_file=row.source_file,
        remote_key=row.remote_key,
        remote_url=row.remote_url,
        status=row.status,
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        last_status_code=row.last_status_code,
        last_error=row.last_error,
        receipt=dict(row.receipt) if isinstance(row.receipt, dict) else None,
        delivered_at=row.delivered_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _owned_destination(db: Session, tenant_id: uuid.UUID, destination_id: uuid.UUID) -> TenantDestination:
    row = db.scalar(
        select(TenantDestination).where(
            TenantDestination.id == destination_id,
            TenantDestination.tenant_id == tenant_id,
            TenantDestination.deleted_at.is_(None),
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
    return row


def _owned_delivery(db: Session, tenant_id: uuid.UUID, delivery_id: uuid.UUID) -> DestinationDelivery:
    row = db.scalar(
        select(DestinationDelivery).where(
            DestinationDelivery.id == delivery_id,
            DestinationDelivery.tenant_id == tenant_id,
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "destination delivery not found")
    return row


@router.post("/v1/destinations", status_code=status.HTTP_201_CREATED, response_model=DestinationOut)
def create_destination(body: DestinationCreate, tenant_id: TenantId, db: DbSession) -> DestinationOut:
    """Create a tenant-owned encrypted delivery destination (credentials are sealed with tenant_secrets)."""
    settings = get_settings()
    try:
        clean_cfg, clean_creds = validate_destination_spec(body.kind, body.config, body.credentials, check_dns=True)
    except DestinationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    try:
        sealed = seal_credentials(settings.signing_secret, tenant_id, clean_creds)
    except SecretError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    existing = db.scalar(
        select(TenantDestination).where(
            TenantDestination.tenant_id == tenant_id,
            TenantDestination.name == body.name,
            TenantDestination.deleted_at.is_(None),
        )
    )
    if existing is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"destination {body.name!r} already exists")

    now = utcnow()
    row = TenantDestination(
        tenant_id=tenant_id,
        name=body.name,
        kind=body.kind,
        config=clean_cfg,
        credentials_sealed=sealed,
        enabled=body.enabled,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"destination {body.name!r} already exists") from exc
    return _dest_out(row, settings)


@router.get("/v1/destinations", response_model=list[DestinationOut])
def list_destinations(
    tenant_id: TenantId,
    db: DbSession,
    kind: Annotated[DestinationKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DestinationOut]:
    """List this tenant's configured delivery destinations (credentials are never returned)."""
    settings = get_settings()
    q = select(TenantDestination).where(
        TenantDestination.tenant_id == tenant_id,
        TenantDestination.deleted_at.is_(None),
    )
    if kind is not None:
        q = q.where(TenantDestination.kind == kind)
    rows = db.scalars(q.order_by(TenantDestination.created_at.desc()).limit(limit)).all()
    return [_dest_out(r, settings) for r in rows]


@router.get("/v1/destinations/deliveries/{delivery_id}", response_model=DestinationDeliveryOut)
def get_destination_delivery(
    delivery_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> DestinationDeliveryOut:
    """Inspect one destination delivery receipt owned by the authenticated tenant."""
    return _delivery_out(_owned_delivery(db, tenant_id, delivery_id))


@router.post("/v1/destinations/deliveries/{delivery_id}/retry", response_model=DestinationDeliveryOut)
def retry_destination_delivery(
    delivery_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
) -> DestinationDeliveryOut:
    """Trigger an immediate delivery retry for a pending or failed destination delivery."""
    settings = get_settings()
    delivery = _owned_delivery(db, tenant_id, delivery_id)
    if delivery.status == "delivered":
        raise HTTPException(status.HTTP_409_CONFLICT, "destination delivery already succeeded")
    src = job_dir(settings.data_dir, tenant_id, delivery.job_id) / delivery.source_file
    if not src.is_file():
        raise HTTPException(status.HTTP_410_GONE, "rendered file is no longer available on disk")
    execute_delivery(db, settings, delivery, src)
    db.commit()
    return _delivery_out(delivery)


@router.get("/v1/destinations/{destination_id}", response_model=DestinationOut)
def get_destination(destination_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> DestinationOut:
    """Inspect one tenant-owned delivery destination (credentials are never returned)."""
    row = _owned_destination(db, tenant_id, destination_id)
    return _dest_out(row, get_settings())


@router.patch("/v1/destinations/{destination_id}", response_model=DestinationOut)
def update_destination(
    destination_id: uuid.UUID,
    body: DestinationUpdate,
    tenant_id: TenantId,
    db: DbSession,
) -> DestinationOut:
    """Update a tenant-owned delivery destination's name, config, enabled flag, or credentials."""
    settings = get_settings()
    row = _owned_destination(db, tenant_id, destination_id)
    next_config = body.config if body.config is not None else dict(row.config or {})
    if body.credentials is not None:
        next_creds: dict[str, Any] = body.credentials
    else:
        try:
            next_creds = open_credentials(settings.signing_secret, tenant_id, row.credentials_sealed)
        except SecretError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    try:
        clean_cfg, clean_creds = validate_destination_spec(row.kind, next_config, next_creds, check_dns=True)
    except DestinationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if body.name is not None and body.name != row.name:
        dup = db.scalar(
            select(TenantDestination).where(
                TenantDestination.tenant_id == tenant_id,
                TenantDestination.name == body.name,
                TenantDestination.deleted_at.is_(None),
            )
        )
        if dup is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, f"destination {body.name!r} already exists")
        row.name = body.name

    row.config = clean_cfg
    if body.credentials is not None:
        try:
            row.credentials_sealed = seal_credentials(settings.signing_secret, tenant_id, clean_creds)
        except SecretError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if body.enabled is not None:
        row.enabled = body.enabled
    row.updated_at = utcnow()
    db.flush()
    return _dest_out(row, settings)


@router.delete("/v1/destinations/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_destination(destination_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Response:
    """Soft-delete a tenant-owned delivery destination."""
    row = _owned_destination(db, tenant_id, destination_id)
    row.deleted_at = utcnow()
    row.enabled = False
    db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/v1/destinations/{destination_id}/deliveries", response_model=list[DestinationDeliveryOut])
def list_destination_deliveries(
    destination_id: uuid.UUID,
    tenant_id: TenantId,
    db: DbSession,
    job_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DestinationDeliveryOut]:
    """List durable delivery receipts for one tenant-owned destination, newest first."""
    _owned_destination(db, tenant_id, destination_id)
    q = select(DestinationDelivery).where(
        DestinationDelivery.tenant_id == tenant_id,
        DestinationDelivery.destination_id == destination_id,
    )
    if job_id is not None:
        q = q.where(DestinationDelivery.job_id == job_id)
    rows = db.scalars(q.order_by(DestinationDelivery.created_at.desc()).limit(limit)).all()
    return [_delivery_out(r) for r in rows]
