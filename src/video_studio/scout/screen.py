"""Transparent, no-model alternative and two independent commercial screens."""

from collections import Counter
from math import log10
from statistics import median

from video_studio.intel.niche_research import normalize_topic
from video_studio.scout.youtube import Suggestion, Video


class Local:
    model = "Local title matching"

    def matches(self, seed: str, videos: list[Video]) -> list[Video]:
        term = normalize_topic(seed)
        matches = [v for v in videos if term and f" {term} " in f" {normalize_topic(v.title)} "]
        if not matches:
            raise ValueError("No matching titles. Try a broader topic.")
        return matches

    def suggest(self, seed: str, videos: list[Video], limit: int) -> list[Suggestion]:
        term = normalize_topic(seed)
        refs = list(range(1, len(videos) + 1))
        effort, format_name, offer, sponsors = (
            "standard",
            "Narrated visual guides",
            "Downloadable checklist",
            "Specialist retailers",
        )
        tokens = set(term.split())
        if tokens & {"iphone", "samsung", "laptop", "camera", "tesla", "gaming", "robot"}:
            effort, format_name, offer, sponsors = (
                "intensive",
                "Product comparisons",
                "Affiliate buying guide",
                "Device and accessory brands",
            )
        elif tokens & {"chess", "bookkeeping", "excel", "accounting", "chatgpt", "software", "dashboard", "ai"}:
            effort, format_name, offer, sponsors = (
                "light",
                "Annotated screen walkthroughs",
                "Practice pack",
                "Software and learning platforms",
            )
        elif tokens & {"cooking", "pizza", "coffee", "recipe", "baking"}:
            format_name, offer, sponsors = "Overhead demonstrations", "Recipe collection", "Kitchen suppliers"
        return [
            Suggestion(
                name=seed,
                refs=refs,
                effort=effort,
                format=format_name,
                offer=offer,
                sponsors=sponsors,
                rationale=f"Test a weekly series answering one practical question about {seed} per episode.",
                workflow="Template captions and chapter cards. Record original examples and manually verify claims.",
                risk="Title matches may be incidental. Verify audience fit, usage rights and buyer interest.",
            )
        ]


def screen(hits: list[Video], hours, cost, plan):
    counts = Counter(v.channel for v in hits)
    dominance = max(counts.values()) / len(hits)
    engagement = [
        100 * (v.likes + v.comments) / v.views
        for v in hits
        if v.views and v.likes is not None and v.comments is not None
    ]
    gains = [
        (v.views - v.first_views) / (v.observed - v.first_seen).days
        for v in hits
        if v.first_seen and v.first_views is not None and v.observed > v.first_seen
    ]
    velocity = [v.views / max(1, (v.observed - v.published.date()).days) for v in hits]
    demand = min(1, log10(1 + median(v.views for v in hits)) / 6)
    signals = min(1, len({v.channel for v in hits if v.sponsor or v.affiliate}) / 5)
    automation = {1.5: 1, 2: 0.6, 4: 0.25}[hours]
    breadth = min(1, len(counts) / 5)

    def scenario(revenue, spend, weights):
        profit = round(revenue - spend, 2)
        margin = profit / revenue if revenue else None
        factors = [demand, 1 - dominance, signals, automation, max(0, margin or 0)]
        return dict(
            revenue=revenue,
            cost=spend,
            profit=profit,
            margin=round(100 * margin, 1) if margin is not None else None,
            rank=round(breadth * sum(w * f for w, f in zip(weights, factors, strict=True)), 1),
        )

    return dict(
        engagement=round(median(engagement), 2) if engagement else None,
        engagement_n=len(engagement),
        daily_gain=round(median(gains), 1) if gains else None,
        growth_n=len(gains),
        daily_views=round(median(velocity), 1),
        concentration=round(100 * dominance, 1),
        automation={1.5: "High", 2: "Moderate", 4: "Low"}[hours],
        owned=scenario(round(plan.receipts + plan.monthly_views * plan.rpm / 1000, 2), cost, [30, 15, 20, 10, 25]),
        managed=scenario(1500, round(cost + plan.hourly * plan.account_hours, 2), [10, 10, 20, 15, 45]),
    )
