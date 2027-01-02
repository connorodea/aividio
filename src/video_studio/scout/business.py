"""Independent commercial screens and public interest comparables for Scout."""

import csv
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, PositiveInt, TypeAdapter

from video_studio.intel.niche_research import normalize_topic
from video_studio.intel.topic_demand import demand_score
from video_studio.scout.collection import Interest, source
from video_studio.scout.niches import Evidence, ScoutReport

Rating = Annotated[int, Field(ge=1, le=5)]
Model = Literal["owned", "managed"]
Factor = Literal["ads", "sponsor", "affiliate", "automation", "life", "headroom", "economy", "fit"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True, str_min_length=1)


class Candidate(Strict):
    article: str
    niche: str
    buyer: str
    offer: str
    hook: str
    risk: str
    ads: Rating
    sponsor: Rating
    affiliate: Rating
    fit: Rating
    automation: Rating
    life: Rating
    saturation: Rating
    hours: PositiveFloat


class Assumptions(Strict):
    videos: PositiveInt
    hourly: PositiveFloat
    assets_per_video: NonNegativeFloat
    overhead: NonNegativeFloat
    account_hours: NonNegativeFloat
    fee: PositiveFloat
    owned_budget: PositiveFloat
    owned_receipts: tuple[NonNegativeFloat, NonNegativeFloat, NonNegativeFloat]
    labor_stress: float = Field(gt=1)
    owned: dict[Factor, NonNegativeFloat]
    managed: dict[Factor, NonNegativeFloat]


def candidates(folder: Path) -> list[Candidate]:
    with (folder / "candidates.csv").open(encoding="utf8", newline="") as f:
        rows = [Candidate.model_validate(row) for row in csv.DictReader(f)]
    names = {normalize_topic(c.niche) for c in rows}
    if not rows or "" in names or len(names) != len(rows) or len({c.article for c in rows}) != len(rows):
        raise ValueError("Supply distinct niches and articles")
    return rows


def observations(folder: Path, rows: list[Candidate]) -> dict[str, Interest]:
    data = TypeAdapter(dict[str, Interest]).validate_json((folder / "interest.json").read_bytes())
    if set(data) != {r.article for r in rows} or len({x.start for x in data.values()}) != 1:
        raise ValueError("Match each article to a common 24-month observation window")
    return data


def evidence(data: dict[str, Interest]) -> list[Evidence]:
    return [
        Evidence(
            id=a,
            title=a.replace("_", " "),
            url=source(a, d.start),
            text=f"English Wikipedia monthly views from {d.start}, collected {d.collected}: {d.views}",
        )
        for a, d in data.items()
    ]


def analogues(data: dict[str, Interest]) -> dict[str, str]:
    """One-nearest-neighbor retrieval on centered log monthly traffic."""
    keys = sorted(data)
    if len(keys) < 2:
        return {}
    x = np.log1p(np.array([data[k].views for k in keys], dtype=float))
    x -= x.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(x, axis=1)
    x /= np.maximum(norms[:, None], 1e-10)
    similarity = x @ x.T
    np.fill_diagonal(similarity, -1)
    return {k: keys[j] for i, k in enumerate(keys) if similarity[i, j := int(similarity[i].argmax())] > 0}


def discover(rows: list[Candidate], ideas: ScoutReport) -> list[Candidate]:
    """Screen AI variants against the parent assumptions of their single cited topic."""
    by_article = {c.article: c for c in rows}
    seen = {normalize_topic(c.niche) for c in rows}
    result = []
    for idea in ideas.niches:
        ids = {e.id for e in idea.evidence}
        name = normalize_topic(idea.name)
        if not name or name in seen or len(ids) != 1 or not ids <= by_article.keys():
            continue
        parent = by_article[ids.pop()]
        result.append(parent.model_copy(update={"niche": idea.name, "hook": idea.format or parent.hook}))
        seen.add(name)
    return result


def cost(c: Candidate, p: Assumptions, model: Model, stress: float = 1) -> float:
    labor = c.hours * p.videos + (p.account_hours if model == "managed" else 0)
    return round(p.overhead + p.videos * p.assets_per_video + labor * p.hourly * stress, 2)


def score(c: Candidate, p: Assumptions, model: Model, stress: float = 1) -> float:
    weights = p.owned if model == "owned" else p.managed
    if not sum(weights.values()):
        raise ValueError("Each model needs positive total weight")
    factors = {k: (v - 1) / 4 for k, v in c.model_dump().items() if isinstance(v, int)}
    factors["headroom"] = 1 - factors["saturation"]
    # An independent cost ceiling for owned channels keeps service pricing out of their rank.
    ceiling = p.owned_budget if model == "owned" else p.fee
    factors["economy"] = max(0, 1 - cost(c, p, model, stress) / ceiling)
    return round(100 * sum(factors[k] * w for k, w in weights.items()) / sum(weights.values()), 2)


def rank(rows: list[Candidate], p: Assumptions, model: Model, stress: float = 1) -> list[Candidate]:
    return sorted(rows, key=lambda c: (-score(c, p, model, stress), cost(c, p, model, stress), c.niche))


def audience(d: Interest) -> tuple[float, str]:
    previous = demand_score(d.views[:12], window=12)
    current = demand_score(d.views, window=12)
    return current, f"{current / previous - 1:+.1%}" if previous else "unknown"
