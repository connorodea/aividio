"""Service layer for Style-from-URL resumable staged jobs, review/edit, save-as-template, and rerun.

Coordinates DB persistence (`StyleFromUrlJob` + `Job`), tenant-scoped stage artifact caching,
strict 404 tenant isolation, draft-tier per-tenant daily quota enforcement (zero paid LLM calls),
and VS-08-008 custom template registration.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import shutil
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from video_studio import custom_presets, job_events, style_from_url, style_from_url_analyzer, style_from_url_synthesizer
from video_studio.config import Settings
from video_studio.db import Job, StyleFromUrlJob, Tenant, session_scope, utcnow
from video_studio.intel import profile as ref_profile
from video_studio.observability import audit
from video_studio.style_from_url import (
    STAGE_ORDER,
    FetchArtifact,
    FieldCitation,
    StageState,
    StoryboardSlot,
    StyleFromUrlError,
    StyleProgressEvent,
    StyleStage,
)
from video_studio.templates import TEMPLATES, Template
from video_studio.tenant_secrets import SecretError, open_, seal
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY

log = logging.getLogger(__name__)

KIND = "style_from_url"
DRAFT_TIER = "draft"


class StyleFromUrlNotFound(StyleFromUrlError):
    def __init__(self, message: str = "style-from-url job not found") -> None:
        super().__init__(message, status_code=404)


class StyleFromUrlConflict(StyleFromUrlError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=409)


class StyleFromUrlQuotaError(StyleFromUrlError):
    def __init__(self, message: str, *, retry_after_s: int) -> None:
        super().__init__(message, status_code=429, retryable=True)
        self.retry_after_s = retry_after_s


class StyleFromUrlCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(min_length=8, max_length=2048, repr=False)
    name: str | None = Field(default=None, min_length=1, max_length=64)
    render_sample: bool = Field(default=True, description="Render 10-15s placeholder sample MP4 during preview stage")


class StyleFromUrlUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, min_length=1, max_length=280)
    caption_style: dict[str, Any] | None = None
    motion_pattern: list[str] | None = Field(default=None, min_length=1, max_length=4)
    words_per_caption: int | None = Field(default=None, ge=2, le=6)
    tts_words_per_minute: int | None = Field(default=None, ge=130, le=200)
    tail_ms: int | None = Field(default=None, ge=300, le=1500)
    transition: str | None = None
    voice: str | None = Field(default=None, pattern=r"^[a-z][fm]_[a-z0-9]+$")
    effects: dict[str, Any] | None = None
    storyboard_skeleton: list[dict[str, Any]] | None = None


class StyleFromUrlSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1, max_length=96, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, min_length=1, max_length=280)
    overwrite: bool = False


class StyleFromUrlRerunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_stage: StyleStage = "fetch"
    render_sample: bool = True


def request_fingerprint(req: StyleFromUrlCreateRequest) -> str:
    return hashlib.sha256(req.model_dump_json().encode("utf-8")).hexdigest()


def daily_quota_for_plan(settings: Settings, plan: str) -> int:
    return {
        "free": settings.style_from_url_daily_quota_free,
        "pro": settings.style_from_url_daily_quota_pro,
        "business": settings.style_from_url_daily_quota_business,
    }.get(plan, settings.style_from_url_daily_quota_free)


def check_daily_quota(db: Session, settings: Settings, tenant_id: uuid.UUID) -> tuple[int, int]:
    """Enforce per-tenant daily Style-from-URL draft-tier analysis quota."""
    tenant = db.get(Tenant, tenant_id)
    plan = tenant.plan if tenant is not None else "free"
    limit = daily_quota_for_plan(settings, plan)
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = int(
        db.scalar(
            select(func.count())
            .select_from(StyleFromUrlJob)
            .where(StyleFromUrlJob.tenant_id == tenant_id, StyleFromUrlJob.created_at >= day_start)
        )
        or 0
    )
    if used >= limit:
        tomorrow = day_start + timedelta(days=1)
        retry_after = max(60, int((tomorrow - now).total_seconds()))
        raise StyleFromUrlQuotaError(
            f"Daily style-from-url analysis quota reached ({used}/{limit} for {plan} plan; resets at midnight UTC)",
            retry_after_s=retry_after,
        )
    return used, limit


def _initial_stages() -> dict[str, dict[str, Any]]:
    return {st: StageState(stage=st, status="pending").model_dump() for st in STAGE_ORDER}


def serialize_style_job(row: StyleFromUrlJob, *, include_report: bool = False) -> dict[str, Any]:
    preview = dict(row.preview_meta or {})
    has_png = bool(preview.get("preview_png_path") and Path(str(preview["preview_png_path"])).is_file())
    has_mp4 = bool(preview.get("sample_mp4_path") and Path(str(preview["sample_mp4_path"])).is_file())
    base = f"/v1/templates/from-url/{row.id}"
    out: dict[str, Any] = {
        "id": str(row.id),
        "job_id": str(row.job_id) if row.job_id else None,
        "source_url": row.source_url,
        "platform": row.platform,
        "requested_name": row.requested_name,
        "status": row.status,
        "completeness": row.completeness,
        "current_stage": row.current_stage,
        "progress": float(row.progress or 0.0),
        "fallback_reason": row.fallback_reason,
        "error": row.error,
        "tier": DRAFT_TIER,
        "paid_model_calls": int(row.paid_model_calls or 0),
        "provenance": REFERENCE_ANALYSIS_ONLY,
        "stages": row.stage_states or _initial_stages(),
        "events_count": len(row.events or []),
        "template_draft": row.template_draft,
        "storyboard_skeleton": row.storyboard_skeleton,
        "field_citations": row.field_citations,
        "unmeasured_defaults": (row.style_report or {}).get("unmeasured_defaults", []),
        "saved_template_id": row.saved_template_id,
        "preview_url": f"{base}/preview.png" if has_png else None,
        "sample_video_url": f"{base}/sample.mp4" if has_mp4 else None,
        "report_url": f"{base}/report",
        "events_url": f"{base}/events",
        "preview_sha256": preview.get("preview_png_sha256"),
        "sample_video_sha256": preview.get("sample_mp4_sha256"),
        "sample_verified": preview.get("sample_verified"),
        "media_expires_at": row.media_expires_at.isoformat() if row.media_expires_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }
    if include_report:
        out["style_report"] = row.style_report
        out["measured_profile"] = row.measured_profile
    return out


def _owned_style_job(
    db: Session, tenant_id: uuid.UUID, style_job_id: uuid.UUID, *, lock: bool = False
) -> StyleFromUrlJob:
    q = select(StyleFromUrlJob).where(StyleFromUrlJob.id == style_job_id, StyleFromUrlJob.tenant_id == tenant_id)
    row = db.scalar(q.with_for_update() if lock else q)
    if row is None:
        raise StyleFromUrlNotFound()
    return row


def create_style_job(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    req: StyleFromUrlCreateRequest,
    *,
    idempotency_key: str | None = None,
) -> tuple[StyleFromUrlJob, Job, bool]:
    """Create a queued StyleFromUrlJob + linked Job (or return idempotent replay)."""
    canonical_url, platform = style_from_url.validate_style_source_url(req.url, check_dns=False)
    fp = request_fingerprint(req)

    if idempotency_key:
        existing_job = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
        if existing_job is not None:
            if existing_job.kind != KIND or (existing_job.options or {}).get("_request_fingerprint") != fp:
                raise StyleFromUrlConflict("idempotency key reused with a different request")
            existing_style = db.scalar(
                select(StyleFromUrlJob).where(
                    StyleFromUrlJob.tenant_id == tenant_id, StyleFromUrlJob.job_id == existing_job.id
                )
            )
            if existing_style is not None:
                return existing_style, existing_job, True

    check_daily_quota(db, settings, tenant_id)

    try:
        sealed_url = seal(settings.signing_secret, tenant_id, canonical_url)
    except SecretError as exc:
        raise StyleFromUrlError("Style-from-url signing secret is not configured", status_code=503) from exc

    style_id = uuid.uuid4()
    job_id = uuid.uuid4()
    now = utcnow()
    init_event = StyleProgressEvent(
        seq=1,
        stage="pipeline",
        status="queued",
        progress=0.0,
        detail="Queued style-from-url job (fetch -> analyze -> synthesize -> preview)",
        timestamp=now.isoformat(),
    ).model_dump()

    job = Job(
        id=job_id,
        tenant_id=tenant_id,
        kind=KIND,
        topic=req.name or f"Style from {platform}",
        idempotency_key=idempotency_key,
        options={
            "_request_fingerprint": fp,
            "_style_job_id": str(style_id),
            "_sealed_url": sealed_url,
            "_requested_name": req.name,
            "_from_stage": "fetch",
            "_render_sample": req.render_sample,
        },
    )
    style_row = StyleFromUrlJob(
        id=style_id,
        tenant_id=tenant_id,
        job_id=job_id,
        source_url=style_from_url.redact_url_for_display(req.url),
        platform=platform,
        requested_name=req.name,
        status="queued",
        completeness="full",
        current_stage="fetch",
        progress=0.0,
        stage_states=_initial_stages(),
        events=[init_event],
        paid_model_calls=0,
        created_at=now,
        updated_at=now,
    )
    db.add(job)
    db.flush()
    db.add(style_row)
    return style_row, job, False


def list_style_jobs(db: Session, tenant_id: uuid.UUID, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(StyleFromUrlJob)
        .where(StyleFromUrlJob.tenant_id == tenant_id)
        .order_by(StyleFromUrlJob.created_at.desc(), StyleFromUrlJob.id.desc())
        .limit(max(1, min(100, limit)))
    )
    return [serialize_style_job(r) for r in rows]


def get_style_job(db: Session, tenant_id: uuid.UUID, style_job_id: uuid.UUID) -> dict[str, Any]:
    return serialize_style_job(_owned_style_job(db, tenant_id, style_job_id))


def get_style_report(db: Session, tenant_id: uuid.UUID, style_job_id: uuid.UUID) -> dict[str, Any]:
    row = _owned_style_job(db, tenant_id, style_job_id)
    if row.style_report is None:
        raise StyleFromUrlConflict(f"style report is not ready yet (status={row.status}, stage={row.current_stage})")
    return {
        "id": str(row.id),
        "status": row.status,
        "completeness": row.completeness,
        "fallback_reason": row.fallback_reason,
        "source_url": row.source_url,
        "platform": row.platform,
        "provenance": REFERENCE_ANALYSIS_ONLY,
        "tier": DRAFT_TIER,
        "paid_model_calls": int(row.paid_model_calls or 0),
        "saved_template_id": row.saved_template_id,
        "template_draft": row.template_draft,
        **row.style_report,
    }


def get_style_events(db: Session, tenant_id: uuid.UUID, style_job_id: uuid.UUID) -> dict[str, Any]:
    row = _owned_style_job(db, tenant_id, style_job_id)
    return {
        "id": str(row.id),
        "job_id": str(row.job_id) if row.job_id else None,
        "status": row.status,
        "current_stage": row.current_stage,
        "progress": float(row.progress or 0.0),
        "stages": row.stage_states or _initial_stages(),
        "events": list(row.events or []),
    }


def get_preview_path(
    db: Session, settings: Settings, tenant_id: uuid.UUID, style_job_id: uuid.UUID, *, kind: str
) -> Path:
    row = _owned_style_job(db, tenant_id, style_job_id)
    meta = row.preview_meta or {}
    key = "preview_png_path" if kind == "png" else "sample_mp4_path"
    raw = meta.get(key)
    if not raw:
        raise StyleFromUrlNotFound(f"style-from-url {kind} preview not found")
    path = Path(str(raw)).resolve()
    root = style_from_url.style_work_root(settings, tenant_id, style_job_id).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.is_symlink():
        raise StyleFromUrlNotFound(f"style-from-url {kind} preview not found")
    return path


def update_style_job(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    style_job_id: uuid.UUID,
    body: StyleFromUrlUpdateRequest,
) -> dict[str, Any]:
    """Review and edit any field on the synthesized template draft or storyboard skeleton."""
    row = _owned_style_job(db, tenant_id, style_job_id, lock=True)
    if row.template_draft is None:
        raise StyleFromUrlConflict("template draft is not ready to edit yet")

    updates = body.model_dump(mode="json", exclude_unset=True)
    if not updates:
        raise StyleFromUrlError("provide at least one field to update", status_code=422)

    draft = copy.deepcopy(row.template_draft)
    edited_fields: list[str] = []

    if "storyboard_skeleton" in updates:
        raw_slots = updates.pop("storyboard_skeleton")
        try:
            validated_slots = [StoryboardSlot.model_validate(s).model_dump() for s in raw_slots]
        except ValidationError as exc:
            raise StyleFromUrlError(f"invalid storyboard_skeleton: {exc}", status_code=422) from exc
        row.storyboard_skeleton = validated_slots
        if row.style_report is not None:
            rep = copy.deepcopy(row.style_report)
            rep["storyboard_skeleton"] = validated_slots
            row.style_report = rep

    for key, val in updates.items():
        if key == "caption_style" and isinstance(val, Mapping):
            draft["caption_style"] = {**(draft.get("caption_style") or {}), **dict(val)}
            for sub_k in val:
                edited_fields.append(f"caption_style.{sub_k}")
        else:
            draft[key] = copy.deepcopy(val)
            edited_fields.append(key)

    if draft.get("id") in TEMPLATES:
        raise StyleFromUrlError(f"template id {draft['id']!r} collides with a built-in template", status_code=422)

    try:
        validated = Template.model_validate(draft)
    except ValidationError as exc:
        raise StyleFromUrlError(f"invalid custom template draft: {exc}", status_code=422) from exc

    new_draft = validated.model_dump(mode="json")
    row.template_draft = new_draft
    if "name" in updates:
        row.requested_name = validated.name

    # Update field citations to reflect user overrides
    citations = [dict(c) for c in (row.field_citations or [])]
    by_field = {c["field"]: idx for idx, c in enumerate(citations) if isinstance(c, dict) and "field" in c}
    for field_name in edited_fields:
        val_now = (
            new_draft["caption_style"].get(field_name.split(".", 1)[1])
            if field_name.startswith("caption_style.")
            else new_draft.get(field_name)
        )
        cit = FieldCitation(
            field=field_name,
            value=val_now,
            source_metric="user_edit",
            measured_value=val_now,
            rule="user_override",
            is_default=False,
        ).model_dump()
        if field_name in by_field:
            citations[by_field[field_name]] = cit
        else:
            citations.append(cit)
    row.field_citations = citations
    if row.style_report is not None:
        rep = copy.deepcopy(row.style_report)
        rep["field_citations"] = citations
        rep["unmeasured_defaults"] = [c["field"] for c in citations if c.get("is_default")]
        row.style_report = rep

    # Regenerate deterministic preview PNG immediately
    work_root = style_from_url.style_work_root(settings, tenant_id, style_job_id)
    work_root.mkdir(parents=True, exist_ok=True)
    preview_png = work_root / "preview.png"
    _, png_sha = custom_presets.render_template_preview_frame(validated, preview_png)
    meta = dict(row.preview_meta or {})
    meta["preview_png_path"] = str(preview_png)
    meta["preview_png_sha256"] = png_sha
    row.preview_meta = meta
    row.updated_at = utcnow()
    db.flush()
    audit("style_from_url.updated", style_job_id=str(style_job_id), edited_fields=edited_fields)
    return serialize_style_job(row)


def save_as_custom_template(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    style_job_id: uuid.UUID,
    body: StyleFromUrlSaveRequest | None = None,
) -> dict[str, Any]:
    """Persist the reviewed/edited draft as a tenant-owned VS-08-008 custom template."""
    row = _owned_style_job(db, tenant_id, style_job_id, lock=True)
    if row.template_draft is None:
        raise StyleFromUrlConflict("template draft is not ready to save yet")

    draft = copy.deepcopy(row.template_draft)
    if body is not None:
        if body.id is not None:
            draft["id"] = body.id
        if body.name is not None:
            draft["name"] = body.name
        if body.description is not None:
            draft["description"] = body.description

    store = custom_presets.store_for_settings(settings)
    overwrite = bool(body.overwrite) if body is not None else False
    try:
        entry = store.create_custom_template(str(tenant_id), draft)
    except custom_presets.CustomTemplateConflictError as exc:
        if not overwrite:
            raise StyleFromUrlConflict(str(exc)) from exc
        update_fields = {k: v for k, v in draft.items() if k != "id"}
        entry = store.update_custom_template(str(tenant_id), str(draft["id"]), update_fields)
    except custom_presets.PresetValidationError as exc:
        raise StyleFromUrlError(str(exc), status_code=422) from exc

    row.saved_template_id = entry.id
    row.template_draft = entry.template.model_dump(mode="json")
    row.updated_at = utcnow()
    db.flush()
    audit("style_from_url.saved_template", style_job_id=str(style_job_id), template_id=entry.id)
    return {
        "style_job_id": str(row.id),
        "saved_template_id": entry.id,
        "template": custom_presets.template_catalog_entry_dict(entry, include_details=True),
    }


def rerun_style_job(
    db: Session,
    settings: Settings,
    tenant_id: uuid.UUID,
    style_job_id: uuid.UUID,
    req: StyleFromUrlRerunRequest,
) -> tuple[StyleFromUrlJob, Job]:
    """Re-run analysis from any resumable stage (`fetch|analyze|synthesize|preview`)."""
    row = _owned_style_job(db, tenant_id, style_job_id, lock=True)
    if row.status in {"queued", "running"}:
        raise StyleFromUrlConflict("style-from-url job is already running")

    check_daily_quota(db, settings, tenant_id)

    # Re-seal source URL for worker execution
    canonical_url, _ = style_from_url.validate_style_source_url(row.source_url, check_dns=False)
    try:
        sealed_url = seal(settings.signing_secret, tenant_id, canonical_url)
    except SecretError as exc:
        raise StyleFromUrlError("Style-from-url signing secret is not configured", status_code=503) from exc

    from_stage = req.from_stage
    work_root = style_from_url.style_work_root(settings, tenant_id, style_job_id)
    if from_stage == "fetch":
        # Full re-run clears cached synthesis/measurement artifacts
        for fname in ("fetch.json", "measured_profile.json", "synthesis.json"):
            (work_root / fname).unlink(missing_ok=True)
    elif from_stage == "analyze" and not (work_root / "fetch.json").is_file():
        from_stage = "fetch"
    elif from_stage == "synthesize" and not (work_root / "measured_profile.json").is_file():
        from_stage = "fetch"
    elif from_stage == "preview" and row.template_draft is None:
        from_stage = "synthesize" if (work_root / "measured_profile.json").is_file() else "fetch"

    new_job_id = uuid.uuid4()
    now = utcnow()
    stages = dict(row.stage_states or _initial_stages())
    start_idx = STAGE_ORDER.index(from_stage)
    for idx, st in enumerate(STAGE_ORDER):
        if idx >= start_idx:
            stages[st] = StageState(stage=st, status="pending").model_dump()

    events = list(row.events or [])
    events.append(
        StyleProgressEvent(
            seq=len(events) + 1,
            stage=from_stage,
            status="queued",
            progress=0.0,
            detail=f"Re-running style-from-url pipeline from stage '{from_stage}'",
            timestamp=now.isoformat(),
        ).model_dump()
    )

    job = Job(
        id=new_job_id,
        tenant_id=tenant_id,
        kind=KIND,
        topic=row.requested_name or f"Style rerun ({row.platform})",
        options={
            "_style_job_id": str(row.id),
            "_sealed_url": sealed_url,
            "_requested_name": row.requested_name,
            "_from_stage": from_stage,
            "_render_sample": req.render_sample,
        },
    )
    row.job_id = new_job_id
    row.status = "queued"
    row.current_stage = from_stage
    row.progress = 0.0
    row.error = None
    row.stage_states = stages
    row.events = events
    row.finished_at = None
    row.updated_at = now
    db.add(job)
    db.flush()
    return row, job


def delete_style_job(db: Session, settings: Settings, tenant_id: uuid.UUID, style_job_id: uuid.UUID) -> dict[str, Any]:
    row = _owned_style_job(db, tenant_id, style_job_id, lock=True)
    out = serialize_style_job(row)
    db.delete(row)
    db.flush()
    work_root = style_from_url.style_work_root(settings, tenant_id, style_job_id)
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    style_from_url.cleanup_scratch(
        style_from_url.style_scratch_dir(settings, tenant_id, style_job_id), reason="deleted"
    )
    audit("style_from_url.deleted", style_job_id=str(style_job_id))
    return out


# --- Resumable Staged Worker Execution -----------------------------------------------------------------------


def execute_style_job(
    job: Job,
    settings: Settings,
    *,
    stage_cb: Callable[[str, float, str], None] | None = None,
    checkpoint: Callable[[], None] = lambda: None,
    provider: ref_profile.ProfileMediaProvider | None = None,
    transcribe_fn: Callable[..., str | None] | None = None,
    metadata_fallback_fn: Callable[[str, Path, str | None], tuple[dict[str, Any], str | None, list[str]]] | None = None,
    sleep_fn: Callable[[float], None] = lambda _s: None,
) -> dict[str, Any]:
    """Execute a resumable Style-from-URL job across `fetch -> analyze -> synthesize -> preview`."""
    options = dict(job.options or {})
    style_job_id = uuid.UUID(str(options["_style_job_id"]))
    from_stage: StyleStage = options.get("_from_stage", "fetch")
    if from_stage not in STAGE_ORDER:
        from_stage = "fetch"
    render_sample = bool(options.get("_render_sample", True))
    requested_name = options.get("_requested_name")

    try:
        raw_url = open_(settings.signing_secret, job.tenant_id, options["_sealed_url"])
    except (KeyError, SecretError) as exc:
        raise StyleFromUrlError("The stored reference URL is unavailable or invalid", status_code=500) from exc

    work_root = style_from_url.style_work_root(settings, job.tenant_id, style_job_id)
    work_root.mkdir(parents=True, exist_ok=True)
    scratch_dir = style_from_url.style_scratch_dir(settings, job.tenant_id, style_job_id)

    def _record_event(
        stage_name: StyleStage | str,
        status_str: str,
        progress: float,
        detail: str,
        *,
        agent: str | None = None,
        stage_updates: dict[str, dict[str, Any]] | None = None,
        extra_row_updates: dict[str, Any] | None = None,
    ) -> None:
        now = utcnow()
        with session_scope() as db:
            row = db.scalar(
                select(StyleFromUrlJob)
                .where(StyleFromUrlJob.id == style_job_id, StyleFromUrlJob.tenant_id == job.tenant_id)
                .with_for_update()
            )
            if row is None:
                return
            events = list(row.events or [])
            events.append(
                StyleProgressEvent(
                    seq=len(events) + 1,
                    stage=stage_name,  # type: ignore[arg-type]
                    status=status_str,  # type: ignore[arg-type]
                    progress=max(0.0, min(1.0, float(progress))),
                    detail=detail[:240],
                    agent=agent,
                    timestamp=now.isoformat(),
                ).model_dump()
            )
            row.events = events
            row.status = "running" if status_str not in {"succeeded", "failed", "cancelled"} else status_str
            row.current_stage = stage_name if stage_name in STAGE_ORDER else row.current_stage
            row.progress = max(0.0, min(1.0, float(progress)))
            if stage_updates:
                merged = dict(row.stage_states or _initial_stages())
                merged.update(stage_updates)
                row.stage_states = merged
            if extra_row_updates:
                for k, v in extra_row_updates.items():
                    setattr(row, k, v)
            row.updated_at = now

        if stage_cb:
            stage_cb(str(stage_name), progress, detail)
        job_events.publish_job_event(
            job.id,
            "job.stage",
            status="running",
            stage=str(stage_name),
            progress=progress,
            detail=detail[:160],
        )

    start_idx = STAGE_ORDER.index(from_stage)
    fetch_cache = work_root / "fetch.json"
    measured_cache = work_root / "measured_profile.json"
    synthesis_cache = work_root / "synthesis.json"

    try:
        # ---- Stage 1: fetch ----
        fetch_artifact: FetchArtifact | None = None
        if start_idx > 0 and fetch_cache.is_file():
            fetch_artifact = FetchArtifact.model_validate_json(fetch_cache.read_bytes())
            # If resuming at analyze for a full profile whose video was already TTL-deleted, re-fetch
            if from_stage == "analyze" and fetch_artifact.completeness == "full":
                if not fetch_artifact.video_path or not Path(fetch_artifact.video_path).is_file():
                    fetch_artifact = None

        if fetch_artifact is not None:
            st = StageState(
                stage="fetch",
                status="succeeded",
                finished_at=utcnow().isoformat(),
                detail="Resumed from cached fetch artifact",
                resumed_from_cache=True,
            ).model_dump()
            _record_event("fetch", "running", 0.25, "Resumed fetch stage from cache", stage_updates={"fetch": st})
        else:
            st_start = utcnow().isoformat()
            _record_event(
                "fetch",
                "running",
                0.05,
                "Starting analysis-only fetch",
                stage_updates={
                    "fetch": StageState(
                        stage="fetch", status="running", started_at=st_start, detail="Fetching reference media"
                    ).model_dump()
                },
            )
            fetch_artifact = style_from_url.fetch_reference_media(
                url=raw_url,
                tenant_id=job.tenant_id,
                style_job_id=style_job_id,
                settings=settings,
                provider=provider,
                checkpoint=checkpoint,
                on_event=lambda msg, frac: _record_event("fetch", "running", frac, msg, agent="fetcher"),
                sleep_fn=sleep_fn,
                metadata_fallback_fn=metadata_fallback_fn,
                media_ttl_s=settings.style_from_url_media_ttl_s,
            )
            # Persist fetch metadata without keeping video_path after cleanup
            ref_profile.write_json(fetch_cache, fetch_artifact.model_dump(mode="json"))
            expires_dt = datetime.fromisoformat(fetch_artifact.expires_at)
            st_done = StageState(
                stage="fetch",
                status="succeeded",
                started_at=st_start,
                finished_at=utcnow().isoformat(),
                detail=f"Fetched ({fetch_artifact.completeness})"
                + (f": {fetch_artifact.fallback_reason}" if fetch_artifact.fallback_reason else ""),
            ).model_dump()
            _record_event(
                "fetch",
                "partial" if fetch_artifact.completeness == "partial" else "running",
                0.25,
                st_done["detail"] or "Fetch complete",
                stage_updates={"fetch": st_done},
                extra_row_updates={
                    "completeness": fetch_artifact.completeness,
                    "fallback_reason": fetch_artifact.fallback_reason,
                    "media_expires_at": expires_dt,
                },
            )

        # ---- Stage 2: analyze (parallel agents) ----
        measured_profile: dict[str, Any] | None = None
        if start_idx > 1 and measured_cache.is_file():
            measured_profile = json.loads(measured_cache.read_text(encoding="utf-8"))
            st = StageState(
                stage="analyze",
                status="succeeded",
                finished_at=utcnow().isoformat(),
                detail="Resumed from cached measured profile",
                resumed_from_cache=True,
            ).model_dump()
            _record_event("analyze", "running", 0.68, "Resumed analyze stage from cache", stage_updates={"analyze": st})
        else:
            st_start = utcnow().isoformat()
            _record_event(
                "analyze",
                "running",
                0.28,
                "Running parallel style analysis agents",
                stage_updates={
                    "analyze": StageState(
                        stage="analyze", status="running", started_at=st_start, detail="Parallel agents running"
                    ).model_dump()
                },
            )
            try:
                measured_profile = style_from_url_analyzer.run_parallel_analysis(
                    fetch_artifact,
                    settings,
                    checkpoint=checkpoint,
                    on_agent_progress=lambda ag, msg, frac: _record_event("analyze", "running", frac, msg, agent=ag),
                    transcribe_fn=transcribe_fn,
                )
            finally:
                # Immediately delete analysis-only downloaded video scratch so it can never be reused as footage
                style_from_url.cleanup_scratch(scratch_dir, reason="analysis_complete")
                # Clear scratch video_path in cached fetch.json too
                clean_fetch = fetch_artifact.model_copy(update={"video_path": None})
                ref_profile.write_json(fetch_cache, clean_fetch.model_dump(mode="json"))

            ref_profile.write_json(measured_cache, measured_profile)
            st_done = StageState(
                stage="analyze",
                status="succeeded",
                started_at=st_start,
                finished_at=utcnow().isoformat(),
                detail="All parallel analysis agents completed",
            ).model_dump()
            _record_event(
                "analyze",
                "running",
                0.70,
                "Parallel analysis complete; temporary media deleted",
                stage_updates={"analyze": st_done},
                extra_row_updates={"measured_profile": measured_profile},
            )

        # ---- Stage 3: synthesize ----
        template_draft: dict[str, Any] | None = None
        style_report_dict: dict[str, Any] | None = None
        if start_idx > 2 and synthesis_cache.is_file():
            cached_syn = json.loads(synthesis_cache.read_text(encoding="utf-8"))
            template_draft = cached_syn["template_draft"]
            style_report_dict = cached_syn["style_report"]
            st = StageState(
                stage="synthesize",
                status="succeeded",
                finished_at=utcnow().isoformat(),
                detail="Resumed from cached synthesis",
                resumed_from_cache=True,
            ).model_dump()
            _record_event(
                "synthesize", "running", 0.82, "Resumed synthesize stage from cache", stage_updates={"synthesize": st}
            )
        else:
            st_start = utcnow().isoformat()
            _record_event(
                "synthesize",
                "running",
                0.72,
                "Synthesizing custom template draft, storyboard skeleton, and style report",
                stage_updates={
                    "synthesize": StageState(
                        stage="synthesize",
                        status="running",
                        started_at=st_start,
                        detail="Mapping measurements to template",
                    ).model_dump()
                },
            )
            template_draft, report_obj = style_from_url_synthesizer.synthesize_template_and_report(
                measured_profile,
                requested_name=requested_name,
                style_job_id=style_job_id,
            )
            style_report_dict = report_obj.model_dump(mode="json")
            ref_profile.write_json(
                synthesis_cache,
                {"template_draft": template_draft, "style_report": style_report_dict},
            )
            n_defaults = len(report_obj.unmeasured_defaults)
            st_done = StageState(
                stage="synthesize",
                status="succeeded",
                started_at=st_start,
                finished_at=utcnow().isoformat(),
                detail=f"Synthesized template '{template_draft['id']}' ({n_defaults} defaults flagged)",
            ).model_dump()
            _record_event(
                "synthesize",
                "running",
                0.84,
                st_done["detail"] or "Synthesis complete",
                stage_updates={"synthesize": st_done},
                extra_row_updates={
                    "template_draft": template_draft,
                    "style_report": style_report_dict,
                    "storyboard_skeleton": style_report_dict["storyboard_skeleton"],
                    "field_citations": style_report_dict["field_citations"],
                },
            )

        # ---- Stage 4: preview ----
        st_start = utcnow().isoformat()
        _record_event(
            "preview",
            "running",
            0.86,
            "Rendering deterministic preview frame and placeholder sample video",
            stage_updates={
                "preview": StageState(
                    stage="preview", status="running", started_at=st_start, detail="Rendering preview"
                ).model_dump()
            },
        )
        preview_meta = style_from_url_synthesizer.render_style_preview(
            template_draft,
            measured_profile,
            (style_report_dict or {}).get("storyboard_skeleton") or [],
            work_root,
            render_sample_video=render_sample,
        )
        finished_now = utcnow()
        st_done = StageState(
            stage="preview",
            status="succeeded",
            started_at=st_start,
            finished_at=finished_now.isoformat(),
            detail="Preview PNG"
            + (" and 12s sample MP4 rendered" if preview_meta.get("sample_mp4_path") else " rendered"),
        ).model_dump()
        _record_event(
            "preview",
            "succeeded",
            1.0,
            "Style-from-URL complete; ready to review, edit, and save",
            stage_updates={"preview": st_done},
            extra_row_updates={
                "preview_meta": preview_meta,
                "finished_at": finished_now,
                "error": None,
            },
        )
        return {
            "kind": KIND,
            "style_job_id": str(style_job_id),
            "completeness": measured_profile.get("completeness", "full"),
            "template_draft_id": template_draft["id"],
            "saved_template_id": None,
            "preview_sha256": preview_meta.get("preview_png_sha256"),
            "sample_mp4_sha256": preview_meta.get("sample_mp4_sha256"),
            "provenance": REFERENCE_ANALYSIS_ONLY,
            "paid_model_calls": 0,
        }
    except Exception as exc:
        style_from_url.cleanup_scratch(scratch_dir, reason="failed")
        now = utcnow()
        with session_scope() as db:
            row = db.scalar(
                select(StyleFromUrlJob)
                .where(StyleFromUrlJob.id == style_job_id, StyleFromUrlJob.tenant_id == job.tenant_id)
                .with_for_update()
            )
            if row is not None:
                cur_st = row.current_stage or "fetch"
                stages = dict(row.stage_states or _initial_stages())
                if cur_st in STAGE_ORDER:
                    stages[cur_st] = StageState(
                        stage=cur_st,  # type: ignore[arg-type]
                        status="failed",
                        finished_at=now.isoformat(),
                        error=str(exc)[:300],
                    ).model_dump()
                events = list(row.events or [])
                events.append(
                    StyleProgressEvent(
                        seq=len(events) + 1,
                        stage=cur_st if cur_st in STAGE_ORDER else "pipeline",  # type: ignore[arg-type]
                        status="failed",
                        progress=float(row.progress or 0.0),
                        detail=str(exc)[:240],
                        timestamp=now.isoformat(),
                    ).model_dump()
                )
                row.status = "failed"
                row.error = str(exc)[:300]
                row.stage_states = stages
                row.events = events
                row.finished_at = now
                row.updated_at = now
        raise
