"""Researched script mode over HTTP for general science/psychology and medical topics (VS-15-004).

POST   /v1/researched-scripts/generate         build a fact sheet, write, verify (1 rewrite max), and check rubric
POST   /v1/researched-scripts/rubric           evaluate a script against a reference outline and fact sheet by rubric
GET    /v1/researched-scripts                  list this tenant's researched script runs
GET    /v1/researched-scripts/{run_id}         inspect one researched script run (404 cross-tenant)
DELETE /v1/researched-scripts/{run_id}         delete a researched script run (404 cross-tenant)
POST   /v1/researched-scripts/{run_id}/render  queue a real video render job from a verified researched script
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings, get_settings
from video_studio.db import ResearchedScriptRun, ResearchSource
from video_studio.intel.format_profile import FormatProfile
from video_studio.llm_budget import spend_llm_call
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.research import (
    FactSheet,
    GuardrailBlocked,
    OutlineChapter,
    ReferenceOutline,
    Researcher,
    RubricChapterAssessment,
    StructureRubricResult,
    evaluate_structure_rubric,
    from_settings,
)
from video_studio.research.script import GroundedScript, build_citations, script_json
from video_studio.research.sources import EvidenceLevel, Source, source_from_general_doc
from video_studio.validation_errors import public_errors

router = APIRouter()

from video_studio.api import (  # noqa: E402
    DbSession,
    JobCreate,
    JobOut,
    TenantId,
    Visuals,
    create_job_with_options,
)
from video_studio.research_api import _doc_from_row  # noqa: E402

# Test hook: integration tests inject a recorded-reply Researcher without any live network or model calls.
_RESEARCHER_FACTORY: Callable[..., Researcher] | None = None


class InlineScholarlySourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    kind: Literal["openalex", "crossref", "pubmed", "web_page", "feed_entry"] = "openalex"
    subject: str = Field(default="", max_length=120)
    title: str = Field(min_length=1, max_length=400)
    authors: list[str] = Field(default_factory=list, max_length=20)
    year: int | None = Field(default=None, ge=1500, le=2100)
    url: str = Field(min_length=8, max_length=2048)
    excerpt: str = Field(min_length=1, max_length=4000)
    study: str = Field(default="", max_length=240)
    journal: str = Field(default="", max_length=240)
    doi: str = Field(default="", max_length=160)
    evidence_level: EvidenceLevel = "peer_reviewed"


class ResearchedScriptGenerateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=3, max_length=500)
    domain: Literal["general", "medical", "auto"] = "general"
    outline: ReferenceOutline | None = None
    format_profile: dict[str, Any] | None = None
    study_chapters: list[int] | None = Field(default=None, max_length=24)
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    inline_sources: list[InlineScholarlySourceIn] = Field(default_factory=list, max_length=30)
    fact_sheet: dict[str, Any] | None = None
    rubric_threshold: float = Field(default=7.0, ge=0.0, le=10.0, allow_inf_nan=False)
    min_coverage: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    run_rubric_judge: bool = True
    strict: bool = False

    @model_validator(mode="after")
    def _outline_choice(self) -> ResearchedScriptGenerateIn:
        if self.outline is not None and self.format_profile is not None:
            raise ValueError("pass either outline or format_profile, not both")
        return self


class ResearchedScriptRubricIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: uuid.UUID | None = None
    topic: str | None = Field(default=None, min_length=3, max_length=500)
    script: dict[str, Any] | None = None
    outline: ReferenceOutline | None = None
    format_profile: dict[str, Any] | None = None
    study_chapters: list[int] | None = Field(default=None, max_length=24)
    fact_sheet: dict[str, Any] | None = None
    threshold: float = Field(default=7.0, ge=0.0, le=10.0, allow_inf_nan=False)
    use_judge: bool = False
    strict: bool = False

    @model_validator(mode="after")
    def _inputs(self) -> ResearchedScriptRubricIn:
        if self.outline is not None and self.format_profile is not None:
            raise ValueError("pass either outline or format_profile, not both")
        if self.run_id is None:
            if self.script is None or self.fact_sheet is None:
                raise ValueError("provide either run_id or both script and fact_sheet")
            if self.outline is None and self.format_profile is None:
                raise ValueError("provide outline or format_profile")
        return self


class ResearchedScriptRenderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str = Field(default="bold", min_length=1, max_length=64)
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    visuals: Visuals = None
    caption_style: str | None = Field(default=None, min_length=1, max_length=64)
    channel_id: uuid.UUID | None = None
    preset_id: uuid.UUID | None = None
    brand_kit_id: uuid.UUID | None = None


class CitationOut(BaseModel):
    claim_id: str
    claim_text: str
    study: str | None = None
    author: str | None = None
    year: int | None = None
    effect: str | None = None
    evidence_level: str
    sources: list[dict[str, Any]] = Field(default_factory=list)


class StructureRubricOut(BaseModel):
    passed: bool
    overall_score: float
    threshold: float
    dimensions: dict[str, float]
    chapters: list[RubricChapterAssessment]
    problems: list[str]
    feedback: str
    judge_used: bool


class ResearchedScriptRunOut(BaseModel):
    id: uuid.UUID
    topic: str
    domain: str
    status: str
    title: str | None
    error: str | None
    claims_count: int
    sources_count: int
    rubric_score: float | None
    job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ResearchedScriptRunDetailOut(ResearchedScriptRunOut):
    outline: dict[str, Any] | None
    fact_sheet: dict[str, Any]
    script: dict[str, Any] | None
    verification: dict[str, Any]
    citations: list[CitationOut]
    rubric: StructureRubricOut | None


def _out(row: ResearchedScriptRun) -> ResearchedScriptRunOut:
    fs = row.fact_sheet or {}
    return ResearchedScriptRunOut(
        id=row.id,
        topic=row.topic,
        domain=row.domain,
        status=row.status,
        title=row.title,
        error=row.error,
        claims_count=len(fs.get("claims") or []),
        sources_count=len(fs.get("sources") or {}),
        rubric_score=row.rubric_score,
        job_id=row.job_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _detail_out(row: ResearchedScriptRun) -> ResearchedScriptRunDetailOut:
    base = _out(row)
    ver = row.verification or {}
    raw_citations = ver.get("citations") or []
    citations = [CitationOut.model_validate(c) for c in raw_citations]
    raw_rubric = ver.get("rubric")
    rubric = StructureRubricOut.model_validate(raw_rubric) if isinstance(raw_rubric, dict) else None
    return ResearchedScriptRunDetailOut(
        **base.model_dump(),
        outline=row.outline,
        fact_sheet=row.fact_sheet or {},
        script=row.script,
        verification=ver,
        citations=citations,
        rubric=rubric,
    )


def _owned_run(db: Session, tenant_id: uuid.UUID, run_id: uuid.UUID) -> ResearchedScriptRun:
    row = db.execute(
        select(ResearchedScriptRun).where(
            ResearchedScriptRun.tenant_id == tenant_id,
            ResearchedScriptRun.id == run_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "researched script run not found")
    return row


def _resolve_outline(
    outline: ReferenceOutline | None,
    format_profile: dict[str, Any] | None,
    study_chapters: list[int] | None,
    topic: str,
) -> ReferenceOutline | None:
    if outline is not None:
        return outline
    if format_profile is None:
        return None
    try:
        fp = FormatProfile.from_dict(format_profile)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid format_profile: {exc}") from exc
    return ReferenceOutline.from_format_profile(fp, title=topic, study_chapters=study_chapters)


def _load_extra_sources(
    db: Session,
    tenant_id: uuid.UUID,
    topic: str,
    source_ids: list[str],
    inline_sources: list[InlineScholarlySourceIn],
) -> list[Source]:
    out: list[Source] = []
    wanted = [sid.strip() for sid in source_ids if sid.strip()]
    if wanted:
        rows = (
            db.execute(
                select(ResearchSource).where(
                    ResearchSource.tenant_id == tenant_id,
                    ResearchSource.source_id.in_(sorted(set(wanted))),
                )
            )
            .scalars()
            .all()
        )
        by_sid = {r.source_id: r for r in rows}
        for sid in wanted:
            if sid not in by_sid:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "research source not found")
            out.append(source_from_general_doc(_doc_from_row(by_sid[sid]), topic))
    for item in inline_sources:
        out.append(
            Source(
                id=item.id,
                kind=item.kind,
                subject=item.subject or topic[:80],
                title=item.title,
                year=item.year,
                url=item.url,
                evidence_level=item.evidence_level,
                level_basis="caller_source",
                excerpt=item.excerpt,
                authors=list(item.authors),
                study=item.study or item.title,
                journal=item.journal,
                doi=item.doi,
            )
        )
    return out


def _build_researcher(
    settings: Settings,
    tenant_id: uuid.UUID,
    domain: Literal["general", "medical", "auto"],
) -> Researcher:
    if _RESEARCHER_FACTORY is not None:
        return _RESEARCHER_FACTORY(settings=settings, tenant_id=tenant_id, domain=domain)
    researcher = from_settings(settings, tenant_id=tenant_id, force_mode="on", domain=domain)
    if researcher is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "researched script mode requires VS_OPENROUTER_API_KEY",
        )
    return researcher


@router.post(
    "/v1/researched-scripts/generate",
    status_code=status.HTTP_201_CREATED,
    response_model=ResearchedScriptRunDetailOut,
)
def generate_researched_script(
    body: ResearchedScriptGenerateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> ResearchedScriptRunDetailOut:
    """Build (or reuse) a fact sheet, write a cited script, verify claims (at most one rewrite), and evaluate rubric."""
    outline = _resolve_outline(body.outline, body.format_profile, body.study_chapters, body.topic)
    extra_sources = _load_extra_sources(db, tenant_id, body.topic, body.source_ids, body.inline_sources)

    provided_sheet: FactSheet | None = None
    if body.fact_sheet is not None:
        try:
            provided_sheet = FactSheet.model_validate(body.fact_sheet)
        except ValidationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
            ) from exc

    settings = get_settings()
    spend_llm_call(db, tenant_id, "research")
    db.commit()  # release DB transaction before external research / LLM calls

    try:
        researcher = _build_researcher(settings, tenant_id, body.domain)
    except ProviderError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    budget = researcher.budget(provided_sheet.usage if provided_sheet is not None else None)
    try:
        if provided_sheet is not None:
            sheet = provided_sheet
        else:
            decision = researcher.decide(body.topic, budget, domain=body.domain)
            if not decision.active or decision.entities is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, decision.reason)
            sheet = researcher.fact_sheet(
                body.topic,
                decision.entities,
                budget,
                domain=body.domain,
                extra_sources=extra_sources,
            )
    except ProviderError as exc:
        code = status.HTTP_502_BAD_GATEWAY if exc.retryable else status.HTTP_422_UNPROCESSABLE_CONTENT
        raise HTTPException(code, str(exc)) from exc

    run_status = "passed"
    title: str | None = None
    error_msg: str | None = None
    script_dump: dict[str, Any] | None = None
    verification_dump: dict[str, Any]
    rubric_score: float | None = None

    try:
        if body.min_coverage is not None:
            from dataclasses import replace

            researcher = Researcher(
                replace(researcher.config, min_coverage=body.min_coverage),
                researcher.chat,
                researcher.http,
                ledger=researcher.ledger,
            )
        result = researcher.script(
            body.topic,
            sheet,
            budget,
            outline=outline,
            rubric_threshold=body.rubric_threshold,
            run_rubric_judge=body.run_rubric_judge,
        )
        title = result.script.title
        script_dump = result.script.model_dump(mode="json")
        verification_dump = {**result.report, "usage": budget.report()}
        if isinstance(result.report.get("rubric"), dict):
            rubric_score = float(result.report["rubric"]["overall_score"])
    except GuardrailBlocked as exc:
        run_status = "failed"
        error_msg = str(exc)
        verification_dump = {**exc.report, "usage": budget.report()}
        if isinstance(exc.report.get("rubric"), dict):
            rubric_score = float(exc.report["rubric"]["overall_score"])
    except ProviderError as exc:
        code = status.HTTP_502_BAD_GATEWAY if exc.retryable else status.HTTP_422_UNPROCESSABLE_CONTENT
        raise HTTPException(code, str(exc)) from exc

    row = ResearchedScriptRun(
        tenant_id=tenant_id,
        topic=body.topic,
        domain=sheet.domain,
        status=run_status,
        title=title,
        error=error_msg,
        outline=outline.model_dump(mode="json") if outline is not None else None,
        fact_sheet=sheet.model_dump(mode="json"),
        script=script_dump,
        verification=verification_dump,
        rubric_score=rubric_score,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    audit(
        "researched_script.generated",
        run_id=str(row.id),
        domain=row.domain,
        status=row.status,
        claims=len(sheet.claims),
        sources=len(sheet.sources),
    )
    if body.strict and row.status != "passed":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            row.error or "researched script failed verification after one rewrite",
        )
    return _detail_out(row)


@router.post("/v1/researched-scripts/rubric", response_model=StructureRubricOut)
def evaluate_researched_script_rubric(
    body: ResearchedScriptRubricIn,
    tenant_id: TenantId,
    db: DbSession,
) -> StructureRubricOut:
    """Evaluate a researched script against a reference outline and fact sheet using the structure rubric."""
    topic = body.topic or ""
    outline = _resolve_outline(body.outline, body.format_profile, body.study_chapters, topic or "Researched video")
    raw_script = body.script
    raw_sheet = body.fact_sheet

    if body.run_id is not None:
        row = _owned_run(db, tenant_id, body.run_id)
        topic = topic or row.topic
        if raw_script is None:
            if row.script is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "researched script run has no final script")
            raw_script = row.script
        if raw_sheet is None:
            raw_sheet = row.fact_sheet
        if outline is None:
            if row.outline is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "researched script run has no saved outline; pass outline or format_profile",
                )
            outline = ReferenceOutline.model_validate(row.outline)

    assert outline is not None and raw_script is not None and raw_sheet is not None
    try:
        grounded = GroundedScript.model_validate(raw_script)
        sheet = FactSheet.model_validate(raw_sheet)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
        ) from exc

    chat = None
    model = None
    budget = None
    if body.use_judge:
        settings = get_settings()
        spend_llm_call(db, tenant_id, "research")
        db.commit()
        try:
            researcher = _build_researcher(settings, tenant_id, sheet.domain)
        except ProviderError as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        chat = researcher.chat
        model = researcher.config.models["verify"]
        budget = researcher.budget()

    result: StructureRubricResult = evaluate_structure_rubric(
        topic or sheet.topic,
        grounded,
        outline,
        sheet,
        chat=chat,
        model=model,
        budget=budget,
        threshold=body.threshold,
    )
    out = StructureRubricOut.model_validate(result.model_dump(mode="json"))
    audit("researched_script.rubric_evaluated", passed=out.passed, score=out.overall_score, judge=out.judge_used)
    if body.strict and not out.passed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "; ".join(out.problems[:5]) or "structure rubric failed",
        )
    return out


@router.get("/v1/researched-scripts", response_model=list[ResearchedScriptRunOut])
def list_researched_scripts(
    tenant_id: TenantId,
    db: DbSession,
    status_filter: Literal["passed", "failed"] | None = Query(default=None, alias="status"),
    domain: Literal["general", "medical"] | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[ResearchedScriptRunOut]:
    stmt = select(ResearchedScriptRun).where(ResearchedScriptRun.tenant_id == tenant_id)
    if status_filter is not None:
        stmt = stmt.where(ResearchedScriptRun.status == status_filter)
    if domain is not None:
        stmt = stmt.where(ResearchedScriptRun.domain == domain)
    rows = db.execute(stmt.order_by(ResearchedScriptRun.created_at.desc()).offset(offset).limit(limit)).scalars().all()
    return [_out(r) for r in rows]


@router.get("/v1/researched-scripts/{run_id}", response_model=ResearchedScriptRunDetailOut)
def get_researched_script(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> ResearchedScriptRunDetailOut:
    row = _owned_run(db, tenant_id, run_id)
    return _detail_out(row)


@router.delete("/v1/researched-scripts/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_researched_script(run_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> Response:
    row = _owned_run(db, tenant_id, run_id)
    rid = str(row.id)
    db.delete(row)
    db.commit()
    audit("researched_script.deleted", run_id=rid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/v1/researched-scripts/{run_id}/render",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobOut,
)
def render_researched_script(
    run_id: uuid.UUID,
    body: ResearchedScriptRenderIn,
    tenant_id: TenantId,
    db: DbSession,
) -> JobOut:
    """Queue a real video render job from a verified researched script run (refuses failed runs)."""
    row = _owned_run(db, tenant_id, run_id)
    if row.status != "passed" or not row.script:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            row.error or "cannot render a researched script that did not pass verification",
        )
    sheet = FactSheet.model_validate(row.fact_sheet)
    grounded = GroundedScript.model_validate(row.script)
    script_payload = script_json(grounded, "researched", sheet=sheet)
    if not (row.verification or {}).get("citations"):
        ver_payload = {**(row.verification or {}), "citations": build_citations(grounded, sheet)}
    else:
        ver_payload = dict(row.verification or {})

    try:
        job_req = JobCreate(
            topic=row.topic,
            template=body.template,
            voice=body.voice,
            speed=body.speed,
            visuals=body.visuals,
            caption_style=body.caption_style,
            channel_id=body.channel_id,
            preset_id=body.preset_id,
            brand_kit_id=body.brand_kit_id,
        )
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            public_errors(exc.errors(include_url=False, include_context=False, include_input=False)),
        ) from exc

    run_bundle = {
        "run_id": str(row.id),
        "domain": sheet.domain,
        "fact_sheet": row.fact_sheet,
        "verification": ver_payload,
        "script_payload": script_payload,
    }
    out = create_job_with_options(
        job_req,
        tenant_id,
        db,
        f"researched-script:{row.id}",
        extra_options={"researched_script_run": run_bundle},
    )
    row.job_id = out.id
    db.commit()
    audit("researched_script.rendered", run_id=str(row.id), job_id=str(out.id))
    return out


__all__ = [
    "CitationOut",
    "InlineScholarlySourceIn",
    "OutlineChapter",
    "ReferenceOutline",
    "ResearchedScriptGenerateIn",
    "ResearchedScriptRenderIn",
    "ResearchedScriptRubricIn",
    "ResearchedScriptRunDetailOut",
    "ResearchedScriptRunOut",
    "StructureRubricOut",
    "router",
]
