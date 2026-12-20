#!/usr/bin/env python3
"""
niche_research — auto-pick high-RPM topic angles for a channel.

`script_gen` historically picked a topic with ``random.choice(topic_themes)`` —
broad, repetitive, and RPM-blind, and it never honoured the channel's
``duplicate_topic_block_days`` guardrail. This module turns the broad seed
themes into concrete long-tail *angles* people actually search for, filters the
channel's ``forbidden_topics``, drops anything used within the dedup window, and
ranks what's left by a demand + RPM + specificity heuristic.

Discovery is keyless: it uses YouTube's public suggest/autocomplete endpoint, so
the ordering of returned suggestions is itself a popularity signal. No API key,
no scraping of stock from YouTube — just the same autocomplete the search box
shows. Network access is isolated in :func:`youtube_suggest`; everything else is
pure and unit-tested.

Input:  channels/<slug>/config.yml   (content.topic_themes / forbidden_topics,
                                       channel.niche, duplicate_topic_block_days)
State:  channels/<slug>/state/topics.json   ({normalized_topic: iso_timestamp})

Usage:
    ./niche_research.py channels/jung-wisdom/config.yml            # print ranked angles
    ./niche_research.py channels/jung-wisdom/config.yml --top 5
    ./niche_research.py channels/jung-wisdom/config.yml --pick     # print the single best
    ./niche_research.py channels/jung-wisdom/config.yml --pick --record   # + mark it used
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

import monid_client
import topic_demand

ROOT = Path(__file__).resolve().parent

# How many heuristic survivors get measured against Google Trends by default.
# Measurement costs $0.055 a topic, so the free signal does the wide filtering
# and the paid one only settles the shortlist.
DEFAULT_VALIDATE_TOP = 5

# Score weights (tunable). Demand dominates; RPM and specificity refine ties.
W_DEMAND = 1.0
W_RPM = 0.6
W_SPECIFICITY = 0.3

# Long-tail sweet spot: specific enough to rank, broad enough to have an audience.
IDEAL_WORDS_LOW = 4
IDEAL_WORDS_HIGH = 9

# Advertiser-valuable intent terms — a rough proxy for RPM. A topic earns a small
# boost for each distinct term it contains (capped so keyword-stuffed junk can't win).
HIGH_RPM_TERMS = frozenset({
    "money", "wealth", "finance", "financial", "invest", "investing", "income",
    "career", "success", "successful", "productivity", "discipline", "habits",
    "anxiety", "depression", "healing", "therapy", "trauma", "burnout", "stress",
    "relationship", "relationships", "marriage", "divorce", "dating", "love",
    "confidence", "self-esteem", "leadership", "business", "mindset", "purpose",
    "meaning", "fulfillment", "happiness", "motivation", "growth", "transform",
})
RPM_BOOST_CAP = 3   # at most this many distinct terms count


# ---------------------------------------------------------------------------
# Provider (network — keyless YouTube autocomplete)
# ---------------------------------------------------------------------------


def youtube_suggest(seed: str, *, lang: str = "en", timeout: float = 10.0) -> list[str]:
    """Return YouTube autocomplete suggestions for ``seed`` (most-popular first).

    Uses the public ``suggestqueries`` endpoint with the ``firefox`` client,
    which responds with ``[query, [suggestion, ...]]`` JSON. Network/parse
    failures yield an empty list so a single dead seed never aborts research.
    """
    q = urllib.parse.urlencode({"client": "firefox", "ds": "yt", "hl": lang, "q": seed})
    url = f"https://suggestqueries.google.com/complete/search?{q}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="ignore")
        data = json.loads(raw)
    except Exception:
        return []
    if not (isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list)):
        return []
    return [s for s in data[1] if isinstance(s, str) and s.strip()]


# ---------------------------------------------------------------------------
# Pure logic — expansion, filtering, scoring, ranking
# ---------------------------------------------------------------------------


def normalize_topic(topic: str) -> str:
    """Canonical form for dedup/comparison: lowercase, punctuation-stripped, single-spaced."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", topic.lower())).strip()


def expand_topics(suggestions_by_seed: dict[str, list[str]]) -> list[tuple[str, int]]:
    """Flatten per-seed suggestions into ``(topic, rank)`` pairs, deduped by
    normalized form. ``rank`` is the suggestion's best (lowest) position across
    seeds — its strongest popularity signal. First spelling seen wins as display
    text. Seeds themselves are not emitted; only their concrete angles.
    """
    best: dict[str, tuple[str, int]] = {}
    for suggestions in suggestions_by_seed.values():
        # Rank reflects position among *valid* suggestions, so a dropped blank
        # never inflates the popularity signal of the entries after it.
        valid = [s.strip() for s in suggestions if s and s.strip()]
        for rank, sug in enumerate(valid):
            key = normalize_topic(sug)
            if not key:
                continue
            if key not in best or rank < best[key][1]:
                display = best[key][0] if key in best else sug
                best[key] = (display, rank)
    return list(best.values())


def is_forbidden(topic: str, forbidden: list[str]) -> bool:
    """True if any forbidden phrase appears as a whole-word run inside the topic."""
    norm = normalize_topic(topic)
    for bad in forbidden:
        b = normalize_topic(bad)
        if b and re.search(rf"(?:^| ){re.escape(b)}(?: |$)", norm):
            return True
    return False


def rpm_boost(topic: str) -> int:
    """Count distinct advertiser-valuable terms in the topic, capped."""
    words = set(normalize_topic(topic).split())
    return min(len(words & {normalize_topic(t) for t in HIGH_RPM_TERMS}), RPM_BOOST_CAP)


def specificity_score(topic: str) -> float:
    """1.0 for a topic in the long-tail sweet spot, tapering for too short/long."""
    n = len(normalize_topic(topic).split())
    if IDEAL_WORDS_LOW <= n <= IDEAL_WORDS_HIGH:
        return 1.0
    if n < IDEAL_WORDS_LOW:
        return n / IDEAL_WORDS_LOW
    return max(0.0, 1.0 - (n - IDEAL_WORDS_HIGH) * 0.15)


def score_topic(topic: str, rank: int) -> float:
    """Combine demand (suggest rank), RPM proxy, and specificity into one score."""
    demand = 1.0 / (1.0 + rank)                       # rank 0 → 1.0, decays
    rpm = rpm_boost(topic) / RPM_BOOST_CAP            # 0..1
    spec = specificity_score(topic)
    return W_DEMAND * demand + W_RPM * rpm + W_SPECIFICITY * spec


def rank_topics(candidates: list[tuple[str, int]], forbidden: list[str],
                blocked: set[str]) -> list[tuple[str, float]]:
    """Filter forbidden + recently-used candidates, then score-sort descending.

    ``blocked`` is a set of *normalized* topics inside the dedup window. Ties
    break alphabetically so the ordering is deterministic (important for tests).
    """
    scored: list[tuple[str, float]] = []
    for topic, rank in candidates:
        if normalize_topic(topic) in blocked or is_forbidden(topic, forbidden):
            continue
        scored.append((topic, score_topic(topic, rank)))
    scored.sort(key=lambda ts: (-ts[1], ts[0].lower()))
    return scored


# ---------------------------------------------------------------------------
# Topic history state — enforces duplicate_topic_block_days
# ---------------------------------------------------------------------------


def topics_state_path(slug: str) -> Path:
    return ROOT / "channels" / slug / "state" / "topics.json"


def load_used_topics(path: Path) -> dict[str, str]:
    """Load ``{normalized_topic: iso_timestamp}``; tolerate a missing/corrupt file."""
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def blocked_topics(used: dict[str, str], block_days: int, now: dt.datetime) -> set[str]:
    """Normalized topics whose last use is within ``block_days`` of ``now``."""
    if block_days <= 0:
        return set()
    cutoff = now - dt.timedelta(days=block_days)
    out: set[str] = set()
    for topic, ts in used.items():
        try:
            when = dt.datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            continue
        if when >= cutoff:
            out.add(normalize_topic(topic))
    return out


def record_topic(path: Path, topic: str, now: dt.datetime) -> None:
    """Stamp ``topic`` as used at ``now`` (additive; keyed by normalized form)."""
    used = load_used_topics(path)
    used[normalize_topic(topic)] = now.isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(used, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Competitor seeds (optional input from competitor_mine)
# ---------------------------------------------------------------------------


def competitor_state_path(slug: str) -> Path:
    return ROOT / "channels" / slug / "state" / "competitors.json"


def competitor_seeds(slug: str, limit: int = 10) -> list[str]:
    """Outlier titles mined by ``competitor_mine``, as extra expansion seeds.

    These are angles already proven to work in this niche, as opposed to the
    channel's own guesses about itself. Absent or corrupt state is simply no
    extra seeds — running without ``competitor_mine`` must stay normal.
    """
    try:
        data = json.loads(competitor_state_path(slug).read_text())
    except (OSError, json.JSONDecodeError):
        return []
    seeds = data.get("seeds") if isinstance(data, dict) else None
    if not isinstance(seeds, list):
        return []
    return [s for s in seeds if isinstance(s, str) and s.strip()][:limit]


# ---------------------------------------------------------------------------
# Demand validation (optional, paid — see topic_demand)
# ---------------------------------------------------------------------------


def validate_ranked(ranked: list[tuple[str, float]], *, top_n: int = DEFAULT_VALIDATE_TOP,
                    geo: str = topic_demand.DEFAULT_GEO, measurer=topic_demand.measure,
                    call_kwargs: dict | None = None
                    ) -> tuple[list[tuple[str, float]], dict[str, dict], list[str]]:
    """Re-rank the top ``top_n`` heuristic survivors by measured search demand.

    Only the shortlist is measured, because measurement is the expensive part.
    The blend is *additive on the heuristic score*, so the whole list stays on
    one comparable scale and is re-sorted as a whole: measuring a topic can push
    it up, and it can equally push it down below candidates that were never
    measured. That is the point of measuring. A first live run ranked "the
    persona series" second on the free heuristic; Trends put it at demand 23.6
    and falling hard, and it belongs below the unmeasured field, not above it.

    Returns ``(reranked, measurements, errors)``.
    """
    if top_n <= 0 or not ranked:
        return ranked, {}, []
    head = ranked[:top_n]
    measured, errors = measurer([topic for topic, _ in head], geo=geo,
                                call_kwargs=call_kwargs or {})
    rescored = [(topic, topic_demand.blend_score(base, measured.get(topic)))
                for topic, base in ranked]
    rescored.sort(key=lambda ts: (-ts[1], ts[0].lower()))
    return rescored, measured, errors


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def research(channel: dict, *, provider=youtube_suggest, used: dict | None = None,
             now: dt.datetime | None = None,
             extra_seeds: list[str] | None = None) -> list[tuple[str, float]]:
    """Return ranked ``(topic, score)`` angles for a channel config.

    ``extra_seeds`` are additional expansion seeds — in practice the outlier
    titles from ``competitor_mine`` — expanded exactly like the channel's own
    themes.
    """
    content = channel.get("content", {}) or {}
    seeds = content.get("topic_themes", []) or []
    forbidden = content.get("forbidden_topics", []) or []
    niche = (channel.get("channel", {}) or {}).get("niche", "")
    block_days = int(channel.get("duplicate_topic_block_days", 0) or 0)
    now = now or dt.datetime.now()
    used = used if used is not None else {}

    # Query each seed (and the niche, which often surfaces cross-cutting angles).
    suggestions_by_seed: dict[str, list[str]] = {}
    for seed in [*seeds, *(extra_seeds or []), niche]:
        if seed and seed not in suggestions_by_seed:
            suggestions_by_seed[seed] = provider(seed)

    candidates = expand_topics(suggestions_by_seed)
    blocked = blocked_topics(used, block_days, now)
    return rank_topics(candidates, forbidden, blocked)


def pick_best_topic(channel: dict, *, validate: bool = False,
                    use_competitors: bool = False,
                    validate_top: int = DEFAULT_VALIDATE_TOP,
                    **kwargs) -> str | None:
    """The single highest-ranked angle, or ``None`` if research yields nothing.

    ``validate`` and ``use_competitors`` give callers the same two behaviours
    the CLI exposes, so ``script_gen`` and ``pipeline`` do not have to shell out
    to this module to get them. Both are off by default: one costs money and the
    other reads state that may not exist.

    Validation failing is not fatal — :func:`validate_ranked` falls back to the
    free heuristic ordering — so a topic always comes back if research found any.
    """
    slug = (channel.get("channel") or {}).get("slug", "")
    extra = competitor_seeds(slug) if (use_competitors and slug) else None
    ranked = research(channel, extra_seeds=extra, **kwargs)
    if not ranked:
        return None
    if validate:
        state_dir = topics_state_path(slug).parent if slug else None
        call_kwargs = ({"cache_dir": state_dir / "monid_cache",
                        "ledger_path": state_dir / "monid_spend.jsonl"}
                       if state_dir else {})
        ranked, _measured, errors = validate_ranked(ranked, top_n=validate_top,
                                                    call_kwargs=call_kwargs)
        for err in errors:
            print(f"!! demand validation failed for {err}", file=sys.stderr)
    return ranked[0][0] if ranked else None


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--top", type=int, default=10, help="How many ranked angles to print")
    ap.add_argument("--pick", action="store_true", help="Print only the single best angle")
    ap.add_argument("--record", action="store_true",
                    help="Mark the chosen topic used (with --pick) so the dedup window applies")
    ap.add_argument("--validate", action="store_true",
                    help="Measure the shortlist against Google Trends (PAID, ~$0.055/topic)")
    ap.add_argument("--validate-top", type=int, default=DEFAULT_VALIDATE_TOP,
                    help="How many candidates --validate measures")
    ap.add_argument("--geo", default=topic_demand.DEFAULT_GEO,
                    help="ISO-3166 country for demand measurement")
    ap.add_argument("--use-competitors", action="store_true",
                    help="Also expand from competitor_mine outlier titles")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    state_path = topics_state_path(slug)
    now = dt.datetime.now()

    extra = competitor_seeds(slug) if args.use_competitors else []
    if args.use_competitors and not extra:
        print("!! --use-competitors: no mined outliers yet — run ./competitor_mine.py "
              f"channels/{slug}/config.yml --write first", file=sys.stderr)

    ranked = research(channel, used=load_used_topics(state_path), now=now,
                      extra_seeds=extra)
    if not ranked:
        print("!! no topic angles found (provider returned nothing, or all "
              "candidates were forbidden / within the dedup window)")
        return 1

    measured: dict[str, dict] = {}
    if args.validate:
        state_dir = state_path.parent
        ranked, measured, errors = validate_ranked(
            ranked, top_n=args.validate_top, geo=args.geo,
            call_kwargs={"cache_dir": state_dir / "monid_cache",
                         "ledger_path": state_dir / "monid_spend.jsonl"})
        for err in errors:
            print(f"!! demand validation failed for {err}", file=sys.stderr)
        if not measured:
            print("!! no topic could be measured — falling back to the free "
                  "heuristic ranking", file=sys.stderr)

    if args.pick:
        topic = ranked[0][0]
        if args.record:
            record_topic(state_path, topic, now)
            print(f"[niche_research] recorded {topic!r} used at {now.isoformat(timespec='seconds')}")
        print(topic)
        return 0

    print(f"[niche_research] {slug}: top {min(args.top, len(ranked))} of {len(ranked)} angles")
    for i, (topic, score) in enumerate(ranked[:args.top], start=1):
        m = measured.get(topic)
        if m:
            detail = f"  [demand {m['demand']:5.1f}  slope {m['slope']:+.3f}]"
        else:
            detail = "  [unmeasured]" if args.validate else ""
        print(f"  {i:2d}. {score:5.3f}  {topic}{detail}")
    if args.validate and measured:
        spent = monid_client.total_spend(state_path.parent / "monid_spend.jsonl")
        print(f"[niche_research] measured {len(measured)} topic(s); "
              f"channel spend to date ${spent:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
