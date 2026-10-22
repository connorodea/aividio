"""Turn finished A/B experiments into a per-tenant template recommendation.

Pure functions over plain data: no I/O, no clock access. Evidence comes from
``experiments.summarize``: only experiments that declared a winner count, and
their evidence decays exponentially with age (weight ``0.5 ** (age / half_life)``).
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from . import experiments

CONFIDENCE_NONE = "none"
CONFIDENCE_LOW = "low"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_HIGH = "high"

LOW_WEIGHT = 1.0
MEDIUM_WEIGHT = 2.5

SECONDS_PER_DAY = 86400.0

REASON_NO_EVIDENCE = "no significant experiments yet"


@dataclass(frozen=True)
class ExperimentResult:
    """One finished experiment: its variants, raw observations and metadata."""

    experiment_id: str
    finished_at: datetime
    variants: dict[str, str]
    observations: list[experiments.Observation]


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _age_days(finished_at: datetime, now: datetime) -> float:
    return (now - finished_at).total_seconds() / SECONDS_PER_DAY


def _decay(age_days: float, half_life_days: float) -> float:
    if half_life_days <= 0.0:
        raise ValueError("half_life_days must be positive")
    return math.pow(0.5, age_days / half_life_days)


def _empty_score() -> dict:
    return {
        "win_weight": 0.0,
        "wins": 0,
        "tried": 0,
        "impressions": 0,
        "views": 0,
        "experiments": 0,
    }


def _confidence(total_weight: float) -> str:
    if total_weight <= LOW_WEIGHT:
        return CONFIDENCE_LOW
    if total_weight <= MEDIUM_WEIGHT:
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_HIGH


def recommend(
    results: list[ExperimentResult],
    templates: Iterable[str],
    default: str,
    now: datetime,
    half_life_days: float = 30.0,
) -> dict:
    """Rank templates by decayed win weight from significant experiments.

    Every experiment contributes pooled views/impressions to the templates it
    tested (winner or not); only experiments whose summary declared a winner
    add win weight to that winner's template and a ``tried`` marker to its
    losers. The recommendation is the highest-weight template, ties broken by
    pooled view rate then by template id.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    scores: dict[str, dict] = {t: _empty_score() for t in sorted(set(templates))}
    total_evidence_weight = 0.0

    for result in results:
        # Keep only variants whose template id is in the tenant's catalog.
        variant_map = {
            key: template
            for key, template in result.variants.items()
            if template in scores
        }
        obs = [o for o in result.observations if o.variant in variant_map]
        if not variant_map or not obs:
            continue

        for observation in obs:
            bucket = scores[variant_map[observation.variant]]
            bucket["impressions"] += observation.impressions
            bucket["views"] += observation.views
        for template in {variant_map[o.variant] for o in obs}:
            scores[template]["experiments"] += 1

        # A template removed from the catalog can leave one comparable variant: no winner to declare.
        if len(variant_map) < 2:
            continue
        variants = [
            experiments.Variant(key=key, template=template)
            for key, template in variant_map.items()
        ]
        summary = experiments.summarize(variants, obs)
        winner = summary.get("winner")
        if winner is None:
            continue

        age_days = _age_days(_as_utc(result.finished_at), now)
        weight = _decay(age_days, half_life_days)
        winning_template = variant_map[winner]
        scores[winning_template]["win_weight"] += weight
        scores[winning_template]["wins"] += 1
        total_evidence_weight += weight
        for key, template in variant_map.items():
            if key != winner:
                scores[template]["tried"] += 1

    for bucket in scores.values():
        impressions = bucket["impressions"]
        bucket["pooled_view_rate"] = (
            bucket["views"] / impressions if impressions else None
        )

    output: dict = {
        "template": default,
        "confidence": CONFIDENCE_NONE,
        "reason": REASON_NO_EVIDENCE,
        "scores": scores,
    }

    if total_evidence_weight == 0.0:
        return output

    ranked = sorted(
        scores,
        key=lambda template: (
            -scores[template]["win_weight"],
            -(scores[template]["pooled_view_rate"] or 0.0),
            template,
        ),
    )
    best = ranked[0]
    output["template"] = best
    output["confidence"] = _confidence(total_evidence_weight)
    output["reason"] = None
    return output


__all__ = ["ExperimentResult", "recommend"]
