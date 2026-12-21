"""Research slice (VS-12-005): general research sources, claim verification, and originality checks through REST."""

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import research_api, researched_scripts_api
from video_studio.gql.context import ArgumentError, Info, body, from_rest, rest


@strawberry.type
class ResearchSource:
    id: uuid.UUID
    source_id: str
    channel_profile_id: uuid.UUID | None
    kind: str
    url: str
    title: str
    content_sha256: str
    fetched_at: datetime
    published_at: str | None
    body_length: int
    created_at: datetime

    @classmethod
    def of(cls, out: "research_api.ResearchSourceOut") -> "ResearchSource":
        return from_rest(cls, out)


@strawberry.type
class ResearchSourceDetail:
    id: uuid.UUID
    source_id: str
    channel_profile_id: uuid.UUID | None
    kind: str
    url: str
    title: str
    body: str
    content_sha256: str
    fetched_at: datetime
    published_at: str | None
    body_length: int
    created_at: datetime

    @classmethod
    def of(cls, out: "research_api.ResearchSourceDetailOut") -> "ResearchSourceDetail":
        return from_rest(cls, out)


@strawberry.type
class ClaimSourceLink:
    claim_text: str
    source_id: str
    url: str
    excerpt: str
    content_sha256: str
    retrieved_at: str

    @classmethod
    def of(cls, out: "research_api.ClaimSourceLinkOut") -> "ClaimSourceLink":
        return from_rest(cls, out)


@strawberry.type
class RejectedClaim:
    claim_text: str
    source_id: str
    reason: str

    @classmethod
    def of(cls, out: "research_api.RejectedClaimOut") -> "RejectedClaim":
        return from_rest(cls, out)


@strawberry.type
class ClaimAudit:
    passed: bool
    verified_count: int
    rejected_count: int
    verified_links: list[ClaimSourceLink]
    rejected_claims: list[RejectedClaim]

    @classmethod
    def of(cls, out: "research_api.ClaimAuditOut") -> "ClaimAudit":
        return from_rest(
            cls,
            out,
            verified_links=[ClaimSourceLink.of(link) for link in out.verified_links],
            rejected_claims=[RejectedClaim.of(rej) for rej in out.rejected_claims],
        )


@strawberry.type
class OriginalityReport:
    passed: bool
    max_script_similarity: float
    max_title_similarity: float
    max_hook_similarity: float
    max_source_containment: float
    overlapping_claims: list[str]
    matched_video_ids: list[str]
    reasons: list[str]
    history_checked_count: int
    sources_checked_count: int

    @classmethod
    def of(cls, out: "research_api.OriginalityCheckOut") -> "OriginalityReport":
        return from_rest(cls, out)


@strawberry.type
class ResearchedScriptCitation:
    claim_id: str
    claim_text: str
    study: str | None
    author: str | None
    year: int | None
    effect: str | None
    evidence_level: str
    sources: JSON

    @classmethod
    def of(cls, out: "researched_scripts_api.CitationOut") -> "ResearchedScriptCitation":
        return from_rest(cls, out)


@strawberry.type
class RubricChapterAssessmentGql:
    chapter_id: str
    present: bool
    follows_outline_purpose: bool
    expects_named_effect_or_study: bool
    has_named_effect_or_study: bool
    named_effects_or_studies: list[str]
    attribution_complete: bool
    score: float
    note: str

    @classmethod
    def of(cls, out: "researched_scripts_api.RubricChapterAssessment") -> "RubricChapterAssessmentGql":
        return from_rest(cls, out)


@strawberry.type
class StructureRubric:
    passed: bool
    overall_score: float
    threshold: float
    dimensions: JSON
    chapters: list[RubricChapterAssessmentGql]
    problems: list[str]
    feedback: str
    judge_used: bool

    @classmethod
    def of(cls, out: "researched_scripts_api.StructureRubricOut") -> "StructureRubric":
        return from_rest(cls, out, chapters=[RubricChapterAssessmentGql.of(c) for c in out.chapters])


@strawberry.type
class ResearchedScriptRun:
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

    @classmethod
    def of(cls, out: "researched_scripts_api.ResearchedScriptRunOut") -> "ResearchedScriptRun":
        return from_rest(cls, out)


@strawberry.type
class ResearchedScriptRunDetail:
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
    outline: JSON | None
    fact_sheet: JSON
    script: JSON | None
    verification: JSON
    citations: list[ResearchedScriptCitation]
    rubric: StructureRubric | None

    @classmethod
    def of(cls, out: "researched_scripts_api.ResearchedScriptRunDetailOut") -> "ResearchedScriptRunDetail":
        return from_rest(
            cls,
            out,
            citations=[ResearchedScriptCitation.of(c) for c in out.citations],
            rubric=StructureRubric.of(out.rubric) if out.rubric is not None else None,
        )


_SOURCE_KINDS = ("web_page", "feed_entry")
_RUN_STATUSES = ("passed", "failed")
_RUN_DOMAINS = ("general", "medical")


@strawberry.type
class ResearchQuery:
    @strawberry.field
    def research_sources(
        self,
        info: Info,
        channel_id: uuid.UUID | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ResearchSource]:
        if not 1 <= limit <= 200:
            raise ArgumentError("limit must be between 1 and 200")
        if offset < 0:
            raise ArgumentError("offset must be >= 0")
        if kind is not None and kind not in _SOURCE_KINDS:
            raise ArgumentError(f"unknown source kind; choose one of {', '.join(_SOURCE_KINDS)}")
        outs = rest(
            research_api.list_research_sources,
            info.context.tenant_id,
            info.context.db,
            channel_id=channel_id,
            kind=kind,
            limit=limit,
            offset=offset,
        )
        return [ResearchSource.of(o) for o in outs]

    @strawberry.field
    def research_source(self, info: Info, source_ref: str) -> ResearchSourceDetail:
        out = rest(research_api.get_research_source, source_ref, info.context.tenant_id, info.context.db)
        return ResearchSourceDetail.of(out)

    @strawberry.field
    def researched_scripts(
        self,
        info: Info,
        status: str | None = None,
        domain: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ResearchedScriptRun]:
        if not 1 <= limit <= 200:
            raise ArgumentError("limit must be between 1 and 200")
        if offset < 0:
            raise ArgumentError("offset must be >= 0")
        if status is not None and status not in _RUN_STATUSES:
            raise ArgumentError(f"unknown status; choose one of {', '.join(_RUN_STATUSES)}")
        if domain is not None and domain not in _RUN_DOMAINS:
            raise ArgumentError(f"unknown domain; choose one of {', '.join(_RUN_DOMAINS)}")
        outs = rest(
            researched_scripts_api.list_researched_scripts,
            info.context.tenant_id,
            info.context.db,
            status_filter=status,
            domain=domain,
            limit=limit,
            offset=offset,
        )
        return [ResearchedScriptRun.of(o) for o in outs]

    @strawberry.field
    def researched_script(self, info: Info, run_id: uuid.UUID) -> ResearchedScriptRunDetail:
        out = rest(researched_scripts_api.get_researched_script, run_id, info.context.tenant_id, info.context.db)
        return ResearchedScriptRunDetail.of(out)


@strawberry.type
class ResearchMutation:
    @strawberry.mutation
    def delete_research_source(self, info: Info, source_ref: str) -> bool:
        rest(research_api.delete_research_source, source_ref, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def verify_research_claims(
        self,
        info: Info,
        claims: JSON,
        source_ids: list[str] | None = strawberry.UNSET,
        sources: JSON | None = strawberry.UNSET,
        strict: bool = False,
    ) -> ClaimAudit:
        req = body(
            research_api.ClaimVerifyIn,
            claims=claims,
            source_ids=source_ids,
            sources=sources,
            strict=strict,
        )
        out = rest(research_api.verify_research_claims, req, info.context.tenant_id, info.context.db)
        return ClaimAudit.of(out)

    @strawberry.mutation
    def check_research_originality(
        self,
        info: Info,
        title: str,
        script_body: str,
        hook: str = "",
        claims: list[str] | None = strawberry.UNSET,
        channel_id: uuid.UUID | None = strawberry.UNSET,
        history: JSON | None = strawberry.UNSET,
        source_ids: list[str] | None = strawberry.UNSET,
        sources: JSON | None = strawberry.UNSET,
        thresholds: JSON | None = strawberry.UNSET,
        strict: bool = False,
    ) -> OriginalityReport:
        req = body(
            research_api.OriginalityCheckIn,
            title=title,
            hook=hook,
            script_body=script_body,
            claims=claims,
            channel_id=channel_id,
            history=history,
            source_ids=source_ids,
            sources=sources,
            thresholds=thresholds,
            strict=strict,
        )
        out = rest(research_api.check_research_originality, req, info.context.tenant_id, info.context.db)
        return OriginalityReport.of(out)

    @strawberry.mutation
    def delete_researched_script(self, info: Info, run_id: uuid.UUID) -> bool:
        rest(researched_scripts_api.delete_researched_script, run_id, info.context.tenant_id, info.context.db)
        return True

    @strawberry.mutation
    def evaluate_researched_script_rubric(
        self,
        info: Info,
        run_id: uuid.UUID | None = strawberry.UNSET,
        topic: str | None = strawberry.UNSET,
        script: JSON | None = strawberry.UNSET,
        outline: JSON | None = strawberry.UNSET,
        format_profile: JSON | None = strawberry.UNSET,
        study_chapters: list[int] | None = strawberry.UNSET,
        fact_sheet: JSON | None = strawberry.UNSET,
        threshold: float = 7.0,
        use_judge: bool = False,
        strict: bool = False,
    ) -> StructureRubric:
        req = body(
            researched_scripts_api.ResearchedScriptRubricIn,
            run_id=run_id,
            topic=topic,
            script=script,
            outline=outline,
            format_profile=format_profile,
            study_chapters=study_chapters,
            fact_sheet=fact_sheet,
            threshold=threshold,
            use_judge=use_judge,
            strict=strict,
        )
        out = rest(
            researched_scripts_api.evaluate_researched_script_rubric,
            req,
            info.context.tenant_id,
            info.context.db,
        )
        return StructureRubric.of(out)


QUERY = ResearchQuery
MUTATION = ResearchMutation
