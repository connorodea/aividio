"""Deterministic originality and channel-history repetition checks for researched scripts (VS-12-005).

Guards against:
1. Near-duplicate video topics/titles across channel history (normalized content-token + bigram similarity).
2. Recycled opening hooks across channel history.
3. Self-plagiarized or overlapping script bodies (k-word shingle Jaccard + containment with short-text fallback).
4. Excessive factual claim repetition across prior channel videos.
5. Verbatim copy-pasting from fetched `SourceDocument` bodies even when channel history is empty.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from video_studio.research.general import SourceDocument, normalize_whitespace

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "they",
        "this",
        "to",
        "was",
        "were",
        "with",
    }
)


@dataclass(frozen=True)
class ChannelHistoryEntry:
    """Previously published or drafted channel video record used for repetition checks."""

    video_id: str
    title: str
    hook: str
    script_body: str
    claims: tuple[str, ...] = ()
    published_at: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.claims, (str, bytes)):
            raise ValueError("claims must be a sequence of claim strings, not a single string")
        object.__setattr__(self, "claims", tuple(self.claims))


@dataclass(frozen=True)
class OriginalityThresholds:
    """Configurable similarity ceilings for `check_originality`."""

    max_script_similarity: float = 0.35
    max_title_similarity: float = 0.65
    max_hook_similarity: float = 0.60
    max_claim_overlap_ratio: float = 0.50
    max_source_containment: float = 0.55
    shingle_size: int = 4

    def __post_init__(self) -> None:
        for field_name in (
            "max_script_similarity",
            "max_title_similarity",
            "max_hook_similarity",
            "max_claim_overlap_ratio",
            "max_source_containment",
        ):
            val = getattr(self, field_name)
            if not 0.0 <= val <= 1.0:
                raise ValueError(f"{field_name} must be between 0.0 and 1.0, got {val}")
        if self.shingle_size < 1:
            raise ValueError("shingle_size must be >= 1")


@dataclass(frozen=True)
class OriginalityReport:
    """Structured outcome of `check_originality`."""

    passed: bool
    max_script_similarity: float
    max_title_similarity: float
    max_hook_similarity: float
    max_source_containment: float
    overlapping_claims: tuple[str, ...]
    matched_video_ids: tuple[str, ...]
    reasons: tuple[str, ...]


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _content_tokens(tokens: Sequence[str]) -> set[str]:
    filtered = {tok for tok in tokens if tok not in _STOPWORDS}
    return filtered if filtered else set(tokens)


def _shingles(tokens: Sequence[str], k: int) -> set[tuple[str, ...]]:
    if not tokens:
        return set()
    eff_k = min(k, len(tokens))
    return {tuple(tokens[i : i + eff_k]) for i in range(len(tokens) - eff_k + 1)}


def _jaccard(left: set[object], right: set[object]) -> float:
    if not left or not right:
        return 0.0
    union = len(left | right)
    return len(left & right) / union if union else 0.0


def _phrase_similarity(candidate: str, reference: str) -> float:
    cand_tokens = _tokenize(candidate)
    ref_tokens = _tokenize(reference)
    if not cand_tokens or not ref_tokens:
        return 0.0

    token_sim = _jaccard(_content_tokens(cand_tokens), _content_tokens(ref_tokens))
    if len(cand_tokens) < 2 or len(ref_tokens) < 2:
        return round(token_sim, 4)

    bigram_sim = _jaccard(_shingles(cand_tokens, 2), _shingles(ref_tokens, 2))
    return round(0.65 * token_sim + 0.35 * bigram_sim, 4)


def _script_similarity(cand_tokens: Sequence[str], ref_tokens: Sequence[str], shingle_size: int) -> float:
    if not cand_tokens or not ref_tokens:
        return 0.0
    eff_k = min(shingle_size, len(cand_tokens), len(ref_tokens))
    cand_set = _shingles(cand_tokens, eff_k)
    ref_set = _shingles(ref_tokens, eff_k)
    if not cand_set or not ref_set:
        return 0.0
    inter = len(cand_set & ref_set)
    jaccard = inter / len(cand_set | ref_set)
    containment = inter / len(cand_set)
    return round(max(jaccard, containment), 4)


def _source_containment(cand_tokens: Sequence[str], src_tokens: Sequence[str], shingle_size: int) -> float:
    if not cand_tokens or not src_tokens:
        return 0.0
    eff_k = min(shingle_size, len(cand_tokens), len(src_tokens))
    cand_set = _shingles(cand_tokens, eff_k)
    src_set = _shingles(src_tokens, eff_k)
    if not cand_set or not src_set:
        return 0.0
    return round(len(cand_set & src_set) / len(cand_set), 4)


def _claims_match(claim_a: str, claim_b: str) -> bool:
    toks_a = _tokenize(claim_a)
    toks_b = _tokenize(claim_b)
    if not toks_a or not toks_b:
        return False
    if toks_a == toks_b:
        return True
    return _jaccard(_content_tokens(toks_a), _content_tokens(toks_b)) >= 0.75


def check_originality(
    title: str,
    hook: str,
    script_body: str,
    claims: Sequence[str] = (),
    history: Sequence[ChannelHistoryEntry] = (),
    sources: Sequence[SourceDocument] = (),
    thresholds: OriginalityThresholds | None = None,
) -> OriginalityReport:
    """Evaluate a candidate video's title, hook, script, and claims for originality and source copying."""
    if isinstance(claims, (str, bytes)):
        raise ValueError("claims must be a sequence of claim strings, not a single string")
    if not normalize_whitespace(title):
        raise ValueError("title must not be empty")
    if not normalize_whitespace(script_body):
        raise ValueError("script_body must not be empty")

    cfg = thresholds or OriginalityThresholds()
    cand_script_tokens = _tokenize(script_body)

    max_script_sim = 0.0
    max_title_sim = 0.0
    max_hook_sim = 0.0
    max_src_containment = 0.0

    matched_ids: list[str] = []
    reasons: list[str] = []

    def _record_video(vid: str) -> None:
        if vid and vid not in matched_ids:
            matched_ids.append(vid)

    for entry in history:
        title_sim = _phrase_similarity(title, entry.title)
        if title_sim > max_title_sim:
            max_title_sim = title_sim
        if title_sim > cfg.max_title_similarity:
            _record_video(entry.video_id)
            reasons.append(
                f"Near-duplicate title with {entry.video_id} "
                f"(similarity {title_sim:.2f} > {cfg.max_title_similarity:.2f})"
            )

        hook_sim = _phrase_similarity(hook, entry.hook)
        if hook_sim > max_hook_sim:
            max_hook_sim = hook_sim
        if hook_sim > cfg.max_hook_similarity:
            _record_video(entry.video_id)
            reasons.append(
                f"Recycled opening hook from {entry.video_id} "
                f"(similarity {hook_sim:.2f} > {cfg.max_hook_similarity:.2f})"
            )

        script_sim = _script_similarity(cand_script_tokens, _tokenize(entry.script_body), cfg.shingle_size)
        if script_sim > max_script_sim:
            max_script_sim = script_sim
        if script_sim > cfg.max_script_similarity:
            _record_video(entry.video_id)
            reasons.append(
                f"High script shingle overlap with {entry.video_id} "
                f"(similarity {script_sim:.2f} > {cfg.max_script_similarity:.2f})"
            )

    normalized_claims: list[str] = []
    for raw_claim in claims:
        cleaned = normalize_whitespace(raw_claim)
        if cleaned and cleaned not in normalized_claims:
            normalized_claims.append(cleaned)

    overlapping_claims: list[str] = []
    claim_matched_videos: list[str] = []
    for cand_claim in normalized_claims:
        matched_this_claim = False
        for entry in history:
            if any(_claims_match(cand_claim, prior_claim) for prior_claim in entry.claims):
                matched_this_claim = True
                if entry.video_id and entry.video_id not in claim_matched_videos:
                    claim_matched_videos.append(entry.video_id)
        if matched_this_claim:
            overlapping_claims.append(cand_claim)

    if normalized_claims:
        overlap_ratio = len(overlapping_claims) / len(normalized_claims)
        if overlap_ratio > cfg.max_claim_overlap_ratio:
            for vid in claim_matched_videos:
                _record_video(vid)
            reasons.append(
                f"Excessive factual claim overlap across channel history "
                f"({len(overlapping_claims)}/{len(normalized_claims)} = {overlap_ratio:.2f} "
                f"> {cfg.max_claim_overlap_ratio:.2f})"
            )

    for source in sources:
        containment = _source_containment(cand_script_tokens, _tokenize(source.body), cfg.shingle_size)
        if containment > max_src_containment:
            max_src_containment = containment
        if containment > cfg.max_source_containment:
            reasons.append(
                f"Verbatim source copy detected against {source.source_id} "
                f"(containment {containment:.2f} > {cfg.max_source_containment:.2f})"
            )

    return OriginalityReport(
        passed=len(reasons) == 0,
        max_script_similarity=max_script_sim,
        max_title_similarity=max_title_sim,
        max_hook_similarity=max_hook_sim,
        max_source_containment=max_src_containment,
        overlapping_claims=tuple(overlapping_claims),
        matched_video_ids=tuple(matched_ids),
        reasons=tuple(reasons),
    )


def _first_sentence(text: str) -> str:
    cleaned = normalize_whitespace(text)
    if not cleaned:
        return ""
    match = re.split(r"(?<=[.!?])\s+", cleaned, maxsplit=1)
    return match[0].strip()


def history_entries_from_jobs(jobs: Sequence[object]) -> list[ChannelHistoryEntry]:
    """Build `ChannelHistoryEntry` records from persisted tenant channel `Job` rows for originality checks."""
    entries: list[ChannelHistoryEntry] = []
    for job in jobs:
        job_id = str(getattr(job, "id", ""))
        topic = normalize_whitespace(str(getattr(job, "topic", "") or ""))
        options = getattr(job, "options", None) or {}
        result = getattr(job, "result", None) or {}
        if not isinstance(options, dict):
            options = {}
        if not isinstance(result, dict):
            result = {}

        script_raw = ""
        if isinstance(options.get("script"), str) and options["script"].strip():
            script_raw = options["script"]
        elif isinstance(result.get("script"), str) and result["script"].strip():
            script_raw = result["script"]
        elif isinstance(result.get("script"), dict):
            parts = []
            for key in ("hook", "body", "narration", "text"):
                val = result["script"].get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
            script_raw = " ".join(parts)

        script_body = normalize_whitespace(script_raw) or topic
        hook = ""
        if isinstance(options.get("hook"), str) and options["hook"].strip():
            hook = normalize_whitespace(options["hook"])
        elif isinstance(result.get("hook"), str) and result["hook"].strip():
            hook = normalize_whitespace(result["hook"])
        else:
            hook = _first_sentence(script_body)

        claims: list[str] = []
        research_meta = result.get("research")
        if isinstance(research_meta, dict) and isinstance(research_meta.get("claims"), list):
            for item in research_meta["claims"]:
                if isinstance(item, str) and item.strip():
                    claims.append(normalize_whitespace(item))
                elif isinstance(item, dict):
                    text = item.get("text") or item.get("claim_text") or item.get("statement")
                    if isinstance(text, str) and text.strip():
                        claims.append(normalize_whitespace(text))

        created_at = getattr(job, "created_at", None)
        published_at = created_at.isoformat() if hasattr(created_at, "isoformat") else None
        if not topic and not script_body:
            continue
        entries.append(
            ChannelHistoryEntry(
                video_id=job_id,
                title=topic or hook,
                hook=hook,
                script_body=script_body,
                claims=tuple(claims),
                published_at=published_at,
            )
        )
    return entries
