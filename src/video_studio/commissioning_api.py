"""Commissioning HTTP surface (UPS-691 slice 1), mounted at /v1/commissioning.

  POST /v1/commissioning/runs                                       start a run on a channel profile (synthetic fixture)
  GET  /v1/commissioning/commissions                                this tenant's commissions (?run_id, ?status)
  GET  /v1/commissioning/commissions/{commission_id}                one commission with revisions, decisions, brief
  POST /v1/commissioning/commissions/{commission_id}/decisions      approve | revise | reject | defer, bound to a hash
  POST /v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit   draft -> ready_for_review
  GET  /v1/commissioning/commissions/{commission_id}/brief          the approved production brief
  POST /v1/commissioning/commissions/{commission_id}/dispatch       idempotent handoff (needs Idempotency-Key)
  GET  /v1/commissioning/receipts/{receipt_id}                      a dispatch receipt

Tenant comes from the API key only. Approval never authorizes publication: there is no publish route here.
"""

import uuid
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio.api import DbSession, TenantId
from video_studio.commissioning.producers import AdapterRejected
from video_studio.commissioning.service import CommissioningService, Conflict, Invalid, NotFound, ProducerUnavailable

router = APIRouter()

HASH = r"^[0-9a-f]{64}$"
Fixture = Literal["synthetic-sufficient", "synthetic-insufficient"]


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_profile_id: uuid.UUID
    fixture_id: Fixture
    requested_count: int = Field(default=5, ge=1, le=5)


class ChangesIn(BaseModel):
    """The only fields a reviewer may change. Anything else is a 422."""

    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=200)
    hook: str | None = Field(default=None, min_length=1, max_length=400)
    angle: str | None = Field(default=None, min_length=1, max_length=400)
    outline: list[str] | None = Field(default=None, min_length=1, max_length=12)
    visual_plan: list[str] | None = Field(default=None, min_length=1, max_length=12)
    production_mode: Literal["filmfusion", "animation"] | None = None
    target_length_seconds: int | None = Field(default=None, ge=60, le=3600)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "revise", "reject", "defer"]
    revision: int = Field(ge=1)
    content_hash: str = Field(pattern=HASH)
    notes: str = Field(default="", max_length=2000)
    changes: ChangesIn | None = None


class DispatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    producer: Literal["dry_run", "filmfusion_draft", "filmfusion_job", "animation_studio"]
    brief_hash: str = Field(pattern=HASH)


def _actor(request: Request, _tenant_id: TenantId) -> str:
    key_id = getattr(request.state, "api_key_id", None)
    return f"api_key:{key_id}" if key_id else "api_key"


Actor = Annotated[str, Depends(_actor)]


def _service(db: DbSession, actor: str) -> CommissioningService:
    return CommissioningService(db, actor=actor)


@contextmanager
def _errors():
    """Translate service errors into the API's HTTP statuses. Every body is {"detail": ...}."""
    try:
        yield
    except NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (Invalid, ProducerUnavailable, AdapterRejected) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("/v1/commissioning/runs", status_code=status.HTTP_201_CREATED, tags=["commissioning"])
def start_run(body: RunIn, tenant_id: TenantId, db: DbSession, actor: Actor) -> dict:
    with _errors():
        return _service(db, actor).start_run(
            tenant_id,
            channel_profile_id=body.channel_profile_id,
            fixture_id=body.fixture_id,
            requested_count=body.requested_count,
        )


@router.get("/v1/commissioning/commissions", tags=["commissioning"])
def list_commissions(
    tenant_id: TenantId,
    db: DbSession,
    actor: Actor,
    run_id: uuid.UUID | None = None,
    status_filter: Annotated[str | None, Query(alias="status", max_length=24)] = None,
) -> list[dict]:
    with _errors():
        return _service(db, actor).list_commissions(tenant_id, run_id=run_id, status=status_filter)


@router.get("/v1/commissioning/commissions/{commission_id}", tags=["commissioning"])
def get_commission(commission_id: uuid.UUID, tenant_id: TenantId, db: DbSession, actor: Actor) -> dict:
    with _errors():
        return _service(db, actor).get_commission(tenant_id, commission_id)


@router.post(
    "/v1/commissioning/commissions/{commission_id}/decisions",
    status_code=status.HTTP_201_CREATED,
    tags=["commissioning"],
)
def decide(
    commission_id: uuid.UUID, body: DecisionIn, response: Response, tenant_id: TenantId, db: DbSession, actor: Actor
) -> dict:
    changes = body.changes.model_dump(exclude_none=True) if body.changes is not None else None
    with _errors():
        view, created = _service(db, actor).decide(
            tenant_id,
            commission_id,
            decision=body.decision,
            revision=body.revision,
            content_hash_=body.content_hash,
            notes=body.notes,
            changes=changes or None,
        )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return {**view, "idempotent": not created}


@router.post(
    "/v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit",
    tags=["commissioning"],
)
def submit_revision(commission_id: uuid.UUID, revision: int, tenant_id: TenantId, db: DbSession, actor: Actor) -> dict:
    with _errors():
        return _service(db, actor).submit_revision(tenant_id, commission_id, revision)


@router.get("/v1/commissioning/commissions/{commission_id}/brief", tags=["commissioning"])
def get_brief(commission_id: uuid.UUID, tenant_id: TenantId, db: DbSession, actor: Actor) -> dict:
    with _errors():
        return _service(db, actor).get_brief(tenant_id, commission_id)


@router.post(
    "/v1/commissioning/commissions/{commission_id}/dispatch",
    status_code=status.HTTP_201_CREATED,
    tags=["commissioning"],
)
def dispatch(
    commission_id: uuid.UUID,
    body: DispatchIn,
    response: Response,
    tenant_id: TenantId,
    db: DbSession,
    actor: Actor,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
) -> dict:
    with _errors():
        view, created = _service(db, actor).dispatch(
            tenant_id,
            commission_id,
            producer=body.producer,
            brief_hash=body.brief_hash,
            idempotency_key=idempotency_key,
        )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return {**view, "replayed": not created}


@router.get("/v1/commissioning/receipts/{receipt_id}", tags=["commissioning"])
def get_receipt(receipt_id: uuid.UUID, tenant_id: TenantId, db: DbSession, actor: Actor) -> dict:
    with _errors():
        return _service(db, actor).get_receipt(tenant_id, receipt_id)
