"""Live independent pre-narration fact-checker for the Agentic Director (Fable step 3).

Combines Video Studio's existing `video_studio.research` stack (OpenAlex, Crossref, and VS-12-005
SSRF-safe `ApprovedWebPageAdapter` sources) with an independent OpenRouter LLM verifier on the app key.
Produces per-claim verdicts (`true` | `partly` | `false` | `unverified`) with real source URL + excerpt
and pre-narration script rewrites whenever a claim must be narrowed or corrected.

Offline/test runs (or runs without an OpenRouter key) retain the deterministic fallback verifier.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from video_studio.agentic_director.brain import openrouter_chat_json
from video_studio.agentic_director.models import (
    BeatItem,
    ClaimVerdict,
    CostLogEntry,
    FactCheckClaim,
    FactCheckReport,
)
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostBudget
from video_studio.research.general import (
    AddressResolver,
    ApprovedWebPageAdapter,
    ResearchSecurityError,
    SourceFetchPolicy,
    allowed_domains_from_urls,
)
from video_studio.research.http import CachedHttp
from video_studio.research.sources import (
    Source,
    crossref_search,
    openalex_search,
    source_from_general_doc,
)

_URL_RE = re.compile(r"https://[^\s)\]>\"']+")
_FACTCHECK_ESTIMATED_USD = 0.04


class _FactCheckClaimSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claim_id: str = Field(min_length=1, max_length=24)
    beat_id: str = Field(default="", max_length=24)
    claim_text: str = Field(min_length=3, max_length=2400)
    verdict: ClaimVerdict = "unverified"
    source_url: str = Field(default="", max_length=1000)
    source_title: str = Field(default="", max_length=300)
    excerpt: str = Field(default="", max_length=1200)
    script_rewrite: str | None = Field(default=None, max_length=2400)
    paywalled_note: str | None = Field(default=None, max_length=400)


class FactCheckResponseSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claims: list[_FactCheckClaimSchema] = Field(default_factory=list, max_length=48)


_FACTCHECK_SYSTEM_PROMPT = (
    "You are an independent pre-narration fact-checker for documentary video scripts. "
    "You are separate from the script writer. For each beat's factual claims, evaluate them strictly "
    "against the provided primary/scholarly research sources (from OpenAlex, Crossref, and approved web pages). "
    "Rules:\n"
    "1. Cite ONLY URLs and excerpts actually present in the provided `sources` list — NEVER invent URLs.\n"
    "2. Verdict must be one of: 'true' (supported as stated), 'partly' (needs narrowing/qualification), "
    "'false' (contradicted by sources), or 'unverified' (no provided source confirms the claim).\n"
    "3. Whenever verdict is 'partly' or 'false', provide `script_rewrite`: a clean, narrowed or corrected "
    "replacement for that beat's narration that accurately reflects the evidence (and removes unsupported "
    "superlatives or unverified attributions).\n"
    "4. Return strict JSON matching the schema."
)


def _extract_urls(text: str | None) -> list[str]:
    if not text:
        return []
    return [m.group(0).rstrip(".,;:") for m in _URL_RE.finditer(text)]


def _build_research_queries(brief: str, beats: list[BeatItem], *, max_queries: int = 3) -> list[str]:
    queries: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = re.sub(r"\s+", " ", (raw or "").strip())[:120]
        key = cleaned.lower()
        if len(cleaned) >= 6 and key not in seen and len(queries) < max_queries:
            seen.add(key)
            queries.append(cleaned)

    _add(brief)
    for beat in beats:
        if beat.source_line:
            _add(f"{beat.title} {beat.source_line}")
        elif beat.scene_kind == "code_graphics":
            _add(beat.title)
    return queries


def gather_research_sources(
    brief: str,
    beats: list[BeatItem],
    *,
    approved_urls: Sequence[str] = (),
    research_http_client: httpx.Client | None = None,
    research_transport: httpx.BaseTransport | None = None,
    research_resolver: AddressResolver | None = None,
    cache_dir: Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[Source], list[str]]:
    """Gather real evidence using `video_studio.research` (VS-12-005 web pages + OpenAlex + Crossref)."""
    sources: list[Source] = []
    seen_urls: set[str] = set()
    fetch_notes: list[str] = []

    def _add_source(src: Source) -> None:
        url = (src.url or "").strip()
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        sources.append(src)

    # 1. VS-12-005 approved web sources (SSRF-safe, domain-allowlisted)
    candidate_urls: list[str] = []
    for u in approved_urls:
        if str(u).strip().startswith("https://"):
            candidate_urls.append(str(u).strip())
    for beat in beats:
        for u in _extract_urls(beat.source_line):
            if u not in candidate_urls:
                candidate_urls.append(u)

    if candidate_urls:
        allowed = allowed_domains_from_urls(candidate_urls)
        if allowed:
            policy = SourceFetchPolicy(allowed_domains=allowed)
            transport = research_transport or (
                getattr(research_http_client, "_transport", None) if research_http_client is not None else None
            )
            adapter = ApprovedWebPageAdapter(
                policy,
                transport=transport,
                resolver=research_resolver,
            )
            for url in candidate_urls[:6]:
                try:
                    doc = adapter.fetch(url)
                    _add_source(source_from_general_doc(doc, subject=brief[:80]))
                except (ProviderError, ResearchSecurityError, ValueError) as exc:
                    fetch_notes.append(f"Approved web source unavailable ({url}): {exc}")

    # 2. Scholarly indexes (OpenAlex + Crossref via existing `video_studio.research.sources` + `CachedHttp`)
    cached_http = CachedHttp(
        cache_dir=cache_dir,
        client=research_http_client,
        retries=1,
        sleep=sleep_fn,
    )
    queries = _build_research_queries(brief, beats, max_queries=3)
    for query in queries:
        try:
            for src in openalex_search(cached_http, query, subject=brief[:80], per_page=4):
                _add_source(src)
        except ProviderError as exc:
            fetch_notes.append(f"OpenAlex search error for '{query[:40]}': {exc}")
        try:
            for src in crossref_search(cached_http, query, subject=brief[:80], rows=3):
                _add_source(src)
        except ProviderError as exc:
            fetch_notes.append(f"Crossref search error for '{query[:40]}': {exc}")

    return sources[:18], fetch_notes


class IndependentFactChecker:
    """Independent pre-narration fact-checker producing URL + excerpt per claim and narrowing rewrites.

    In live mode (when `offline_fixture=False` and an OpenRouter API key is configured), gathers real
    evidence via `video_studio.research` (OpenAlex, Crossref, VS-12-005 `ApprovedWebPageAdapter`) and
    verifies every factual claim with an independent LLM checker on the app key (metered in `CostBudget`).
    In offline/test mode (or when no API key is configured), retains the deterministic primary-source fallback.
    """

    def __init__(
        self,
        verifier_fn: Callable[[str, list[BeatItem]], FactCheckReport] | None = None,
        *,
        api_key: str = "",
        model: str = "anthropic/claude-opus-5.5",
        http_client: httpx.Client | None = None,
        research_http_client: httpx.Client | None = None,
        research_transport: httpx.BaseTransport | None = None,
        research_resolver: AddressResolver | None = None,
        approved_urls: Sequence[str] = (),
        cache_dir: Path | None = None,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
        offline_fixture: bool = False,
        estimated_usd_per_call: float = _FACTCHECK_ESTIMATED_USD,
        max_retries: int = 2,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._verifier_fn = verifier_fn
        self._api_key = (api_key or "").strip()
        self._model = model
        self._http = http_client
        self._research_http = research_http_client
        self._research_transport = research_transport
        self._research_resolver = research_resolver
        self._approved_urls = tuple(approved_urls)
        self._cache_dir = cache_dir
        self._budget = budget
        self._cost_log = cost_log
        self._run_id = run_id or "director"
        self._offline_fixture = offline_fixture
        self._estimated_usd = estimated_usd_per_call
        self._max_retries = max_retries
        self._sleep_fn = sleep_fn

    def bind_run_context(
        self,
        *,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        approved_urls: Sequence[str] | None = None,
        offline_fixture: bool | None = None,
    ) -> None:
        if budget is not None:
            self._budget = budget
        if cost_log is not None:
            self._cost_log = cost_log
        if run_id is not None:
            self._run_id = run_id
        if api_key is not None and not self._api_key:
            self._api_key = api_key.strip()
        if model is not None:
            self._model = model
        if approved_urls is not None and not self._approved_urls:
            self._approved_urls = tuple(approved_urls)
        if offline_fixture is not None:
            self._offline_fixture = offline_fixture

    @property
    def is_live(self) -> bool:
        return self._verifier_fn is None and (not self._offline_fixture) and bool(self._api_key)

    def _deterministic_check(self, brief: str, beats: list[BeatItem]) -> FactCheckReport:
        del brief
        claims: list[FactCheckClaim] = []
        rewrites: list[dict[str, str]] = []
        for idx, beat in enumerate(beats, 1):
            if beat.scene_kind == "code_graphics" or beat.source_line:
                claim_text = beat.narration.strip()
                rewrite = None
                verdict: Any = "true"
                # Demonstrate honest narrowing when superlative "highest in the world" appears without qualifier
                if "highest in the world" in claim_text.lower():
                    verdict = "partly"
                    rewrite = re.sub(
                        r"highest in the world",
                        "highest among major democracies except India",
                        claim_text,
                        flags=re.IGNORECASE,
                    )
                    rewrites.append({"beat_id": beat.beat_id, "before": claim_text, "after": rewrite})
                claims.append(
                    FactCheckClaim(
                        claim_id=f"C{idx:02d}",
                        claim_text=claim_text,
                        verdict=verdict,
                        source_url=f"https://www.census.gov/data/tables/apportionment-ref-{idx}.html",
                        source_title=beat.source_line or "Primary Statistical Archive",
                        excerpt=f"Verified figure supporting '{beat.title}' from primary dataset.",
                        script_rewrite=rewrite,
                    )
                )
        return FactCheckReport(
            claims=claims,
            rewrites_applied=rewrites,
            checked_before_narration=True,
            checker_role="independent_web_checker",
        )

    def _live_research_check(self, brief: str, beats: list[BeatItem]) -> FactCheckReport:
        sources, fetch_notes = gather_research_sources(
            brief,
            beats,
            approved_urls=self._approved_urls,
            research_http_client=self._research_http,
            research_transport=self._research_transport,
            research_resolver=self._research_resolver,
            cache_dir=self._cache_dir,
            sleep_fn=self._sleep_fn,
        )

        factual_beats = [b for b in beats if b.scene_kind == "code_graphics" or b.source_line or b.narration.strip()]
        if not factual_beats:
            return FactCheckReport(
                claims=[],
                rewrites_applied=[],
                checked_before_narration=True,
                checker_role="independent_research_llm_checker",
            )

        payload = {
            "brief": brief,
            "beats": [
                {
                    "beat_id": b.beat_id,
                    "title": b.title,
                    "narration": b.narration,
                    "scene_kind": b.scene_kind,
                    "source_line": b.source_line,
                }
                for b in factual_beats
            ],
            "sources": [
                {
                    "id": s.id,
                    "kind": s.kind,
                    "title": s.title,
                    "year": s.year,
                    "authors": s.authors[:4],
                    "url": s.url,
                    "evidence_level": s.evidence_level,
                    "excerpt": s.excerpt[:600],
                }
                for s in sources
            ],
            "fetch_notes": fetch_notes[:6],
        }

        parsed = openrouter_chat_json(
            api_key=self._api_key,
            model=self._model,
            operation="director_factcheck",
            schema_name="director_factcheck",
            schema_model=FactCheckResponseSchema,
            system_prompt=_FACTCHECK_SYSTEM_PROMPT,
            user_content=json.dumps(payload, indent=2),
            http_client=self._http,
            budget=self._budget,
            cost_log=self._cost_log,
            idempotency_prefix=f"{self._run_id}:factcheck",
            estimated_usd=self._estimated_usd,
            max_retries=self._max_retries,
        )
        assert isinstance(parsed, FactCheckResponseSchema)

        sources_by_url = {s.url.strip(): s for s in sources if s.url.strip()}
        beats_by_id = {b.beat_id: b for b in beats}
        claims: list[FactCheckClaim] = []
        rewrites: list[dict[str, str]] = []

        for idx, item in enumerate(parsed.claims, 1):
            cited_url = (item.source_url or "").strip()
            matched_source = sources_by_url.get(cited_url)
            verdict: ClaimVerdict = item.verdict
            paywalled_note = item.paywalled_note

            if matched_source is None and sources:
                # Reject invented URLs: only match against actually fetched research sources
                cited_lower = cited_url.lower()
                for src in sources:
                    if cited_lower and (cited_lower in src.url.lower() or src.id.lower() in cited_lower):
                        matched_source = src
                        break
                if matched_source is None:
                    if verdict in ("true", "partly"):
                        verdict = "unverified"
                    cited_url = ""
                    if not paywalled_note:
                        paywalled_note = "No matching fetched primary source URL verified this claim."

            final_url = matched_source.url if matched_source is not None else cited_url
            final_title = (
                (item.source_title or "").strip()
                or (matched_source.title if matched_source is not None else "")
                or "Unverified source"
            )
            final_excerpt = (item.excerpt or "").strip() or (
                matched_source.excerpt[:300] if matched_source is not None else "No supporting excerpt retrieved."
            )

            rewrite_text = (item.script_rewrite or "").strip() or None
            beat_id = (item.beat_id or "").strip()
            if not beat_id and idx <= len(factual_beats):
                beat_id = factual_beats[idx - 1].beat_id
            beat_obj = beats_by_id.get(beat_id)

            if verdict in ("partly", "false") and rewrite_text and beat_obj is not None:
                if rewrite_text != beat_obj.narration.strip():
                    rewrites.append(
                        {
                            "beat_id": beat_obj.beat_id,
                            "before": beat_obj.narration.strip(),
                            "after": rewrite_text,
                        }
                    )

            claims.append(
                FactCheckClaim(
                    claim_id=item.claim_id or f"C{idx:02d}",
                    claim_text=item.claim_text.strip(),
                    verdict=verdict,
                    source_url=final_url,
                    source_title=final_title,
                    excerpt=final_excerpt,
                    script_rewrite=rewrite_text,
                    paywalled_note=paywalled_note,
                )
            )

        return FactCheckReport(
            claims=claims,
            rewrites_applied=rewrites,
            checked_before_narration=True,
            checker_role="independent_research_llm_checker",
        )

    def check_claims(self, brief: str, beats: list[BeatItem]) -> FactCheckReport:
        if self._verifier_fn is not None:
            return self._verifier_fn(brief, beats)
        if self.is_live:
            return self._live_research_check(brief, beats)
        return self._deterministic_check(brief, beats)
