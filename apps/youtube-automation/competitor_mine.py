#!/usr/bin/env python3
"""
competitor_mine — find what is actually working in a channel's niche right now.

Nothing else in this pipeline looks at another channel. ``niche_research`` asks
YouTube's autocomplete what people *type*; this asks the niche what people
actually *watch*, by pulling competitors' recent uploads and the niche's own
search results and ranking them on views-per-day.

Views-per-day, not raw views, is the whole point. A three-year-old evergreen with
two million views is not a signal about this week; a video eleven days old pulling
37k/day is. An "outlier" here is a video whose views/day is at least
``outlier_threshold`` times the cohort median — the cohort being everything we
fetched, so the bar adapts to the niche instead of being a hardcoded number.

Data comes from Monid (see monid_client) — ``tikhub`` YouTube endpoints at
$0.0015/call, so a full nightly run over 5 channels and 3 seeds costs about a
cent. Every network call is injectable; all ranking logic here is pure.

Input:  channels/<slug>/config.yml  (competitors.channel_ids / search_seeds /
                                     outlier_threshold / min_duration_s)
Output: channels/<slug>/state/competitors.json

Usage:
    ./competitor_mine.py channels/jung-wisdom/config.yml
    ./competitor_mine.py channels/jung-wisdom/config.yml --top 10
    ./competitor_mine.py channels/jung-wisdom/config.yml --write     # persist state
    ./competitor_mine.py channels/jung-wisdom/config.yml --seeds     # topic seeds only
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import statistics
import sys
from pathlib import Path

import yaml

import monid_client

ROOT = Path(__file__).resolve().parent

PROVIDER = "tikhub"
CHANNEL_VIDEOS_ENDPOINT = "/api/v1/youtube/web_v2/get_channel_videos"
SEARCH_ENDPOINT = "/api/v1/youtube/web/search_video"

# The niche's own numbers set the bar, but a cohort of three can't produce a
# meaningful median, so below this we report raw ranking and no outlier flags.
MIN_COHORT_FOR_OUTLIERS = 5

# Views accumulate, so a video is only comparable to videos of roughly its own
# age. Comparing against a single global median is what produced a "3234x
# outlier": channel back-catalogues are full of videos pulling 2 views/day,
# search results return only this month's winners, and one median across both
# describes neither. Buckets are fine-grained early, where the algorithm decides
# things, and coarse later. benchmarks.py shares these.
AGE_BUCKETS = (
    ("0-3d", 0.0, 3.0),
    ("3-7d", 3.0, 7.0),
    ("7-30d", 7.0, 30.0),
    ("30-90d", 30.0, 90.0),
    ("90d+", 90.0, float("inf")),
)

# Below this many videos in a bucket, its median is noise; fall back to the
# whole-cohort median rather than pretending the band was measured.
MIN_BUCKET_FOR_MEDIAN = 4

# Shorts are a different format with different view economics; mixing them into
# a long-form cohort inflates the median and buries the real long-form winners.
DEFAULT_MIN_DURATION_S = 120

# An outlier is a video in the top decile of its age band, selected by RANK.
#
# Two earlier formulations failed on real data:
#
#  1. A multiple of the median cannot work, because a real cohort is bimodal.
#     These channels publish a great many videos pulling 2-3 views/day and a
#     handful pulling 20,000, so the median sits in the dead population and
#     every hit reads as a four-digit multiple — 7,716x, measured. As a
#     *threshold* that flagged 32 of 92 videos.
#  2. A percentile threshold is unreachable in a small band. With four videos
#     the best one scores 87.5, so a 90th-percentile rule can never fire and the
#     band's obvious winner goes unflagged.
#
# Selecting by rank — the top ceil(n x (1 - p/100)) of the band, and only videos
# above the band median so a flat band flags nothing — is well-defined at every
# band size and indifferent to the shape of the distribution.
DEFAULT_OUTLIER_PERCENTILE = 90.0

# Freshness window. Older than this and it is not telling us about *now*.
DEFAULT_MAX_AGE_DAYS = 180

# Cache competitor listings for six hours: uploads are not minute-to-minute news,
# and re-running the script while tuning thresholds should be free.
CACHE_TTL_S = 6 * 3600

_AGE_UNITS_DAYS = {
    "second": 1 / 86400, "minute": 1 / 1440, "hour": 1 / 24,
    "day": 1.0, "week": 7.0, "month": 30.44, "year": 365.25,
}


# ---------------------------------------------------------------------------
# Parsing YouTube's human-readable fields (pure)
# ---------------------------------------------------------------------------


def parse_relative_age(text: str) -> float | None:
    """Days since publication, from strings like ``"12 days ago"``.

    The upstream API reports ``published_time`` the way the YouTube UI shows it —
    relative and prose-formatted, with prefixes ("Streamed 3 days ago") and the
    occasional "a day ago" instead of "1 day ago". There is no absolute
    timestamp available on this endpoint, so this parser is load-bearing:
    views-per-day is meaningless without it. Returns ``None`` when the string
    cannot be read, and callers drop those videos rather than guess.
    """
    if not isinstance(text, str):
        return None
    m = re.search(r"(?:^|\s)(\d+|a|an)\s+(second|minute|hour|day|week|month|year)s?\s+ago",
                  text.strip().lower())
    if not m:
        return None
    count = 1.0 if m.group(1) in ("a", "an") else float(m.group(1))
    return count * _AGE_UNITS_DAYS[m.group(2)]


def parse_duration(text: str) -> int | None:
    """Seconds from a ``"MM:SS"`` or ``"HH:MM:SS"`` length. ``None`` if unreadable."""
    if not isinstance(text, str):
        return None
    parts = text.strip().split(":")
    if not (2 <= len(parts) <= 3) or not all(p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def parse_views(value) -> int | None:
    """Views as an int, from either a number or a string like ``"1,234"``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        return int(digits) if digits else None
    return None


# ---------------------------------------------------------------------------
# Normalisation and ranking (pure)
# ---------------------------------------------------------------------------


def _first_present(raw: dict, keys: tuple[str, ...]):
    """The first of ``keys`` actually present in ``raw``, else ``None``.

    The two YouTube endpoints we use do not agree on field names, and neither
    documents that. The search endpoint returns ``number_of_views`` as an int
    and ``video_length`` as "44:51"; the channel-videos endpoint returns
    ``view_count`` as the string "615 views" and ``duration`` as "10:42".
    Reading only one spelling silently dropped every channel-listing video —
    see the regression tests for both payload shapes.
    """
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            return raw[key]
    return None


def normalize_video(raw: dict) -> dict | None:
    """Flatten one upstream video record into our shape, or ``None`` if unusable.

    A record is unusable when it lacks a video id, a readable view count, or a
    readable age — the three inputs views-per-day needs. Age is floored at a
    tenth of a day so a video published minutes ago cannot divide to infinity
    and dominate the ranking purely for being new.

    Accepts both endpoints' field spellings; see :func:`_first_present`.
    """
    if not isinstance(raw, dict):
        return None
    video_id = _first_present(raw, ("video_id", "videoId"))
    views = parse_views(_first_present(raw, ("number_of_views", "view_count", "views")))
    age_days = parse_relative_age(_first_present(raw, ("published_time", "published")) or "")
    if not video_id or views is None or age_days is None:
        return None
    return {
        "video_id": video_id,
        "title": (raw.get("title") or "").strip(),
        "author": (raw.get("author") or raw.get("channel_name") or "").strip(),
        "channel_id": raw.get("channel_id"),
        "views": views,
        "age_days": round(age_days, 2),
        "duration_s": parse_duration(
            _first_present(raw, ("video_length", "duration")) or ""),
        "views_per_day": round(views / max(age_days, 0.1), 1),
    }


def normalize_all(raw: list) -> tuple[list[dict], int]:
    """Normalise a batch and report how many records were unusable.

    The count is what makes a payload-shape change loud. A source that returns
    30 records and yields 0 usable ones is a bug, not an empty niche, and
    without this it looks identical to "that channel has no recent videos".
    """
    usable = [v for v in (normalize_video(r) for r in raw or []) if v is not None]
    return usable, len(raw or []) - len(usable)


def keep_video(video: dict, *, min_duration_s: int, max_age_days: float) -> bool:
    """Whether a normalised video belongs in the long-form cohort.

    An unknown duration is kept: a missing length field is a gap in the upstream
    record, not evidence that the video is a Short, and silently dropping those
    would bias the cohort toward whichever channels report lengths reliably.
    """
    if video["age_days"] > max_age_days:
        return False
    duration = video.get("duration_s")
    return duration is None or duration >= min_duration_s


def dedupe(videos: list[dict]) -> list[dict]:
    """One entry per video id, keeping the first seen (search and channel overlap)."""
    seen: dict[str, dict] = {}
    for video in videos:
        if video["video_id"] not in seen:
            seen[video["video_id"]] = video
    return list(seen.values())


def age_bucket(age_days: float) -> str:
    """The comparison band a video of this age belongs to."""
    for label, low, high in AGE_BUCKETS:
        if low <= age_days < high:
            return label
    return AGE_BUCKETS[-1][0]


def bucket_medians(videos: list[dict]) -> dict[str, float]:
    """Median views/day per age band, for bands with enough videos to mean it."""
    grouped: dict[str, list[float]] = {}
    for video in videos:
        try:
            grouped.setdefault(age_bucket(float(video["age_days"])), []).append(
                float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue
    return {label: statistics.median(rates) for label, rates in grouped.items()
            if len(rates) >= MIN_BUCKET_FOR_MEDIAN}


def percentile_rank(value: float, population: list[float]) -> float:
    """Where ``value`` sits in ``population``, 0-100.

    Midpoint of the strictly-below and at-or-below counts, so a value equal to
    every member of a uniform population scores 50 — the honest answer for
    "exactly average" — rather than 0 or 100.
    """
    if not population:
        return 0.0
    below = sum(1 for v in population if v < value)
    at_or_below = sum(1 for v in population if v <= value)
    return round(100.0 * (below + at_or_below) / (2 * len(population)), 1)


def bucket_rates(videos: list[dict]) -> dict[str, list[float]]:
    """Views/day grouped by age band, for percentile comparison."""
    grouped: dict[str, list[float]] = {}
    for video in videos:
        try:
            grouped.setdefault(age_bucket(float(video["age_days"])), []).append(
                float(video["views_per_day"]))
        except (KeyError, TypeError, ValueError):
            continue
    return grouped


def rank_videos(videos: list[dict], *, threshold: float) -> tuple[list[dict], float]:
    """Sort by views/day and annotate each with its multiple of the *age-matched*
    cohort median.

    Returns ``(ranked, overall_median)``. ``threshold`` is a percentile: a video
    is an outlier when it sits at or above it *within its own age band*. The
    band's median and the multiple of it are still reported as context, because
    "22,000/day against a band median of 3" is the sentence a human wants —
    it just makes a terrible threshold. Below
    :data:`MIN_COHORT_FOR_OUTLIERS` videos nothing is flagged, though the
    ranking is still returned.
    """
    if not videos:
        return [], 0.0
    overall = statistics.median([v["views_per_day"] for v in videos])
    per_bucket = bucket_medians(videos)
    rates = bucket_rates(videos)
    all_rates = [v["views_per_day"] for v in videos]
    trustworthy = len(videos) >= MIN_COHORT_FOR_OUTLIERS

    # How many videos the top decile of each band works out to.
    share = max(0.0, min(1.0, 1.0 - threshold / 100.0))
    slots = {label: max(1, math.ceil(len(band) * share))
             for label, band in rates.items()}
    seen_in_band: dict[str, int] = {}

    ranked = []
    for video in sorted(videos, key=lambda v: v["views_per_day"], reverse=True):
        bucket = age_bucket(video["age_days"])
        matched = bucket in per_bucket
        baseline = per_bucket.get(bucket, overall)
        population = rates[bucket] if matched else all_rates
        position = seen_in_band.get(bucket, 0) + 1
        seen_in_band[bucket] = position
        multiple = round(video["views_per_day"] / baseline, 2) if baseline > 0 else 0.0
        ranked.append({**video,
                       "age_bucket": bucket,
                       "rank_in_band": position,
                       "band_size": len(rates.get(bucket, [])),
                       "baseline_views_per_day": round(baseline, 1),
                       "baseline_scope": "age-matched" if matched else "cohort",
                       "multiple_of_median": multiple,
                       "percentile_in_band": percentile_rank(
                           video["views_per_day"], population),
                       "is_outlier": bool(
                           trustworthy
                           and position <= slots.get(bucket, 1)
                           # A flat band has no winner; requiring a video to
                           # beat its own band's median keeps it unflagged.
                           and video["views_per_day"] > baseline)})
    return ranked, overall


def outlier_seeds(ranked: list[dict], limit: int = 10) -> list[str]:
    """Outlier titles, for feeding back into ``niche_research`` as proven angles."""
    return [v["title"] for v in ranked if v["is_outlier"] and v["title"]][:limit]


# ---------------------------------------------------------------------------
# Providers (network, injectable)
# ---------------------------------------------------------------------------


def fetch_channel_videos(channel_id: str, **kw) -> list[dict]:
    """Recent uploads for one channel.

    ``language_code`` is passed explicitly because the upstream endpoint defaults
    it to ``zh-CN`` — the default silently returns a Chinese-localised payload.
    """
    out = monid_client.call(
        PROVIDER, CHANNEL_VIDEOS_ENDPOINT,
        query={"channel_id": channel_id, "language_code": "en",
               "country_code": "US", "need_format": True},
        **kw)
    # This endpoint omits channel_id from each video, but we asked for one
    # channel, so we know it. Without this the cohort cannot be grouped by
    # channel at all.
    return [{"channel_id": channel_id, **v} if isinstance(v, dict) else v
            for v in _videos_from(out)]


def fetch_search_videos(query: str, **kw) -> list[dict]:
    """This month's search results for one seed query."""
    out = monid_client.call(
        PROVIDER, SEARCH_ENDPOINT,
        query={"search_query": query, "order_by": "this_month",
               "language_code": "en", "country_code": "us"},
        **kw)
    return _videos_from(out)


def _videos_from(output) -> list[dict]:
    """Pull the video list out of an endpoint payload, tolerating shape drift."""
    if isinstance(output, dict):
        for key in ("videos", "data", "items", "results"):
            value = output.get(key)
            if isinstance(value, list):
                return value
        return []
    return output if isinstance(output, list) else []


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def config_block(channel: dict) -> dict:
    """The ``competitors:`` block with defaults applied."""
    block = channel.get("competitors") or {}
    return {
        "channel_ids": list(block.get("channel_ids") or []),
        "search_seeds": list(block.get("search_seeds") or []),
        "outlier_percentile": float(block.get("outlier_percentile")
                                    or DEFAULT_OUTLIER_PERCENTILE),
        "min_duration_s": int(block.get("min_duration_s") or DEFAULT_MIN_DURATION_S),
        "max_age_days": float(block.get("max_age_days") or DEFAULT_MAX_AGE_DAYS),
    }


def state_path(slug: str, root: Path | None = None) -> Path:
    """Where this channel's mined competitor state lives."""
    return (root or ROOT) / "channels" / slug / "state" / "competitors.json"


def mine(channel: dict, *, channel_provider=fetch_channel_videos,
         search_provider=fetch_search_videos, now: dt.datetime | None = None,
         call_kwargs: dict | None = None) -> dict:
    """Fetch, normalise, filter and rank the niche cohort for one channel.

    A failing source is skipped, not fatal: one dead competitor channel must not
    cost us the other four. If *every* source fails the result is simply empty,
    and the caller reports that rather than writing a misleading empty cohort
    over good state.
    """
    now = now or dt.datetime.now()
    cfg = config_block(channel)
    call_kwargs = call_kwargs or {}

    normalized: list[dict] = []
    errors: list[str] = []

    def collect(label: str, fetch) -> None:
        """Fetch one source, normalise it, and complain if it yielded nothing."""
        try:
            batch = fetch()
        except monid_client.MonidError as exc:
            errors.append(f"{label}: {exc}")
            return
        usable, dropped = normalize_all(batch)
        normalized.extend(usable)
        if batch and not usable:
            errors.append(f"{label}: {dropped} record(s) returned but none were "
                          "usable — the payload shape may have changed")

    for channel_id in cfg["channel_ids"]:
        collect(f"channel {channel_id}",
                lambda cid=channel_id: channel_provider(cid, **call_kwargs))
    for seed in cfg["search_seeds"]:
        collect(f"search {seed!r}",
                lambda s=seed: search_provider(s, **call_kwargs))

    kept = [v for v in normalized
            if keep_video(v, min_duration_s=cfg["min_duration_s"],
                          max_age_days=cfg["max_age_days"])]
    ranked, median = rank_videos(dedupe(kept), threshold=cfg["outlier_percentile"])

    return {
        "fetched_at": now.isoformat(timespec="seconds"),
        "cohort_size": len(ranked),
        "median_views_per_day": round(median, 1),
        "outlier_percentile": cfg["outlier_percentile"],
        "videos": ranked,
        "outliers": [v for v in ranked if v["is_outlier"]],
        "seeds": outlier_seeds(ranked),
        "errors": errors,
    }


def write_state(path: Path, result: dict) -> None:
    """Persist a mining result as this channel's competitor state."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False))


def load_state(path: Path) -> dict:
    """Previously mined state; an empty dict when absent or corrupt."""
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--top", type=int, default=15, help="How many ranked videos to print")
    ap.add_argument("--write", action="store_true", help="Persist to state/competitors.json")
    ap.add_argument("--seeds", action="store_true", help="Print only outlier titles")
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    slug = channel["channel"]["slug"]
    cfg = config_block(channel)
    if not cfg["channel_ids"] and not cfg["search_seeds"]:
        print(f"!! {slug}: no competitors.channel_ids or competitors.search_seeds in config")
        return 2

    state_dir = state_path(slug).parent
    result = mine(channel, call_kwargs={
        "cache_dir": state_dir / "monid_cache",
        "ttl_s": CACHE_TTL_S,
        "ledger_path": state_dir / "monid_spend.jsonl",
    })

    for err in result["errors"]:
        print(f"!! {err}", file=sys.stderr)
    if not result["videos"]:
        print("!! no usable competitor videos (every source failed, or all were "
              "filtered out as too old / too short)")
        return 1

    if args.seeds:
        for title in result["seeds"]:
            print(title)
        return 0

    print(f"[competitor_mine] {slug}: {result['cohort_size']} videos, "
          f"median {result['median_views_per_day']:,.0f} views/day, "
          f"{len(result['outliers'])} outlier(s) at the "
          f"{result['outlier_percentile']:.0f}th percentile of their age band")
    for i, v in enumerate(result["videos"][:args.top], start=1):
        flag = "*" if v["is_outlier"] else " "
        print(f" {flag}{i:2d}. {v['views_per_day']:>9,.0f}/day  "
              f"p{v['percentile_in_band']:<5.1f} {v['age_bucket']:<7} "
              f"vs band median {v['baseline_views_per_day']:>8,.0f}  {v['title'][:44]}")
    if args.write:
        write_state(state_path(slug), result)
        print(f"[competitor_mine] wrote {state_path(slug)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
