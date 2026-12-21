"""Research guardrails for medical and general science/psychology topics: fact sheet before the script,
fact-checked + rubric-checked script after (VS-15-004).

See docs/research/README.md. Entry point: Researcher (built by pipeline.build_providers from settings).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from video_studio.providers.base import ProviderError
from video_studio.research.factsheet import (
    SUBSTANCE,
    EntityResult,
    FactSheet,
    ResearchDomainChoice,
    Subject,
    build_fact_sheet,
    identify,
)
from video_studio.research.http import CachedHttp
from video_studio.research.llm import Budget, OpenRouterChat, Usage
from video_studio.research.rubric import (
    OutlineChapter,
    ReferenceOutline,
    RubricChapterAssessment,
    StructureRubricResult,
    evaluate_structure_rubric,
)
from video_studio.research.rules import SENTENCE_RULES
from video_studio.research.script import GuardrailBlocked, GuardResult, guarded_script
from video_studio.research.sources import Source

MIN_CLAIMS = 3


@dataclass(frozen=True)
class ResearchConfig:
    mode: str  # "auto" | "on"
    models: dict[str, str]  # research, script, verify
    max_usd: float
    max_seconds: float
    min_coverage: float
    contact_email: str = ""
    domain: ResearchDomainChoice = "auto"
    rubric_threshold: float = 7.0


@dataclass
class Decision:
    active: bool
    reason: str
    entities: EntityResult | None = None
    usage: list[dict] = field(default_factory=list)


class Researcher:
    def __init__(self, config: ResearchConfig, chat: OpenRouterChat, http: CachedHttp, *, ledger=None) -> None:
        self.config, self.chat, self.http = config, chat, http
        self.ledger = ledger

    def budget(self, prior_usage: list[dict] | None = None) -> Budget:
        b = Budget(self.config.max_usd, self.config.max_seconds, ledger=self.ledger)
        b.usage = [Usage(**u) for u in prior_usage or []]
        self.http._deadline = b.seconds_left  # evidence fetches share the job's time budget
        return b

    def decide(self, topic: str, budget: Budget, *, domain: ResearchDomainChoice | None = None) -> Decision:
        effective_domain = domain or self.config.domain
        entities = identify(topic, self.chat, self.config.models["research"], budget, domain=effective_domain)
        if effective_domain == "general":
            if not entities.subjects:
                entities = entities.model_copy(update={"subjects": [Subject(name=topic.strip()[:80], kind="concept")]})
            return Decision(
                True,
                "researched script mode (medical guardrails)"
                if entities.is_medical
                else "researched script mode (general)",
                entities,
                budget.report(),
            )
        if self.config.mode == "auto" and not entities.is_medical:
            return Decision(False, "not a medical topic", entities, budget.report())
        if not entities.subjects:
            if not entities.is_medical:
                entities = entities.model_copy(update={"subjects": [Subject(name=topic.strip()[:80], kind="concept")]})
            else:
                raise ProviderError("Research could not identify what this medical topic is about.", retryable=False)
        return Decision(True, f"research mode {self.config.mode}", entities, budget.report())

    def fact_sheet(
        self,
        topic: str,
        entities: EntityResult,
        budget: Budget,
        *,
        domain: ResearchDomainChoice | None = None,
        extra_sources: Sequence[Source] = (),
    ) -> FactSheet:
        effective_domain = domain or self.config.domain
        sheet = build_fact_sheet(
            topic,
            entities,
            self.http,
            self.chat,
            self.config.models,
            budget,
            self.config.contact_email,
            domain=effective_domain,
            extra_sources=extra_sources,
        )
        sheet.usage = budget.report()
        findings = [c for c in sheet.claims if c.kind != "regulatory"]
        if len(findings) < MIN_CLAIMS:
            names = ", ".join(s.name for s in entities.subjects)
            raise ProviderError(
                f"Not enough published evidence was found for {names} to make an accurate video "
                f"({len(findings)} verifiable claims, need {MIN_CLAIMS}).",
                retryable=False,
            )
        return sheet

    def script(
        self,
        topic: str,
        sheet: FactSheet,
        budget: Budget,
        *,
        outline: ReferenceOutline | None = None,
        rubric_threshold: float | None = None,
        strict_unsupported: bool | None = None,
        run_rubric_judge: bool = True,
    ) -> GuardResult:
        return guarded_script(
            topic,
            sheet,
            self.chat,
            self.config.models,
            budget,
            self.config.min_coverage,
            outline=outline,
            rubric_threshold=self.config.rubric_threshold if rubric_threshold is None else rubric_threshold,
            strict_unsupported=strict_unsupported,
            run_rubric_judge=run_rubric_judge,
        )


_MEDICAL_DOSE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:mg|mcg|µg|μg|iu|milligrams?|micrograms?)\b", re.I)


def unresearched_medical(texts: list[str]) -> str | None:
    """Why a script written without research must not ship, or None. Auto mode turns research off when the
    topic looks non-medical; this catches a script that is medical anyway (a mislabelled or injected topic).
    Returns a fixed category reason so caller-submitted text or digits are never repeated in error responses."""
    for text in texts:
        if SUBSTANCE.search(text):
            return "it names a regulated substance"
        if SENTENCE_RULES["injection_instruction"].search(text):
            return "it gives an injection instruction"
        if _MEDICAL_DOSE.search(text):
            return "it states a medical dose"
    return None


def from_settings(
    settings,
    *,
    tenant_id=None,
    job_id=None,
    force_mode: str | None = None,
    domain: ResearchDomainChoice = "auto",
) -> Researcher | None:
    """None when research is off, or in auto mode with the offline script provider (it makes no claims)."""
    mode = force_mode or settings.research
    if mode == "off":
        return None
    if force_mode is None and settings.script_provider != "openrouter":
        if mode == "on":
            raise ProviderError("VS_RESEARCH=on needs VS_SCRIPT_PROVIDER=openrouter", retryable=False)
        return None
    if not settings.openrouter_api_key:
        raise ProviderError("VS_OPENROUTER_API_KEY is not set", retryable=False)
    models = {
        "research": settings.research_model or settings.openrouter_model,
        "script": settings.openrouter_model,
        "verify": settings.research_verify_model or settings.openrouter_model,
    }
    config = ResearchConfig(
        mode=mode,
        models=models,
        max_usd=settings.research_max_usd_per_job,
        max_seconds=settings.research_max_seconds,
        min_coverage=settings.research_min_coverage,
        contact_email=settings.research_contact_email,
        domain=domain,
    )
    cache = settings.research_cache_dir or settings.data_dir / "research-cache"
    from video_studio.providers.budget import CostBudget

    ledger = (
        CostBudget.for_job(settings, config.max_usd, tenant_id=tenant_id, job_id=job_id, provider="openrouter")
        if tenant_id is not None
        else None
    )
    return Researcher(
        config,
        OpenRouterChat(settings.openrouter_api_key),
        CachedHttp(cache, settings.research_cache_ttl_s),
        ledger=ledger,
    )


from video_studio.research.general import (  # noqa: E402
    ApprovedFeedAdapter,
    ApprovedWebPageAdapter,
    ClaimInput,
    ClaimLinkAudit,
    ClaimSourceLink,
    ClaimVerificationError,
    RejectedClaim,
    ResearchSecurityError,
    SourceDocument,
    SourceFetchLimitError,
    SourceFetchPolicy,
    SSRFBlockedError,
    UnsafeXmlError,
    allowed_domains_from_urls,
    compute_content_sha256,
    extract_readable_html,
    is_domain_allowed,
    normalize_whitespace,
    validate_public_address,
    verify_claim_links,
)
from video_studio.research.originality import (  # noqa: E402
    ChannelHistoryEntry,
    OriginalityReport,
    OriginalityThresholds,
    check_originality,
    history_entries_from_jobs,
)

__all__ = [
    "ApprovedFeedAdapter",
    "ApprovedWebPageAdapter",
    "ChannelHistoryEntry",
    "ClaimInput",
    "ClaimLinkAudit",
    "ClaimSourceLink",
    "ClaimVerificationError",
    "Decision",
    "FactSheet",
    "GuardrailBlocked",
    "OriginalityReport",
    "OriginalityThresholds",
    "OutlineChapter",
    "ReferenceOutline",
    "RejectedClaim",
    "ResearchConfig",
    "ResearchSecurityError",
    "Researcher",
    "RubricChapterAssessment",
    "SSRFBlockedError",
    "SourceDocument",
    "SourceFetchLimitError",
    "SourceFetchPolicy",
    "StructureRubricResult",
    "UnsafeXmlError",
    "allowed_domains_from_urls",
    "check_originality",
    "compute_content_sha256",
    "evaluate_structure_rubric",
    "extract_readable_html",
    "from_settings",
    "history_entries_from_jobs",
    "is_domain_allowed",
    "normalize_whitespace",
    "unresearched_medical",
    "validate_public_address",
    "verify_claim_links",
]
