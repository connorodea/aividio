#!/usr/bin/env python3
"""
topic_demand — measure whether anyone is actually searching for a topic.

``niche_research`` ranks candidate angles by their position in YouTube's
autocomplete. Position is a proxy for popularity, not a measurement of it: a
dying topic and a breaking one can sit at the same rank, and nothing in that
signal says which way either is moving. This module adds the measurement, from
Google Trends via Monid's ``api.kadec0.xyz /v1/trend`` endpoint.

Two numbers come out of a trend series:

``demand``  the recent level, 0-100, averaged over the last few complete buckets.
``slope``   the direction, as the fractional change across the fitted window.
            +0.25 means the series is running about a quarter higher at the end
            of the window than the start. Rising beats flat beats falling.

**Partial buckets are excluded, and that is not a detail.** Google Trends closes
the final bucket at "now", so the newest point covers a part-week and always
reads low — a live series for "shadow work" ended 50, 50, 43(partial). Averaging
that point in makes every topic on earth look like it is declining.

At $0.055/call this is the most expensive stage in the pipeline per unit of work,
so it runs only against candidates that already survived the free heuristic, and
results are cached hard (a weekly-bucketed series does not change hourly).

Usage:
    ./topic_demand.py "shadow work" "individuation" --geo US
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import monid_client

PROVIDER = "api.kadec0.xyz"
TREND_ENDPOINT = "/v1/trend"
RELATED_QUERIES_ENDPOINT = "/v1/related-queries"

DEFAULT_GEO = "US"
DEFAULT_TIMEFRAME = "past_12_months"

# p50 is ~10s and p95 ~16s on this endpoint; 45s leaves headroom without letting
# one slow keyword stall a whole validation pass.
WAIT_S = 45

# A weekly series gains one bucket a week. Re-fetching it nightly is the single
# easiest way to burn the balance for nothing.
CACHE_TTL_S = 3 * 24 * 3600

DEMAND_WINDOW = 8    # buckets averaged for the "recent level"
SLOPE_WINDOW = 12    # buckets fitted for direction

# Blend weights. Demand dominates; direction refines. Both are applied on top of
# the existing heuristic score rather than replacing it — the heuristic still
# encodes RPM and long-tail specificity, which Trends knows nothing about.
W_DEMAND = 1.2
W_SLOPE = 0.5


# ---------------------------------------------------------------------------
# Providers (network, injectable)
# ---------------------------------------------------------------------------


def fetch_trend(keyword: str, *, geo: str = DEFAULT_GEO,
                timeframe: str = DEFAULT_TIMEFRAME, **call_kw) -> dict:
    """The trend item for one keyword. Raises :class:`monid_client.MonidError`."""
    call_kw.setdefault("wait_s", WAIT_S)
    call_kw.setdefault("ttl_s", CACHE_TTL_S)
    output = monid_client.call(
        PROVIDER, TREND_ENDPOINT,
        query={"keyword": keyword, "geo": geo, "timeframe": timeframe}, **call_kw)
    return first_item(output)


def fetch_related_queries(keyword: str, *, geo: str = DEFAULT_GEO, **call_kw) -> list[str]:
    """Related search queries for one keyword — adjacent long-tail angles."""
    call_kw.setdefault("wait_s", WAIT_S)
    call_kw.setdefault("ttl_s", CACHE_TTL_S)
    output = monid_client.call(
        PROVIDER, RELATED_QUERIES_ENDPOINT,
        query={"keyword": keyword, "geo": geo}, **call_kw)
    return related_terms(first_item(output))


# ---------------------------------------------------------------------------
# Payload shaping (pure)
# ---------------------------------------------------------------------------


def first_item(output) -> dict:
    """The single result out of an ``{"count": n, "items": [...]}`` payload."""
    if isinstance(output, dict):
        items = output.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            return items[0]
        if "series" in output or "queries" in output:      # already unwrapped
            return output
    return {}


def series_values(item: dict, *, include_partial: bool = False) -> list[float]:
    """Numeric series values, dropping partial buckets unless asked for.

    The trailing partial bucket covers a fraction of its period and always reads
    low; including it biases every slope negative. See the module docstring.
    """
    series = (item or {}).get("series")
    if not isinstance(series, list):
        return []
    values: list[float] = []
    for point in series:
        if not isinstance(point, dict):
            continue
        if point.get("partial") and not include_partial:
            continue
        try:
            values.append(float(point["value"]))
        except (KeyError, TypeError, ValueError):
            continue
    return values


def related_terms(item: dict) -> list[str]:
    """Query strings out of a related-queries item, tolerating shape drift."""
    for key in ("queries", "related", "items", "results"):
        value = (item or {}).get(key)
        if isinstance(value, list):
            out = []
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    out.append(entry.strip())
                elif isinstance(entry, dict):
                    text = entry.get("query") or entry.get("title") or entry.get("keyword")
                    if isinstance(text, str) and text.strip():
                        out.append(text.strip())
            return out
    return []


# ---------------------------------------------------------------------------
# Scoring (pure)
# ---------------------------------------------------------------------------


def demand_score(values: list[float], window: int = DEMAND_WINDOW) -> float:
    """Mean of the last ``window`` complete buckets, 0-100. 0.0 on no data."""
    if not values:
        return 0.0
    tail = values[-window:]
    return sum(tail) / len(tail)


def trend_slope(values: list[float], window: int = SLOPE_WINDOW) -> float:
    """Fractional change across the fitted window, clamped to [-1, 1].

    A least-squares fit over the last ``window`` buckets, expressed relative to
    the window's own mean so a topic at index 5 and one at index 80 are directly
    comparable. Fewer than two points, or a flat-zero series, is 0.0 — unknown
    direction must read as neutral, never as decline.
    """
    tail = values[-window:]
    n = len(tail)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2
    mean_y = sum(tail) / n
    if mean_y <= 0:
        return 0.0
    denominator = sum((i - mean_x) ** 2 for i in range(n))
    if denominator == 0:
        return 0.0
    numerator = sum((i - mean_x) * (y - mean_y) for i, y in enumerate(tail))
    change_over_window = (numerator / denominator) * (n - 1)
    return max(-1.0, min(1.0, change_over_window / mean_y))


def metrics(item: dict) -> dict:
    """``demand`` / ``slope`` / provenance for one trend item."""
    values = series_values(item)
    return {
        "demand": round(demand_score(values), 1),
        "slope": round(trend_slope(values), 3),
        "buckets": len(values),
        "granularity": (item or {}).get("granularity"),
        "stale": bool((item or {}).get("stale")),
    }


def blend_score(base: float, measured: dict | None,
                w_demand: float = W_DEMAND, w_slope: float = W_SLOPE) -> float:
    """Combine the free heuristic score with measured demand and direction.

    ``None`` (the keyword could not be measured) returns ``base`` unchanged, so a
    failed lookup neither promotes nor demotes a candidate — it just leaves it
    ranked the way the free signal ranked it.
    """
    if not measured:
        return base
    demand = max(0.0, min(100.0, float(measured.get("demand") or 0.0))) / 100.0
    slope = max(-1.0, min(1.0, float(measured.get("slope") or 0.0)))
    return base + w_demand * demand + w_slope * slope


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def measure(topics: list[str], *, geo: str = DEFAULT_GEO,
            timeframe: str = DEFAULT_TIMEFRAME, provider=fetch_trend,
            call_kwargs: dict | None = None) -> tuple[dict[str, dict], list[str]]:
    """Measure each topic. Returns ``({topic: metrics}, errors)``.

    A topic that cannot be measured is simply absent from the mapping rather
    than present with zeros: absent means "unknown", and :func:`blend_score`
    leaves unknowns alone. Zeros would actively demote them.
    """
    call_kwargs = call_kwargs or {}
    measured: dict[str, dict] = {}
    errors: list[str] = []
    for topic in topics:
        try:
            item = provider(topic, geo=geo, timeframe=timeframe, **call_kwargs)
        except monid_client.MonidError as exc:
            errors.append(f"{topic!r}: {exc}")
            continue
        got = metrics(item)
        if got["buckets"]:
            measured[topic] = got
        else:
            errors.append(f"{topic!r}: trend series was empty")
    return measured, errors


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("topics", nargs="+")
    ap.add_argument("--geo", default=DEFAULT_GEO)
    ap.add_argument("--timeframe", default=DEFAULT_TIMEFRAME)
    ap.add_argument("--cache-dir", type=Path, default=None)
    args = ap.parse_args()

    call_kwargs = {"cache_dir": args.cache_dir} if args.cache_dir else {}
    measured, errors = measure(args.topics, geo=args.geo, timeframe=args.timeframe,
                               call_kwargs=call_kwargs)
    for err in errors:
        print(f"!! {err}", file=sys.stderr)
    if not measured:
        return 1
    print(f"[topic_demand] {args.geo} / {args.timeframe}")
    for topic, m in sorted(measured.items(), key=lambda kv: -kv[1]["demand"]):
        arrow = "up " if m["slope"] > 0.05 else ("down" if m["slope"] < -0.05 else "flat")
        print(f"  {m['demand']:5.1f}  {arrow} {m['slope']:+.3f}  "
              f"({m['buckets']} {m['granularity']} buckets)  {topic}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
