"""Deterministic editorial planning and inexpensive repetition checks.

Scores describe configured relevance, recency and variety. They are not forecasts
of reach, factual accuracy, sales or editorial quality. All selected copy still
passes the separate source-grounding checks before it can enter the queue.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
import json
import re
import unicodedata
from urllib.parse import urlsplit


_STOP = frozenset("a an and are as at be before by can for from how in into is it its of on or our that the their them these they this to us we what when which with you your".split())
_GENERIC_NICHE = frozenset("practical useful latest news updates update tools tool business owner owners independent operators technical founders audience page everyday daily".split())
_NEGATIONS = frozenset({"not", "no", "never", "without"})
_TERM_VARIANTS = {
    "ai": ("ai", "artificial intelligence"),
    "automation": ("automation", "automate", "automated", "automating"),
    "coding": ("coding", "code", "programming"),
}
_DEFAULT_ANGLES = (
    "what changed and why it matters",
    "one practical takeaway supported by the source",
    "a limitation or trade-off the source explicitly describes",
)
_DEFAULT_PILLARS = (
    {"id": "workflow", "keywords": ["automation", "workflow", "process"],
     "angles": ["one practical workflow takeaway", "a workflow checkpoint supported by the source"]},
    {"id": "tool-update", "keywords": ["feature", "release", "model", "software", "tool"],
     "angles": ["what changed for users", "a supported capability and its limitation"]},
    {"id": "reliable-systems", "keywords": ["test", "security", "reliability", "permission", "evaluation"],
     "angles": ["a reliability check supported by the source", "an explicitly documented trade-off"]},
)


def _normal(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text)).casefold()
    value = re.sub(r"\b(?:don['’]?t|doesn['’]?t|isn['’]?t|aren['’]?t|won['’]?t|can['’]?t)\b", " not ", value)
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def _stem(word: str) -> str:
    # Small, predictable inflection handling; deliberately not a semantic model.
    if len(word) > 5 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _tokens(text: str) -> list[str]:
    return [_stem(word) for word in _normal(text).split() if word not in _STOP]


def _strings(value, limit: int = 40) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(v.strip()[:160] for v in value if isinstance(v, str) and v.strip()))[:limit]


def _object(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _history(rows: list[dict]) -> list[dict]:
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        payload = _object(row.get("payload", row))
        draft = _object(payload.get("draft", payload))
        context = _object(draft.get("_editorial_context"))
        editorial = _object(payload.get("editorial") or draft.get("_editorial_plan")
                            or context.get("editorial_plan") or row.get("editorial"))
        result.append({"headline": str(draft.get("headline", "")),
                       "highlight": str(draft.get("highlight", "")),
                       "source_title": str(draft.get("source_title", "")),
                       "source_url": row.get("source_url") or draft.get("source_url"),
                       "pillar": str(editorial.get("pillar", "")),
                       "angle": str(editorial.get("angle", "")),
                       "at": str(row.get("slot") or row.get("created_at") or row.get("updated_at") or "")})
    return sorted(result, key=lambda r: r["at"], reverse=True)[:200]


def headline_similarity(left: str, right: str) -> float:
    """Catch light rewrites/reordering; preserve changed numbers and negation."""
    a, b = _tokens(left), _tokens(right)
    if not a or not b:
        return 0.0
    if _normal(left) == _normal(right):
        return 1.0
    numbers_a = set(re.findall(r"\d+(?:[.,]\d+)*%?", left))
    numbers_b = set(re.findall(r"\d+(?:[.,]\d+)*%?", right))
    if numbers_a != numbers_b:
        return 0.0
    if (set(a) & _NEGATIONS) != (set(b) & _NEGATIONS):
        return 0.0
    # Extremely short hooks share many generic words; only exact matches qualify.
    if min(len(set(a)), len(set(b))) < 4:
        return 0.0
    set_a, set_b = set(a), set(b)
    jaccard = len(set_a & set_b) / len(set_a | set_b)
    sequence = SequenceMatcher(None, a, b, autojunk=False).ratio()
    return round(max(jaccard, sequence), 4)


def is_near_duplicate(headline: str, highlight: str, recent_posts: list[dict],
                      threshold: float = .82) -> bool:
    """Compare public headline+highlight against recent generated/published copy."""
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not .5 <= threshold <= 1:
        raise ValueError("Duplicate threshold must be between 0.5 and 1")
    candidate = f"{headline} {highlight}".strip()
    return any(headline_similarity(candidate, f"{row['headline']} {row['highlight']}".strip()) >= threshold
               for row in _history(recent_posts))


def _matches(term: str, text: str) -> bool:
    haystack = " ".join(_tokens(text))
    variants = _TERM_VARIANTS.get(_normal(term), (term,))
    return any(needle and f" {needle} " in f" {haystack} "
               for needle in (" ".join(_tokens(v)) for v in variants))


def _pillars(editorial: dict) -> list[dict]:
    values = editorial.get("pillars")
    if not isinstance(values, list) or not values:
        values = list(_DEFAULT_PILLARS)
    result = []
    for value in values[:20]:
        if isinstance(value, str):
            value = {"id": value}
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            continue
        ident = value["id"].strip()[:60]
        if not ident or any(p["id"] == ident for p in result):
            continue
        result.append({"id": ident, "keywords": _strings(value.get("keywords")),
                       "angles": _strings(value.get("angles"), 12) or list(_DEFAULT_ANGLES)})
    return result or [{"id": "editorial", "keywords": [], "angles": list(_DEFAULT_ANGLES)}]


def _rotation(text: str, pillars: list[dict], history: list[dict]) -> tuple[str, str, int]:
    uses = Counter(row["pillar"] for row in history)
    relevant = [(sum(_matches(k, text) for k in p["keywords"]), i, p) for i, p in enumerate(pillars)]
    best_match = max(r[0] for r in relevant)
    eligible = [(i, p) for matches, i, p in relevant if matches == best_match]
    def last_use(pillar):
        return next((i for i, row in enumerate(history) if row["pillar"] == pillar), len(history) + 1)
    _, pillar = min(eligible, key=lambda item: (uses[item[1]["id"]], -last_use(item[1]["id"]), item[0]))
    angle_uses = Counter(row["angle"] for row in history if row["pillar"] == pillar["id"])
    def last_angle(angle):
        return next((i for i, row in enumerate(history) if row["pillar"] == pillar["id"] and row["angle"] == angle), len(history) + 1)
    angle = min(enumerate(pillar["angles"]), key=lambda item: (angle_uses[item[1]], -last_angle(item[1]), item[0]))[1]
    diversity = max(0, 15 - min(uses[pillar["id"]], 5) * 3)
    return pillar["id"], angle, diversity


def discovery_terms(page: dict) -> tuple[list[str], list[str]]:
    """Use the planner's exact vocabulary for the inexpensive feed-title pass."""
    cfg = _object(page.get("editorial"))
    explicit = _strings(cfg.get("keywords"))
    keywords = explicit or _strings(page.get("topic_tags"))
    if not explicit:
        keywords += [word for word in _tokens(page.get("niche", ""))
                     if word not in _GENERIC_NICHE and (len(word) > 2 or word in {"ai", "ml"})]
    return list(dict.fromkeys(keywords))[:40], _strings(cfg.get("exclude_keywords"))


def shortlist_feed_metadata(items: list[dict], page: dict, fetch_budget: int,
                            output_limit: int) -> list[dict]:
    """Prioritize niche-matching titles and sample other titles across feed age.

    Fetches remain bounded by fetch_budget. A small, deliberately distributed
    scouting group allows stories with generic titles but useful article bodies
    to compete, even when the newest articles dominate a busy feed.
    """
    if fetch_budget < 1 or output_limit < 1:
        raise ValueError("Discovery limits must be positive")
    terms, excluded = discovery_terms(page)
    kept = [item for item in items
            if not any(_matches(term, item["title"]) for term in excluded)]
    if not terms:
        return kept[:fetch_budget]

    def relevance(item):
        return sum(_matches(term, item["title"]) for term in terms)

    matched = [item for item in kept if relevance(item)]
    unmatched = [item for item in kept if not relevance(item)]
    # Reserve a few network reads for body-only relevance, even if the title
    # pool is large. Avoid a fixed newest-only window for the unscored pool.
    scout_count = min(len(unmatched), fetch_budget, max(2, output_limit // 3))
    if scout_count == 1:
        scout_indices = [0]
    else:
        scout_indices = [(i * (len(unmatched) - 1)) // (scout_count - 1)
                         for i in range(scout_count)]
    scouted = [unmatched[i] for i in scout_indices]
    picked = {item["url"] for item in scouted}
    # Title relevance is a metadata ordering heuristic, not an evidence score.
    matched.sort(key=lambda item: -relevance(item))
    ordered = scouted + matched
    if len(ordered) < fetch_budget:
        ordered += [item for item in unmatched if item["url"] not in picked]
    return ordered[:fetch_budget]


def plan_candidates(articles: list[dict], page: dict, recent_posts: list[dict],
                    now: datetime | None = None) -> list[dict]:
    """Rank relevant dated articles and attach a traceable owner-configured angle.

    Optional page.editorial keys: keywords, exclude_keywords (title exclusions),
    preferred_domains and pillars[{id, keywords, angles}]. Topic tags and salient
    niche words are the keyword fallback. Recency comes from source timestamps;
    preferences cannot make an off-niche or out-of-date source eligible.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Editorial planning requires a timezone-aware clock")
    now = now.astimezone(timezone.utc)
    cfg = _object(page.get("editorial"))
    keywords, excluded = discovery_terms(page)
    preferences = [d.casefold().rstrip(".") for d in _strings(cfg.get("preferred_domains"))]
    allowed = [d.casefold().rstrip(".") for d in _strings(page.get("allowed_domains"))]
    max_age = int(page.get("source_max_age_days", 14))
    if max_age < 1:
        raise ValueError("Source age limit must be positive")
    history = _history(recent_posts)
    seen_urls = {row["source_url"] for row in history if row["source_url"]}
    pillars = _pillars(cfg)
    result, seen_candidates = [], set()
    for article in articles[:100]:
        if not isinstance(article, dict):
            continue
        url, title, text = (article.get(k, "") for k in ("url", "title", "text"))
        if not all(isinstance(v, str) and v.strip() for v in (url, title, text)):
            continue
        if url in seen_urls or url in seen_candidates:
            continue
        try:
            parsed_url = urlsplit(url)
        except ValueError:
            continue
        host = (parsed_url.hostname or "").casefold().rstrip(".")
        if parsed_url.scheme != "https" or parsed_url.username or parsed_url.password or not host:
            continue
        if allowed and not any(host == d or host.endswith("." + d) for d in allowed):
            continue
        try:
            date = datetime.fromisoformat(str(article.get("published_at", "")).replace("Z", "+00:00"))
            if date.tzinfo is None:
                continue
            age_days = (now - date.astimezone(timezone.utc)).total_seconds() / 86400
        except (TypeError, ValueError, OverflowError):
            continue
        if age_days < 0 or age_days > max_age or any(_matches(k, title) for k in excluded):
            continue
        title_matches = [k for k in keywords if _matches(k, title)]
        body_matches = [k for k in keywords if _matches(k, text[:8000])]
        matched = list(dict.fromkeys(title_matches + body_matches))
        if keywords and not matched:
            continue
        source_titles = [r["source_title"] for r in history if r["source_title"]]
        if any(headline_similarity(title, previous) >= .92 for previous in source_titles):
            continue
        relevance = min(55, (20 if title_matches else 12) + 10 * len(title_matches) + 3 * len(body_matches)) if keywords else 20
        freshness = round(20 * (1 - age_days / max_age), 2)
        source_preference = 10 if any(host == d or host.endswith("." + d) for d in preferences) else 0
        pillar, angle, diversity = _rotation(title + " " + text[:8000], pillars, history)
        breakdown = {"niche_fit": relevance, "freshness": freshness,
                     "source_preference": source_preference, "variety": diversity}
        reasons = [f"Matched configured topics: {', '.join(matched)}" if matched else "No keyword filter configured; writer must establish niche relevance",
                   f"Source age: {age_days:.1f} days", f"Pillar: {pillar}; angle: {angle}"]
        if source_preference:
            reasons.append(f"Owner-preferred source: {host}")
        result.append({"article": article, "editorial": {
            "score": round(sum(breakdown.values()), 2), "score_breakdown": breakdown,
            "reasons": reasons, "pillar": pillar, "angle": angle, "matched_keywords": matched}})
        seen_candidates.add(url)
    return sorted(result, key=lambda item: (-item["editorial"]["score"], item["article"]["url"]))
