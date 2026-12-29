#!/usr/bin/env python3
"""
benchmarks — measure our videos against the niche, not against nothing.

``aividio/analytics`` reports our own numbers. "300 views" means nothing without
the cohort: 300 views on a three-day-old video in a niche whose median is 180 is
a win, and in a niche whose median is 9,000 it is a rout. This module fetches
both sides through the same endpoint and writes one append-only row per run to
``channels/<slug>/state/benchmarks.jsonl``.

**Comparisons are age-matched, and they have to be.** Views accumulate, so a
90-day-old video of ours will out-total a 3-day-old rival no matter how badly it
is doing. Every number here is views-per-day, and every comparison is made
inside an age bucket, against the cohort's median *for that bucket*.

The cohort baseline is recorded even when we have published nothing yet. A
channel with no videos still benefits from knowing the number it has to beat —
that is the target, and it is the first thing worth knowing about a niche.

Input:  channels/<slug>/config.yml  (channel.youtube_channel_id, competitors.*)
Output: channels/<slug>/state/benchmarks.jsonl   (one row per run, append-only)

Usage:
    ./benchmarks.py channels/jung-wisdom/config.yml            # print, don't record
    ./benchmarks.py channels/jung-wisdom/config.yml --record   # append a row
    ./benchmarks.py channels/jung-wisdom/config.yml --history  # show the trend
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from pathlib import Path

import yaml

import competitor_mine
import monid_client

ROOT = Path(__file__).resolve().parent

# Age bands are defined once, in competitor_mine, and shared — a second copy
# here would be free to drift out of step with the outlier ranking.
AGE_BUCKETS = competitor_mine.AGE_BUCKETS
age_bucket = competitor_mine.age_bucket

# Below this many cohort videos in a bucket, a median is noise dressed as a
# baseline; the bucket is reported but explicitly marked untrustworthy.
MIN_BUCKET_N = 3

CACHE_TTL_S = 6 * 3600


# ---------------------------------------------------------------------------
# Age-matched comparison (pure)
# ---------------------------------------------------------------------------


def cohort_baseline(videos: list[dict]) -> dict[str, dict]:
    """Per-bucket views/day baseline for the niche.

    Returns ``{bucket: {"median": …, "p75": …, "n": …, "reliable": bool}}``. A
    bucket is unreliable rather than absent when it is thin, because "we could
    not measure this band" is itself worth recording in the ledger.
    """
    grouped: dict[str, list[float]] = {label: [] for label, _, _ in AGE_BUCKETS}
    for video in videos:
        try:
            grouped[age_bucket(float(video["age_days"]))].append(
                float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue
    out: dict[str, dict] = {}
    for label, rates in grouped.items():
        if not rates:
            continue
        ordered = sorted(rates)
        p75 = ordered[min(int(0.75 * len(ordered)), len(ordered) - 1)]
        out[label] = {
            "median": round(statistics.median(ordered), 1),
            "p75": round(p75, 1),
            "n": len(ordered),
            "reliable": len(ordered) >= MIN_BUCKET_N,
        }
    return out


def percentile_rank(value: float, population: list[float]) -> float:
    """Where ``value`` sits in ``population``, 0-100.

    Uses the midpoint of the strictly-below and at-or-below counts, so a value
    equal to every member of a uniform population scores 50 rather than 0 or
    100 — the honest answer for "exactly average".
    """
    if not population:
        return 0.0
    below = sum(1 for v in population if v < value)
    at_or_below = sum(1 for v in population if v <= value)
    return round(100.0 * (below + at_or_below) / (2 * len(population)), 1)


def compare(ours: list[dict], cohort: list[dict]) -> list[dict]:
    """One comparison row per video of ours, against its own age bucket."""
    by_bucket: dict[str, list[float]] = {}
    for video in cohort:
        try:
            by_bucket.setdefault(age_bucket(float(video["age_days"])), []).append(
                float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue

    rows = []
    for video in ours:
        bucket = age_bucket(float(video["age_days"]))
        population = by_bucket.get(bucket, [])
        median = statistics.median(population) if population else 0.0
        rows.append({
            "video_id": video.get("video_id"),
            "title": video.get("title", ""),
            "age_days": video["age_days"],
            "age_bucket": bucket,
            "views_per_day": video["views_per_day"],
            "cohort_median": round(median, 1),
            "vs_cohort": round(video["views_per_day"] / median, 2) if median else None,
            "percentile": percentile_rank(video["views_per_day"], population),
            "cohort_n": len(population),
        })
    rows.sort(key=lambda r: -r["views_per_day"])
    return rows


def summarize(rows: list[dict], baseline: dict, *, slug: str, cohort_size: int,
              now: dt.datetime, errors: list[str] | None = None) -> dict:
    """The single append-only ledger row for one run."""
    ratios = [r["vs_cohort"] for r in rows if r["vs_cohort"] is not None]
    percentiles = [r["percentile"] for r in rows if r["cohort_n"]]
    return {
        "at": now.isoformat(timespec="seconds"),
        "slug": slug,
        "our_videos": len(rows),
        "cohort_size": cohort_size,
        "median_vs_cohort": round(statistics.median(ratios), 2) if ratios else None,
        "median_percentile": round(statistics.median(percentiles), 1) if percentiles else None,
        "baseline": baseline,
        "videos": rows,
        "errors": errors or [],
    }


def trend(rows: list[dict]) -> dict:
    """Change in the headline numbers between the two most recent runs."""
    usable = [r for r in rows if isinstance(r, dict)]
    if len(usable) < 2:
        return {}
    previous, latest = usable[-2], usable[-1]

    def delta(key):
        a, b = previous.get(key), latest.get(key)
        return round(b - a, 2) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None

    return {
        "since": previous.get("at"),
        "median_vs_cohort_delta": delta("median_vs_cohort"),
        "median_percentile_delta": delta("median_percentile"),
        "cohort_size_delta": delta("cohort_size"),
    }


# ---------------------------------------------------------------------------
# Ledger I/O
# ---------------------------------------------------------------------------


def ledger_path(slug: str, root: Path | None = None) -> Path:
    return (root or ROOT) / "channels" / slug / "state" / "benchmarks.jsonl"


def append_row(path: Path, row: dict) -> None:
    """Append one run to the ledger. Append-only: history is the point."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_rows(path: Path) -> list[dict]:
    """Every recorded run, oldest first; corrupt lines are skipped, not fatal."""
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def fetch_side(channel_id: str, *, fetcher, min_duration_s: int,
               max_age_days: float, call_kwargs: dict) -> tuple[list[dict], str | None]:
    """Normalised, filtered videos for one channel id, plus an error if it failed."""
    try:
        raw = fetcher(channel_id, **call_kwargs)
    except monid_client.MonidError as exc:
        return [], f"{channel_id}: {exc}"
    videos = [v for v in (competitor_mine.normalize_video(r) for r in raw) if v]
    return [v for v in videos
            if competitor_mine.keep_video(v, min_duration_s=min_duration_s,
                                          max_age_days=max_age_days)], None


def run(channel: dict, *, fetcher=competitor_mine.fetch_channel_videos,
        now: dt.datetime | None = None, call_kwargs: dict | None = None) -> dict:
    """Fetch both sides, compare age-matched, and build the ledger row.

    Our own channel failing to fetch is not fatal. The cohort baseline is the
    useful half for a channel that has not published yet, and recording it is
    what makes the first published video measurable on day one.
    """
    now = now or dt.datetime.now()
    call_kwargs = call_kwargs or {}
    cfg = competitor_mine.config_block(channel)
    slug = (channel.get("channel") or {}).get("slug", "")
    own_id = (channel.get("channel") or {}).get("youtube_channel_id")

    errors: list[str] = []
    cohort: list[dict] = []
    for channel_id in cfg["channel_ids"]:
        videos, error = fetch_side(channel_id, fetcher=fetcher,
                                   min_duration_s=cfg["min_duration_s"],
                                   max_age_days=cfg["max_age_days"],
                                   call_kwargs=call_kwargs)
        cohort += videos
        if error:
            errors.append(error)
    cohort = competitor_mine.dedupe(cohort)

    ours: list[dict] = []
    if own_id:
        ours, error = fetch_side(own_id, fetcher=fetcher,
                                 min_duration_s=cfg["min_duration_s"],
                                 max_age_days=cfg["max_age_days"],
                                 call_kwargs=call_kwargs)
        if error:
            errors.append(error)
    else:
        errors.append("channel.youtube_channel_id is not set — cohort baseline only")

    return summarize(compare(ours, cohort), cohort_baseline(cohort),
                     slug=slug, cohort_size=len(cohort), now=now, errors=errors)


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--record", action="store_true", help="Append this run to the ledger")
    ap.add_argument("--history", action="store_true", help="Show recorded runs and stop")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    path = ledger_path(slug)

    if args.history:
        rows = load_rows(path)
        if not rows:
            print(f"!! no recorded runs yet — ./benchmarks.py {args.config} --record")
            return 1
        print(f"[benchmarks] {slug}: {len(rows)} recorded run(s)")
        for row in rows:
            ratio = row.get("median_vs_cohort")
            print(f"  {row['at']}  ours={row['our_videos']:<3} "
                  f"cohort={row['cohort_size']:<3} "
                  f"vs_cohort={'n/a' if ratio is None else f'{ratio:.2f}x'}")
        movement = trend(rows)
        if movement:
            print(f"\n  since {movement['since']}: "
                  f"vs_cohort {movement['median_vs_cohort_delta']:+}, "
                  f"percentile {movement['median_percentile_delta']:+}")
        return 0

    state_dir = path.parent
    result = run(channel, call_kwargs={
        "cache_dir": state_dir / "monid_cache",
        "ttl_s": CACHE_TTL_S,
        "ledger_path": state_dir / "monid_spend.jsonl",
    })
    for err in result["errors"]:
        print(f"!! {err}", file=sys.stderr)
    if not result["cohort_size"]:
        print("!! no cohort fetched — nothing to benchmark against")
        return 1

    print(f"[benchmarks] {slug}: {result['our_videos']} of ours vs "
          f"{result['cohort_size']} cohort video(s)")
    print("\n  NICHE BASELINE (views/day to beat, by video age)")
    for label, _, _ in AGE_BUCKETS:
        band = result["baseline"].get(label)
        if band:
            mark = " " if band["reliable"] else "?"
            print(f"   {mark}{label:<7} median {band['median']:>9,.0f}   "
                  f"p75 {band['p75']:>9,.0f}   (n={band['n']})")
    if result["videos"]:
        print("\n  OURS")
        for row in result["videos"]:
            ratio = "n/a" if row["vs_cohort"] is None else f"{row['vs_cohort']:.2f}x"
            print(f"   {row['views_per_day']:>9,.0f}/day  {ratio:>7}  "
                  f"p{row['percentile']:<5.1f} {row['age_bucket']:<7} {row['title'][:44]}")
    else:
        print("\n  (nothing of ours published yet — the baseline above is the target)")

    # Recorded whether or not we have videos of our own. An early return here
    # skipped the write for exactly the channels the baseline matters most to:
    # the ones that have not published yet and need the target on day one.
    if args.record:
        append_row(path, result)
        print(f"\n[benchmarks] appended to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
