"""General research sources, claim-to-source verification, and originality checks over HTTP (VS-12-005).

POST   /v1/research/sources/fetch        fetch an approved web page or RSS/Atom feed (SSRF/size/redirect/timeout limits)
GET    /v1/research/sources              list this tenant's fetched research sources
GET    /v1/research/sources/{source_ref} fetch one stored research source (by UUID or source_id)
DELETE /v1/research/sources/{source_ref} delete a stored research source
POST   /v1/research/claims/verify        verify claim-to-source links with excerpts, checksums, and retrieval time
POST   /v1/research/originality/check    detect repetition vs channel history and verbatim source copying
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import channels
from video_studio.api import DbSession, TenantId
from video_studio.db import Job, ResearchSource, utcnow
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.research.general import (
    AddressResolver,
    ApprovedFeedAdapter,
    ApprovedWebPageAdapter,
    ClaimInput,
    ResearchSecurityError,
    SourceDocument,
    SourceFetchPolicy,
    allowed_domains_from_urls,
    compute_content_sha256,
    normalize_whitespace,
    verify_claim_links,
)
from video_studio.research.originality import (
    ChannelHistoryEntry,
    OriginalityThresholds,
    check_originality,
    history_entries_from_jobs,
)

router = APIRouter()

# Test hooks: integration tests can inject a MockTransport and deterministic resolver without live network calls.
_HTTP_TRANSPORT: httpx.BaseTransport | None = None
_DNS_RESOLVER: AddressResolver | None = None


class ResearchSourceFetchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=8, max_length=2048)
    kind: Literal["web_page", "feed"] = "web_page"
    allowed_domains: list[str] = Field(default_factory=list, max_length=50)
    channel_id: uuid.UUID | None = None
    source_id: str | None = Field(default=None, min_length=1, max_length=128)
    max_bytes: int = Field(default=2_000_000, ge=1024, le=10_000_000)
    max_redirects: int = Field(default=3, ge=0, le=5)
    timeout_s: float = Field(default=15.0, gt=0.0, le=60.0, allow_inf_nan=False)
    max_entries: int = Field(default=25, ge=1, le=100)


class ResearchSourceOut(BaseModel):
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


class ResearchSourceDetailOut(ResearchSourceOut):
    body: str


class ResearchFetchOut(BaseModel):
    kind: Literal["web_page", "feed"]
    count: int
    sources: list[ResearchSourceOut]


class InlineSourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=8, max_length=2048)
    title: str = Field(min_length=1, max_length=500)
    body: str = Field(min_length=1, max_length=500_000)
    content_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    fetched_at: str | None = Field(default=None, max_length=64)
    published_at: str | None = Field(default=None, max_length=64)
    kind: Literal["web_page", "feed_entry"] = "web_page"


class ClaimInputIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_text: str = Field(max_length=2000)
    source_id: str = Field(default="", max_length=128)
    excerpt: str = Field(default="", max_length=4000)
    content_sha256: str | None = Field(default=None, max_length=64)


class ClaimVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claims: list[ClaimInputIn] = Field(min_length=1, max_length=200)
    source_ids: list[str] = Field(default_factory=list, max_length=100)
    sources: list[InlineSourceIn] = Field(default_factory=list, max_length=50)
    strict: bool = False


class ClaimSourceLinkOut(BaseModel):
    claim_text: str
    source_id: str
    url: str
    excerpt: str
    content_sha256: str
    retrieved_at: str


class RejectedClaimOut(BaseModel):
    claim_text: str
    source_id: str
    reason: str


class ClaimAuditOut(BaseModel):
    passed: bool
    verified_count: int
    rejected_count: int
    verified_links: list[ClaimSourceLinkOut]
    rejected_claims: list[RejectedClaimOut]


class ChannelHistoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=500)
    hook: str = Field(default="", max_length=1000)
    script_body: str = Field(min_length=1, max_length=50_000)
    claims: list[str] = Field(default_factory=list, max_length=200)
    published_at: str | None = Field(default=None, max_length=64)


class OriginalityThresholdsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_script_similarity: float = Field(default=0.35, ge=0.0, le=1.0, allow_inf_nan=False)
    max_title_similarity: float = Field(default=0.65, ge=0.0, le=1.0, allow_inf_nan=False)
    max_hook_similarity: float = Field(default=0.60, ge=0.0, le=1.0, allow_inf_nan=False)
    max_claim_overlap_ratio: float = Field(default=0.50, ge=0.0, le=1.0, allow_inf_nan=False)
    max_source_containment: float = Field(default=0.55, ge=0.0, le=1.0, allow_inf_nan=False)
    shingle_size: int = Field(default=4, ge=1, le=12)


class OriginalityCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=500)
    hook: str = Field(default="", max_length=1000)
    script_body: str = Field(min_length=1, max_length=50_000)
    claims: list[str] = Field(default_factory=list, max_length=200)
    channel_id: uuid.UUID | None = None
    history_limit: int = Field(default=100, ge=1, le=500)
    history: list[ChannelHistoryIn] = Field(default_factory=list, max_length=200)
    source_ids: list[str] = Field(default_factory=list, max_length=100)
    sources: list[InlineSourceIn] = Field(default_factory=list, max_length=50)
    thresholds: OriginalityThresholdsIn | None = None
    strict: bool = False


class OriginalityCheckOut(BaseModel):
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


def _parse_iso(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _format_iso(dt: datetime) -> str:
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return aware.isoformat().replace("+00:00", "Z")


def _out(row: ResearchSource) -> ResearchSourceOut:
    return ResearchSourceOut(
        id=row.id,
        source_id=row.source_id,
        channel_profile_id=row.channel_profile_id,
        kind=row.kind,
        url=row.url,
        title=row.title,
        content_sha256=row.content_sha256,
        fetched_at=row.fetched_at,
        published_at=row.published_at,
        body_length=len(row.body),
        created_at=row.created_at,
    )


def _detail_out(row: ResearchSource) -> ResearchSourceDetailOut:
    return ResearchSourceDetailOut(
        id=row.id,
        source_id=row.source_id,
        channel_profile_id=row.channel_profile_id,
        kind=row.kind,
        url=row.url,
        title=row.title,
        content_sha256=row.content_sha256,
        fetched_at=row.fetched_at,
        published_at=row.published_at,
        body_length=len(row.body),
        created_at=row.created_at,
        body=row.body,
    )


def _doc_from_row(row: ResearchSource) -> SourceDocument:
    kind: Literal["web_page", "feed_entry"] = "feed_entry" if row.kind == "feed_entry" else "web_page"
    return SourceDocument(
        source_id=row.source_id,
        url=row.url,
        title=row.title,
        body=row.body,
        content_sha256=row.content_sha256,
        fetched_at=_format_iso(row.fetched_at),
        published_at=row.published_at,
        kind=kind,
    )


def _doc_from_inline(item: InlineSourceIn) -> SourceDocument:
    body_norm = normalize_whitespace(item.body)
    sha = item.content_sha256 or compute_content_sha256(body_norm)
    fetched = item.fetched_at or _format_iso(utcnow())
    return SourceDocument(
        source_id=item.source_id,
        url=item.url,
        title=item.title,
        body=body_norm,
        content_sha256=sha,
        fetched_at=fetched,
        published_at=item.published_at,
        kind=item.kind,
    )


def _lookup_owned_source(db: Session, tenant_id: uuid.UUID, source_ref: str) -> ResearchSource:
    row: ResearchSource | None = None
    try:
        parsed_id = uuid.UUID(source_ref)
    except ValueError:
        parsed_id = None
    if parsed_id is not None:
        row = db.execute(
            select(ResearchSource).where(ResearchSource.tenant_id == tenant_id, ResearchSource.id == parsed_id)
        ).scalar_one_or_none()
    if row is None:
        row = db.execute(
            select(ResearchSource).where(ResearchSource.tenant_id == tenant_id, ResearchSource.source_id == source_ref)
        ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "research source not found")
    return row


def _upsert_source(
    db: Session,
    tenant_id: uuid.UUID,
    channel_profile_id: uuid.UUID | None,
    doc: SourceDocument,
) -> ResearchSource:
    existing = db.execute(
        select(ResearchSource).where(
            ResearchSource.tenant_id == tenant_id,
            ResearchSource.source_id == doc.source_id,
        )
    ).scalar_one_or_none()
    fetched_dt = _parse_iso(doc.fetched_at)
    if existing is not None:
        existing.channel_profile_id = channel_profile_id
        existing.kind = doc.kind
        existing.url = doc.url
        existing.title = doc.title
        existing.body = doc.body
        existing.content_sha256 = doc.content_sha256
        existing.fetched_at = fetched_dt
        existing.published_at = doc.published_at
        return existing
    row = ResearchSource(
        tenant_id=tenant_id,
        channel_profile_id=channel_profile_id,
        source_id=doc.source_id,
        kind=doc.kind,
        url=doc.url,
        title=doc.title,
        body=doc.body,
        content_sha256=doc.content_sha256,
        fetched_at=fetched_dt,
        published_at=doc.published_at,
    )
    db.add(row)
    return row


@router.post("/v1/research/sources/fetch", status_code=status.HTTP_201_CREATED, response_model=ResearchFetchOut)
def fetch_research_sources(body: ResearchSourceFetchIn, tenant_id: TenantId, db: DbSession) -> ResearchFetchOut:
    domains: list[str] = [d.strip() for d in body.allowed_domains if d.strip()]
    channel_profile_id: uuid.UUID | None = None
    if body.channel_id is not None:
        profile = channels.owned(db, tenant_id, body.channel_id)
        if profile is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
        channel_profile_id = profile.id
        cfg = channels.current_version(db, profile).config or {}
        channel_urls = cfg.get("research_sources") or []
        for dom in allowed_domains_from_urls(channel_urls):
            if dom not in domains:
                domains.append(dom)

    if not domains:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "at least one approved domain is required (provide allowed_domains or a channel_id with research_sources)",
        )

    try:
        policy = SourceFetchPolicy(
            allowed_domains=tuple(domains),
            max_bytes=body.max_bytes,
            max_redirects=body.max_redirects,
            timeout_s=body.timeout_s,
            allow_http=False,
        )
        if body.kind == "web_page":
            adapter = ApprovedWebPageAdapter(policy, transport=_HTTP_TRANSPORT, resolver=_DNS_RESOLVER)
            docs = [adapter.fetch(body.url, source_id=body.source_id)]
        else:
            feed_adapter = ApprovedFeedAdapter(
                policy,
                transport=_HTTP_TRANSPORT,
                resolver=_DNS_RESOLVER,
            )
            docs = list(feed_adapter.fetch(body.url, max_entries=body.max_entries))
    except (ResearchSecurityError, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ProviderError as exc:
        code = status.HTTP_504_GATEWAY_TIMEOUT if "timed out" in str(exc).lower() else status.HTTP_502_BAD_GATEWAY
        raise HTTPException(code, str(exc)) from exc

    rows = [_upsert_source(db, tenant_id, channel_profile_id, doc) for doc in docs]
    db.flush()
    db.commit()
    for row in rows:
        db.refresh(row)

    audit("research.sources.fetched", kind=body.kind, count=len(rows))
    return ResearchFetchOut(kind=body.kind, count=len(rows), sources=[_out(r) for r in rows])


@router.get("/v1/research/sources", response_model=list[ResearchSourceOut])
def list_research_sources(
    tenant_id: TenantId,
    db: DbSession,
    channel_id: uuid.UUID | None = None,
    kind: Literal["web_page", "feed_entry"] | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[ResearchSourceOut]:
    stmt = select(ResearchSource).where(ResearchSource.tenant_id == tenant_id)
    if channel_id is not None:
        if channels.owned(db, tenant_id, channel_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
        stmt = stmt.where(ResearchSource.channel_profile_id == channel_id)
    if kind is not None:
        stmt = stmt.where(ResearchSource.kind == kind)
    rows = db.execute(stmt.order_by(ResearchSource.created_at.desc()).offset(offset).limit(limit)).scalars().all()
    return [_out(r) for r in rows]


@router.get("/v1/research/sources/{source_ref}", response_model=ResearchSourceDetailOut)
def get_research_source(source_ref: str, tenant_id: TenantId, db: DbSession) -> ResearchSourceDetailOut:
    row = _lookup_owned_source(db, tenant_id, source_ref)
    return _detail_out(row)


@router.delete("/v1/research/sources/{source_ref}", status_code=status.HTTP_204_NO_CONTENT)
def delete_research_source(source_ref: str, tenant_id: TenantId, db: DbSession) -> Response:
    row = _lookup_owned_source(db, tenant_id, source_ref)
    sid = row.source_id
    db.delete(row)
    db.commit()
    audit("research.source.deleted", source_id=sid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/research/claims/verify", response_model=ClaimAuditOut)
def verify_research_claims(body: ClaimVerifyIn, tenant_id: TenantId, db: DbSession) -> ClaimAuditOut:
    wanted_ids = {sid.strip() for sid in body.source_ids if sid.strip()}
    for item in body.claims:
        if item.source_id.strip():
            wanted_ids.add(item.source_id.strip())

    source_map: dict[str, SourceDocument] = {}
    if wanted_ids:
        rows = (
            db.execute(
                select(ResearchSource).where(
                    ResearchSource.tenant_id == tenant_id,
                    ResearchSource.source_id.in_(sorted(wanted_ids)),
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            source_map[row.source_id] = _doc_from_row(row)

    for inline in body.sources:
        source_map[inline.source_id] = _doc_from_inline(inline)

    claim_inputs = [
        ClaimInput(
            claim_text=c.claim_text,
            source_id=c.source_id,
            excerpt=c.excerpt,
            content_sha256=c.content_sha256,
        )
        for c in body.claims
    ]
    result = verify_claim_links(claim_inputs, source_map, strict=False)
    out = ClaimAuditOut(
        passed=result.passed,
        verified_count=len(result.verified_links),
        rejected_count=len(result.rejected_claims),
        verified_links=[
            ClaimSourceLinkOut(
                claim_text=link.claim_text,
                source_id=link.source_id,
                url=link.url,
                excerpt=link.excerpt,
                content_sha256=link.content_sha256,
                retrieved_at=link.retrieved_at,
            )
            for link in result.verified_links
        ],
        rejected_claims=[
            RejectedClaimOut(claim_text=rej.claim_text, source_id=rej.source_id, reason=rej.reason)
            for rej in result.rejected_claims
        ],
    )
    audit("research.claims.verified", passed=out.passed, verified=out.verified_count, rejected=out.rejected_count)
    if body.strict and not out.passed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"rejected {out.rejected_count} unsupported claim(s)",
        )
    return out


@router.post("/v1/research/originality/check", response_model=OriginalityCheckOut)
def check_research_originality(body: OriginalityCheckIn, tenant_id: TenantId, db: DbSession) -> OriginalityCheckOut:
    history_entries: list[ChannelHistoryEntry] = []
    if body.channel_id is not None:
        if channels.owned(db, tenant_id, body.channel_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "channel not found")
        prior_jobs = (
            db.execute(
                select(Job)
                .where(Job.tenant_id == tenant_id, Job.channel_profile_id == body.channel_id)
                .order_by(Job.created_at.desc())
                .limit(body.history_limit)
            )
            .scalars()
            .all()
        )
        history_entries.extend(history_entries_from_jobs(prior_jobs))

    for item in body.history:
        history_entries.append(
            ChannelHistoryEntry(
                video_id=item.video_id,
                title=item.title,
                hook=item.hook,
                script_body=item.script_body,
                claims=tuple(item.claims),
                published_at=item.published_at,
            )
        )

    source_docs: list[SourceDocument] = []
    explicit_ids = [sid.strip() for sid in body.source_ids if sid.strip()]
    if explicit_ids:
        rows = (
            db.execute(
                select(ResearchSource).where(
                    ResearchSource.tenant_id == tenant_id,
                    ResearchSource.source_id.in_(sorted(set(explicit_ids))),
                )
            )
            .scalars()
            .all()
        )
        by_sid = {r.source_id: r for r in rows}
        for sid in explicit_ids:
            if sid not in by_sid:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "research source not found")
            source_docs.append(_doc_from_row(by_sid[sid]))

    for inline in body.sources:
        source_docs.append(_doc_from_inline(inline))

    thresholds = (
        OriginalityThresholds(
            max_script_similarity=body.thresholds.max_script_similarity,
            max_title_similarity=body.thresholds.max_title_similarity,
            max_hook_similarity=body.thresholds.max_hook_similarity,
            max_claim_overlap_ratio=body.thresholds.max_claim_overlap_ratio,
            max_source_containment=body.thresholds.max_source_containment,
            shingle_size=body.thresholds.shingle_size,
        )
        if body.thresholds is not None
        else None
    )

    try:
        report = check_originality(
            title=body.title,
            hook=body.hook,
            script_body=body.script_body,
            claims=body.claims,
            history=history_entries,
            sources=source_docs,
            thresholds=thresholds,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    out = OriginalityCheckOut(
        passed=report.passed,
        max_script_similarity=report.max_script_similarity,
        max_title_similarity=report.max_title_similarity,
        max_hook_similarity=report.max_hook_similarity,
        max_source_containment=report.max_source_containment,
        overlapping_claims=list(report.overlapping_claims),
        matched_video_ids=list(report.matched_video_ids),
        reasons=list(report.reasons),
        history_checked_count=len(history_entries),
        sources_checked_count=len(source_docs),
    )
    audit(
        "research.originality.checked",
        passed=out.passed,
        matched=len(out.matched_video_ids),
        history_count=out.history_checked_count,
    )
    if body.strict and not out.passed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "; ".join(out.reasons[:5]) or "originality check failed",
        )
    return out
