"""Research slice (VS-12-005): general research sources, claim verification, and originality checks through REST."""

import uuid
from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from video_studio import research_api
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


_SOURCE_KINDS = ("web_page", "feed_entry")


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


QUERY = ResearchQuery
MUTATION = ResearchMutation
