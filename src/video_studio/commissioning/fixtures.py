"""SYNTHETIC evidence fixtures for the commissioning loop. Nothing here is real channel analytics.

Every item is classified "synthetic" and its source starts with SYNTHETIC_SOURCE, so it cannot be mistaken for an
observed metric. Slice 2+ replaces these with collectors that mint "empirical_channel" items.
"""

SYNTHETIC_SOURCE = "SYNTHETIC FIXTURE (not real channel data)"

# A topic becomes a concept only when at least MIN_SUPPORT evidence items back it.
MIN_SUPPORT = 2

# Editorial templates for the five topics the fixtures may cover. They seed a concept; the operator revises them.
TOPICS: dict[str, dict] = {
    "sharpening": {
        "title": "Sharpening that actually works on a budget",
        "hook": "Your chisel is not dull because it is cheap.",
        "angle": "A hair-shaving chisel edge with under $40 of gear",
        "format": "long-form tutorial",
        "outline": ["Why edges fail", "Budget stone kit", "Freehand vs guide", "Stropping test"],
        "visual_plan": ["Macro shots of the edge before and after", "Overhead bench cam"],
        "asset_requirements": ["macro lens footage", "edge test props"],
        "target_length_seconds": 840,
        "cta": "Download the sharpening checklist",
        "estimated_cost_usd": 120,
    },
    "small_shop": {
        "title": "A full workshop in a one-car garage",
        "hook": "You do not need a bigger garage. You need a different floor plan.",
        "angle": "Every essential tool in 10x20 feet without losing the car",
        "format": "explainer",
        "outline": ["Measure the real footprint", "Mobile bases", "Wall storage", "Workflow loop"],
        "visual_plan": ["Top-down floor plan animation", "Walkthrough of the layout"],
        "asset_requirements": ["floor plan graphic", "garage walkthrough footage"],
        "target_length_seconds": 720,
        "cta": "Get the printable floor plan",
        "estimated_cost_usd": 180,
    },
    "finishing": {
        "title": "Finishes explained: oil, wax, poly",
        "hook": "Most blotchy finishes are decided before the first coat.",
        "angle": "Pick the right finish for any project in two minutes",
        "format": "long-form tutorial",
        "outline": ["Three finish families", "Durability test", "Blotch prevention", "Chooser"],
        "visual_plan": ["Side-by-side test boards", "Scratch and water tests"],
        "asset_requirements": ["test boards", "finish samples"],
        "target_length_seconds": 960,
        "cta": "Use the finish chooser chart",
        "estimated_cost_usd": 90,
    },
    "first_project": {
        "title": "The first project every beginner should build",
        "hook": "This one project teaches six skills in an afternoon.",
        "angle": "A useful bench hook in one afternoon with five hand tools",
        "format": "long-form tutorial",
        "outline": ["Tool list", "Layout", "Sawing to a line", "Glue-up", "Using it"],
        "visual_plan": ["Step-by-step bench cam", "Skill callout graphics"],
        "asset_requirements": ["lumber offcuts", "skill callout graphics"],
        "target_length_seconds": 1080,
        "cta": "Share your bench hook build",
        "estimated_cost_usd": 60,
    },
    "tool_mistakes": {
        "title": "Five tool purchases beginners regret",
        "hook": "I wasted more on tools than on wood my first year.",
        "angle": "Avoid spending $500 on tools you will not use in year one",
        "format": "explainer",
        "outline": ["Regret 1-5", "What to buy instead", "Used-market tips"],
        "visual_plan": ["Tool table reveal", "Price overlay graphics"],
        "asset_requirements": ["owned tools", "price overlay graphics"],
        "target_length_seconds": 660,
        "cta": "Read the starter tool list",
        "estimated_cost_usd": 70,
    },
}


def _item(evidence_id: str, topic_key: str, kind: str, summary: str, signal: int) -> dict:
    return {
        "evidence_id": evidence_id,
        "topic_key": topic_key,
        "classification": "synthetic",
        "kind": kind,
        "source": f"{SYNTHETIC_SOURCE}: {kind}",
        "summary": summary,
        "metric": {"signal_points": signal},
    }


SUFFICIENT_EVIDENCE = [
    _item("ev-s1", "sharpening", "comment_cluster", "Repeated questions about dull chisels", 9),
    _item("ev-s2", "sharpening", "search_intent", "Budget sharpening kit queries", 8),
    _item("ev-s3", "small_shop", "comment_cluster", "Requests for garage layout help", 8),
    _item("ev-s4", "small_shop", "retention_pattern", "Shop-tour segments hold attention", 6),
    _item("ev-s5", "finishing", "comment_cluster", "Blotchy finish complaints", 7),
    _item("ev-s6", "finishing", "search_intent", "Oil vs poly comparison queries", 7),
    _item("ev-s7", "first_project", "comment_cluster", "What should I build first?", 6),
    _item("ev-s8", "first_project", "search_intent", "Easy first woodworking project", 6),
    _item("ev-s9", "tool_mistakes", "comment_cluster", "Regretted tool purchases", 5),
    _item("ev-s10", "tool_mistakes", "search_intent", "Beginner tool list queries", 5),
]

# Two topics reach the minimum; small_shop has one item and must NOT become a concept.
INSUFFICIENT_EVIDENCE = [
    _item("ev-i1", "sharpening", "comment_cluster", "Repeated questions about dull chisels", 9),
    _item("ev-i2", "sharpening", "search_intent", "Budget sharpening kit queries", 8),
    _item("ev-i3", "finishing", "comment_cluster", "Blotchy finish complaints", 7),
    _item("ev-i4", "finishing", "search_intent", "Oil vs poly comparison queries", 7),
    _item("ev-i5", "small_shop", "comment_cluster", "One request for garage layout help", 3),
]

FIXTURES: dict[str, list[dict]] = {
    "synthetic-sufficient": SUFFICIENT_EVIDENCE,
    "synthetic-insufficient": INSUFFICIENT_EVIDENCE,
}


def canonical_item(item: dict) -> dict:
    """The fields that identify an evidence item. Its content_hash is the hash of exactly this dict."""
    return {k: item[k] for k in ("evidence_id", "topic_key", "classification", "kind", "source", "summary", "metric")}
