"""Quality scorecards over HTTP (VS-15-007, docs/CLI.md "scorecard").

GET  /v1/jobs/{job_id}/scorecard           the saved scorecard (404 until one is made)
POST /v1/jobs/{job_id}/scorecard           score a succeeded job against a reference profile (default: its template)
POST /v1/jobs/{job_id}/scorecard/verdict   a person's verdict: accepted, rejected or pending

A rejected verdict, or a scorecard that is not passing, closes the publish gate for that video.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import scorecard
from video_studio.api import DbSession, TenantId, _owned_job
from video_studio.config import get_settings
from video_studio.db import JobStatus
from video_studio.observability import audit

router = APIRouter()


class ScorecardRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Defaults to the job's template: its reference profile is the template's pace target.
    reference_profile_id: str | None = Field(default=None, min_length=1, max_length=64)


class ScorecardVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["accepted", "rejected", "pending"]
    note: str = Field(default="", max_length=500)


@router.get("/v1/jobs/{job_id}/scorecard")
def get_scorecard(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict:
    _owned_job(db, tenant_id, job_id)
    settings = get_settings()
    card = scorecard.load_scorecard(settings.data_dir, tenant_id, job_id)
    if card is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no scorecard for this job yet")
    return scorecard.with_publish_gate(settings.data_dir, tenant_id, job_id, card)


@router.post("/v1/jobs/{job_id}/scorecard")
def run_scorecard(job_id: uuid.UUID, body: ScorecardRun, tenant_id: TenantId, db: DbSession) -> dict:
    job = _owned_job(db, tenant_id, job_id)
    if job.status != JobStatus.SUCCEEDED:
        raise HTTPException(status.HTTP_409_CONFLICT, "only a succeeded job can be scored")
    try:
        card = scorecard.compute_for_job(
            get_settings().data_dir,
            tenant_id,
            job.id,
            reference_profile_id=body.reference_profile_id or job.template,
        )
    except scorecard.ScorecardError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    audit("scorecard.run", job_id=str(job.id), status=card["status"])
    return scorecard.with_publish_gate(get_settings().data_dir, tenant_id, job.id, card)


@router.post("/v1/jobs/{job_id}/scorecard/verdict")
def set_scorecard_verdict(job_id: uuid.UUID, body: ScorecardVerdict, tenant_id: TenantId, db: DbSession) -> dict:
    _owned_job(db, tenant_id, job_id)
    try:
        card = scorecard.set_verdict(get_settings().data_dir, tenant_id, job_id, body.verdict, body.note)
    except scorecard.ScorecardError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    audit("scorecard.verdict", job_id=str(job_id), verdict=body.verdict)
    return scorecard.with_publish_gate(get_settings().data_dir, tenant_id, job_id, card)
