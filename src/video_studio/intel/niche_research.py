"""Discover, filter, deduplicate, and rank long-tail topic angles for a tenant's channel.

All expansion, filtering, scoring, and deduplication functions are pure and typed.
High-value (RPM) intent terms, word-count windows, and score weights are supplied by the
caller via :class:`ScoringConfig` or channel configuration rather than hardcoded lists.
State files (used-topic history and competitor outlier seeds) live strictly inside the
caller's tenant directory: ``<data_dir>/tenants/<tenant_id>/intel/channels/<slug>/``.
"""

import json
import re
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from video_studio.intel import topic_demand
from video_studio.intel.providers import (
    AutocompleteProvider,
    DemandProvider,
    OfflineIntelProvider,
    tenant_intel_dir,
)
from video_studio.providers.base import ProviderError


@dataclass(frozen=True)
class ScoringConfig:
    """Caller-configurable weights, word-length sweet spot, and intent terms for topic scoring."""

    w_demand: float = 1.0
    w_rpm: float = 0.6
    w_specificity: float = 0.3
    ideal_words_low: int = 4
    ideal_words_high: int = 9
    long_word_penalty: float = 0.15
    high_value_terms: frozenset[str] = frozenset()
    rpm_boost_cap: int = 3


DEFAULT_SCORING_CONFIG = ScoringConfig()


def normalize_topic(topic: str) -> str:
    """Canonical lowercase, punctuation-stripped, single-spaced form for deduplication."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (topic or "").lower())).strip()


def expand_topics(suggestions_by_seed: Mapping[str, Sequence[str]]) -> list[tuple[str, int]]:
    """Flatten per-seed suggestions into ``(topic, best_rank)`` pairs deduped by normalized text."""
    best: dict[str, tuple[str, int]] = {}
    for suggestions in suggestions_by_seed.values():
        valid = [s.strip() for s in suggestions if isinstance(s, str) and s.strip()]
        for rank, sug in enumerate(valid):
            key = normalize_topic(sug)
            if not key:
                continue
            if key not in best or rank < best[key][1]:
                display = best[key][0] if key in best else sug
                best[key] = (display, rank)
    return list(best.values())


def is_forbidden(topic: str, forbidden: Sequence[str]) -> bool:
    """Return ``True`` if any phrase in ``forbidden`` matches as whole words in ``topic``."""
    norm = normalize_topic(topic)
    if not norm:
        return False
    for bad in forbidden:
        bad_norm = normalize_topic(bad)
        if bad_norm and re.search(rf"(?:^| ){re.escape(bad_norm)}(?: |$)", norm):
            return True
    return False


def rpm_boost(topic: str, high_value_terms: Iterable[str], *, boost_cap: int = 3) -> int:
    """Count distinct ``high_value_terms`` appearing in ``topic``, capped at ``boost_cap``."""
    if boost_cap <= 0:
        return 0
    words = set(normalize_topic(topic).split())
    if not words:
        return 0
    target_terms = {normalize_topic(t) for t in high_value_terms if normalize_topic(t)}
    matched = sum(1 for term in target_terms if (term in words if " " not in term else is_forbidden(topic, [term])))
    return min(matched, boost_cap)


def specificity_score(
    topic: str,
    *,
    ideal_low: int = 4,
    ideal_high: int = 9,
    long_penalty: float = 0.15,
) -> float:
    """Return ``1.0`` inside ``[ideal_low, ideal_high]`` words, tapering outside it."""
    if ideal_low <= 0 or ideal_high < ideal_low:
        raise ValueError("ideal word bounds must satisfy 0 < ideal_low <= ideal_high")
    n = len(normalize_topic(topic).split())
    if n == 0:
        return 0.0
    if ideal_low <= n <= ideal_high:
        return 1.0
    if n < ideal_low:
        return n / ideal_low
    return max(0.0, 1.0 - (n - ideal_high) * long_penalty)


def score_topic(
    topic: str,
    rank: int,
    *,
    scoring: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> float:
    """Combine autocomplete rank, caller-supplied intent terms, and specificity into one score."""
    demand = 1.0 / (1.0 + max(0, rank))
    rpm = (
        rpm_boost(topic, scoring.high_value_terms, boost_cap=scoring.rpm_boost_cap) / scoring.rpm_boost_cap
        if scoring.rpm_boost_cap > 0 and scoring.high_value_terms
        else 0.0
    )
    spec = specificity_score(
        topic,
        ideal_low=scoring.ideal_words_low,
        ideal_high=scoring.ideal_words_high,
        long_penalty=scoring.long_word_penalty,
    )
    return scoring.w_demand * demand + scoring.w_rpm * rpm + scoring.w_specificity * spec


def rank_topics(
    candidates: Sequence[tuple[str, int]],
    forbidden: Sequence[str] = (),
    blocked: Set[str] = frozenset(),
    *,
    scoring: ScoringConfig = DEFAULT_SCORING_CONFIG,
) -> list[tuple[str, float]]:
    """Filter forbidden and recently used topics, then sort by descending score (ties alphabetical)."""
    normalized_blocked = {normalize_topic(item) for item in blocked}
    scored: list[tuple[str, float]] = []
    for topic, rank in candidates:
        norm = normalize_topic(topic)
        if not norm or norm in normalized_blocked or is_forbidden(topic, forbidden):
            continue
        scored.append((topic, score_topic(topic, rank, scoring=scoring)))
    scored.sort(key=lambda pair: (-pair[1], pair[0].lower()))
    return scored


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def blocked_topics(used: Mapping[str, str], block_days: int, now: datetime) -> set[str]:
    """Return normalized topics whose recorded timestamp is within ``block_days`` of ``now``."""
    if block_days <= 0:
        return set()
    cutoff = _as_utc(now) - timedelta(days=block_days)
    out: set[str] = set()
    for topic, ts in used.items():
        try:
            when = _as_utc(datetime.fromisoformat(str(ts)))
        except (TypeError, ValueError):
            continue
        if when >= cutoff:
            norm = normalize_topic(topic)
            if norm:
                out.add(norm)
    return out


# ---------------------------------------------------------------------------
# Tenant-scoped state persistence
# ---------------------------------------------------------------------------


def topics_state_path(data_dir: Path, tenant_id: uuid.UUID, channel_slug: str) -> Path:
    """Tenant-scoped path for a channel's used-topic history."""
    return tenant_intel_dir(data_dir, tenant_id, "channels", channel_slug) / "topics.json"


def load_used_topics(data_dir: Path, tenant_id: uuid.UUID, channel_slug: str) -> dict[str, str]:
    """Load ``{normalized_topic: iso_timestamp}`` for ``(tenant_id, channel_slug)``."""
    path = topics_state_path(data_dir, tenant_id, channel_slug)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, json.JSONDecodeError):
        return {}


def record_topic(
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_slug: str,
    topic: str,
    now: datetime,
) -> Path:
    """Record ``topic`` as used at ``now`` under the tenant's channel state."""
    norm = normalize_topic(topic)
    if not norm:
        raise ValueError("topic must contain at least one alphanumeric character")
    path = topics_state_path(data_dir, tenant_id, channel_slug)
    used = load_used_topics(data_dir, tenant_id, channel_slug)
    used[norm] = _as_utc(now).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(used, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def competitor_state_path(data_dir: Path, tenant_id: uuid.UUID, channel_slug: str) -> Path:
    """Tenant-scoped path for mined competitor seed titles."""
    return tenant_intel_dir(data_dir, tenant_id, "channels", channel_slug) / "competitors.json"


def save_competitor_seeds(
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_slug: str,
    seeds: Sequence[str],
) -> Path:
    """Persist outlier competitor titles for ``(tenant_id, channel_slug)``."""
    path = competitor_state_path(data_dir, tenant_id, channel_slug)
    clean = [s.strip() for s in seeds if isinstance(s, str) and s.strip()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"seeds": clean}, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def competitor_seeds(
    data_dir: Path,
    tenant_id: uuid.UUID,
    channel_slug: str,
    *,
    limit: int = 10,
) -> list[str]:
    """Read up to ``limit`` competitor outlier seeds for ``(tenant_id, channel_slug)``."""
    if limit <= 0:
        return []
    path = competitor_state_path(data_dir, tenant_id, channel_slug)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    seeds = raw.get("seeds") if isinstance(raw, dict) else None
    if not isinstance(seeds, list):
        return []
    return [s.strip() for s in seeds if isinstance(s, str) and s.strip()][:limit]


# ---------------------------------------------------------------------------
# Orchestration and opt-in paid validation
# ---------------------------------------------------------------------------


def _scoring_from_channel(channel: Mapping[str, Any], override: ScoringConfig | None) -> ScoringConfig:
    if override is not None:
        return override
    content = channel.get("content")
    content_map = content if isinstance(content, Mapping) else {}
    raw_terms: Collection[str] = content_map.get("high_value_terms") or content_map.get("rpm_terms") or ()
    terms = frozenset(str(t) for t in raw_terms if isinstance(t, str) and t.strip())
    scoring_raw = channel.get("scoring")
    if not isinstance(scoring_raw, Mapping):
        return ScoringConfig(high_value_terms=terms)
    return ScoringConfig(
        w_demand=float(scoring_raw.get("w_demand", 1.0)),
        w_rpm=float(scoring_raw.get("w_rpm", 0.6)),
        w_specificity=float(scoring_raw.get("w_specificity", 0.3)),
        ideal_words_low=int(scoring_raw.get("ideal_words_low", 4)),
        ideal_words_high=int(scoring_raw.get("ideal_words_high", 9)),
        long_word_penalty=float(scoring_raw.get("long_word_penalty", 0.15)),
        high_value_terms=terms,
        rpm_boost_cap=int(scoring_raw.get("rpm_boost_cap", 3)),
    )


def validate_ranked(
    ranked: Sequence[tuple[str, float]],
    *,
    top_n: int = 5,
    geo: str = topic_demand.DEFAULT_GEO,
    timeframe: str = topic_demand.DEFAULT_TIMEFRAME,
    demand_provider: DemandProvider,
    demand_config: topic_demand.DemandConfig = topic_demand.DEFAULT_DEMAND_CONFIG,
    data_dir: Path | None = None,
    tenant_id: uuid.UUID | None = None,
    degrade_on_error: bool = False,
) -> tuple[list[tuple[str, float]], dict[str, dict[str, Any]], list[str]]:
    """Re-rank the top ``top_n`` candidates using measured search demand from ``demand_provider``."""
    if top_n <= 0 or not ranked:
        return list(ranked), {}, []
    shortlist = [topic for topic, _ in ranked[:top_n]]
    measured, errors = topic_demand.measure_topics(
        shortlist,
        provider=demand_provider,
        geo=geo,
        timeframe=timeframe,
        config=demand_config,
        data_dir=data_dir,
        tenant_id=tenant_id,
        degrade_on_error=degrade_on_error,
    )
    rescored = [
        (
            topic,
            topic_demand.blend_score(
                base,
                measured.get(topic),
                w_demand=demand_config.w_demand,
                w_slope=demand_config.w_slope,
                demand_scale=demand_config.demand_scale,
            ),
        )
        for topic, base in ranked
    ]
    rescored.sort(key=lambda pair: (-pair[1], pair[0].lower()))
    return rescored, measured, errors


def research_niche(
    channel: Mapping[str, Any],
    *,
    provider: AutocompleteProvider | None = None,
    used: Mapping[str, str] | None = None,
    now: datetime | None = None,
    extra_seeds: Sequence[str] | None = None,
    scoring: ScoringConfig | None = None,
    lang: str = "en",
) -> list[tuple[str, float]]:
    """Expand channel seeds via ``provider``, filter forbidden/recent topics, and return ranked pairs."""
    active_provider = provider if provider is not None else OfflineIntelProvider()
    content = channel.get("content") if isinstance(channel.get("content"), Mapping) else {}
    ch_meta = channel.get("channel") if isinstance(channel.get("channel"), Mapping) else {}

    seeds = [str(s) for s in (content.get("topic_themes") or []) if isinstance(s, str) and s.strip()]
    forbidden = [str(f) for f in (content.get("forbidden_topics") or []) if isinstance(f, str) and f.strip()]
    niche = str(ch_meta.get("niche") or "").strip()
    block_days = int(channel.get("duplicate_topic_block_days") or 0)
    clock = _as_utc(now) if now is not None else datetime.now(UTC)
    used_map = used if used is not None else {}

    suggestions_by_seed: dict[str, list[str]] = {}
    for seed in [*seeds, *(extra_seeds or []), niche]:
        clean = seed.strip()
        if clean and clean not in suggestions_by_seed:
            suggestions_by_seed[clean] = active_provider.suggest(clean, lang=lang)

    candidates = expand_topics(suggestions_by_seed)
    blocked = blocked_topics(used_map, block_days, clock)
    cfg = _scoring_from_channel(channel, scoring)
    return rank_topics(candidates, forbidden=forbidden, blocked=blocked, scoring=cfg)


def pick_best_topic(
    channel: Mapping[str, Any],
    *,
    provider: AutocompleteProvider | None = None,
    demand_provider: DemandProvider | None = None,
    validate_demand: bool = False,
    validate_top: int = 5,
    geo: str = topic_demand.DEFAULT_GEO,
    use_competitors: bool = False,
    data_dir: Path | None = None,
    tenant_id: uuid.UUID | None = None,
    used: Mapping[str, str] | None = None,
    now: datetime | None = None,
    scoring: ScoringConfig | None = None,
    degrade_on_demand_error: bool = False,
) -> str | None:
    """Return the highest-ranked topic angle for ``channel``, or ``None`` if none survive filtering.

    Paid demand validation (``validate_demand=True``) is strictly opt-in and requires a ``demand_provider``.
    """
    ch_meta = channel.get("channel") if isinstance(channel.get("channel"), Mapping) else {}
    slug = str(ch_meta.get("slug") or "").strip()

    extra: list[str] = []
    if use_competitors:
        if data_dir is None or tenant_id is None:
            raise ValueError("use_competitors=True requires both data_dir and tenant_id")
        if slug:
            extra = competitor_seeds(data_dir, tenant_id, slug)

    if used is None and data_dir is not None and tenant_id is not None and slug:
        used = load_used_topics(data_dir, tenant_id, slug)

    ranked = research_niche(
        channel,
        provider=provider,
        used=used,
        now=now,
        extra_seeds=extra,
        scoring=scoring,
    )
    if not ranked:
        return None

    if validate_demand:
        if demand_provider is None:
            raise ProviderError(
                "validate_demand=True requires an explicit demand_provider",
                retryable=False,
            )
        ranked, _measured, _errors = validate_ranked(
            ranked,
            top_n=validate_top,
            geo=geo,
            demand_provider=demand_provider,
            data_dir=data_dir,
            tenant_id=tenant_id,
            degrade_on_error=degrade_on_demand_error,
        )

    return ranked[0][0] if ranked else None
