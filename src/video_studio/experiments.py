"""A/B experiments over video templates: planning variants and summarizing results.

Pure module: no I/O, no clock access. Observations are aggregated per variant key
and a winning variant is declared only when the leading view rate beats the
runner-up with a two-proportion z-test p < 0.05.
"""

import math
from collections.abc import Iterable
from dataclasses import dataclass

VARIANT_KEYS = ("A", "B", "C", "D")
MIN_VARIANTS = 2
MAX_VARIANTS = 4
MIN_IMPRESSIONS_FOR_DECISION = 100
SIGNIFICANCE = 0.05

REASON_INSUFFICIENT = "not enough data"
REASON_NOT_SIGNIFICANT = "no significant difference"


@dataclass(frozen=True)
class Variant:
    """One arm of an experiment: a key plus the template it renders."""

    key: str
    template: str


@dataclass(frozen=True)
class Observation:
    """A single day (or batch) of traffic numbers for one variant."""

    variant: str
    impressions: int
    views: int
    watch_seconds: float
    likes: int


def plan_variants(templates: list[str], valid: Iterable[str]) -> list[Variant]:
    """Turn template ids into A/B/C/D variants, validating against `valid`.

    `templates` are taken in order; duplicates collapse to the first occurrence
    and at least 2 (at most 4) distinct ones are required.
    """
    valid_ids = set(valid)
    seen: dict[str, str] = {}
    for template in templates:
        if template not in valid_ids:
            raise ValueError(
                f"unknown template id {template!r}; valid ids: "
                f"{', '.join(sorted(valid_ids))}"
            )
        if template not in seen:
            seen[template] = ""
    distinct = list(seen)
    if not MIN_VARIANTS <= len(distinct) <= MAX_VARIANTS:
        raise ValueError(
            f"experiments need {MIN_VARIANTS}-{MAX_VARIANTS} distinct templates, "
            f"got {len(distinct)}"
        )
    return [
        Variant(key=key, template=template)
        for key, template in zip(VARIANT_KEYS, distinct, strict=False)
    ]


def _two_proportion_p_value(p1: float, n1: int, p2: float, n2: int) -> tuple[float, float]:
    """Two-sided p-value for p1 (n1) vs p2 (n2) via the normal approximation.

    Uses unpooled standard errors; returns (z, p).
    """
    se = math.sqrt(p1 * (1.0 - p1) / n1 + p2 * (1.0 - p2) / n2)
    if se == 0.0:
        return 0.0, 1.0
    z = (p1 - p2) / se
    # Two-sided p = P(|Z| >= |z|) = 1 - erf(|z| / sqrt(2))
    p_value = math.erfc(abs(z) / math.sqrt(2.0))
    return z, p_value


def _validate_observations(
    variants: list[Variant], observations: Iterable[Observation]
) -> None:
    known = {v.key for v in variants}
    for obs in observations:
        if obs.variant not in known:
            raise ValueError(f"observation for unknown variant {obs.variant!r}")
        if (
            obs.impressions < 0
            or obs.views < 0
            or obs.likes < 0
            or obs.watch_seconds < 0.0
        ):
            raise ValueError(
                f"observation for variant {obs.variant!r} has negative numbers"
            )
        if obs.views > obs.impressions:
            raise ValueError(
                f"observation for variant {obs.variant!r} has views > impressions"
            )
        if obs.likes > obs.views:
            raise ValueError(
                f"observation for variant {obs.variant!r} has likes > views"
            )


def summarize(
    variants: list[Variant], observations: Iterable[Observation]
) -> dict:
    """Aggregate observations per variant and decide a winner by view rate.

    Returns per-variant totals and rates, plus a ``winner`` key that is only set
    when every variant has >= 100 impressions and the leader beats the runner-up
    with z-test p < 0.05 (the ``z`` and ``p`` are reported alongside).
    """
    observations = list(observations)
    _validate_observations(variants, observations)

    totals: dict[str, dict] = {
        v.key: {
            "template": v.template,
            "impressions": 0,
            "views": 0,
            "watch_seconds": 0.0,
            "likes": 0,
        }
        for v in variants
    }
    for obs in observations:
        bucket = totals[obs.variant]
        bucket["impressions"] += obs.impressions
        bucket["views"] += obs.views
        bucket["watch_seconds"] += obs.watch_seconds
        bucket["likes"] += obs.likes

    per_variant: dict[str, dict] = {}
    for key, bucket in totals.items():
        impressions = bucket["impressions"]
        views = bucket["views"]
        per_variant[key] = {
            **bucket,
            "view_rate": views / impressions if impressions else None,
            "avg_watch_s": bucket["watch_seconds"] / views if views else None,
            "like_rate": bucket["likes"] / views if views else None,
        }

    result: dict = {
        "variants": per_variant,
        "winner": None,
        "reason": REASON_NOT_SIGNIFICANT,
    }

    if any(
        per_variant[v.key]["impressions"] < MIN_IMPRESSIONS_FOR_DECISION
        for v in variants
    ):
        result["reason"] = REASON_INSUFFICIENT
        return result

    ranked = sorted(
        (v.key for v in variants),
        key=lambda key: per_variant[key]["view_rate"] or 0.0,
        reverse=True,
    )
    leader, runner_up = ranked[0], ranked[1]
    if leader == runner_up or (
        per_variant[leader]["view_rate"] == per_variant[runner_up]["view_rate"]
    ):
        return result

    z, p = _two_proportion_p_value(
        per_variant[leader]["view_rate"],
        per_variant[leader]["impressions"],
        per_variant[runner_up]["view_rate"],
        per_variant[runner_up]["impressions"],
    )
    result["z"] = z
    result["p"] = p
    if p < SIGNIFICANCE:
        result["winner"] = leader
        result["reason"] = None
    return result


__all__ = [
    "Variant",
    "Observation",
    "plan_variants",
    "summarize",
    "VARIANT_KEYS",
]
