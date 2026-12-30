#!/usr/bin/env python3
"""
cohort_spec — build a channel bible from a whole niche, not one reference video.

``format_spec`` derives every number — WPM, scene length, palette, hook shape —
from a single video downloaded with ``yt-dlp``. That is a sample of one, and
``yt-dlp`` is this pipeline's most bot-block-prone dependency.

This module fetches the transcripts of the top N videos in a niche through
Monid and reports the **distribution** of each narration parameter instead of a
point estimate:

    "wpm": {"median": 142, "p25": 131, "p75": 155, "n": 18, "strictness": "loose"}

The spread is the actually-useful new signal. A narrow IQR means the niche is
strict about that parameter and a script should sit on the median; a wide one
means the niche does not care and the parameter is free. One video can never
tell you which is which.

**Scope, stated plainly: this covers the narration half only.** Palette and
scene-cut rhythm need decoded frames, which need the video, which still means
``format_spec`` and ``yt-dlp``. This *reduces* that dependency; it does not
remove it. The two artifacts are complementary, not alternatives.

Output: specs/cohort_<channel_id>.json

Usage:
    ./cohort_spec.py https://www.youtube.com/channel/UC4penoXvTD73bQwLvWPcPqQ --top-n 20
    ./cohort_spec.py <channel_url> --out specs/ --min-duration 300
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
from pathlib import Path

import monid_client

ROOT = Path(__file__).resolve().parent

PROVIDER = "apify"
TRANSCRIPT_ENDPOINT = "/starvibe/youtube-video-transcript"

DEFAULT_TOP_N = 20
DEFAULT_MIN_DURATION_S = 300     # long-form only; Shorts have a different grammar
DEFAULT_LANGUAGE = "en"

# p50 is ~6s and p95 ~19s for a single video; a 20-video channel pull is far
# slower, so the wait is generous and still explicit.
WAIT_S = 240

# A channel's back catalogue is close to immutable. Refetching it is pure waste.
CACHE_TTL_S = 30 * 24 * 3600

HOOK_WINDOW_S = 30.0
CTA_WINDOW_S = 60.0

# IQR as a fraction of the median, below which a parameter counts as one the
# niche is strict about. Chosen so a +/-10% band reads "strict" and a +/-25%
# band reads "loose" — the two regimes actually observed in long-form essay
# channels; it is a reporting threshold, not a law.
STRICTNESS_IQR_RATIO = 0.25


# ---------------------------------------------------------------------------
# Per-video metrics (pure)
# ---------------------------------------------------------------------------


def transcript_segments(record: dict) -> list[dict]:
    """The timestamped segments of one video, tolerating a JSON-string payload."""
    raw = (record or {}).get("transcript")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [s for s in raw if isinstance(s, dict) and "text" in s]


def word_count(segments: list[dict]) -> int:
    return sum(len(str(s.get("text", "")).split()) for s in segments)


def window_text(segments: list[dict], start: float, end: float) -> str:
    """Joined transcript text for the ``[start, end]`` second window."""
    out = []
    for seg in segments:
        try:
            at = float(seg.get("start"))
        except (TypeError, ValueError):
            continue
        if start <= at <= end:
            text = str(seg.get("text", "")).replace("\n", " ").strip()
            if text:
                out.append(text)
    return " ".join(out)


def title_separator(title: str) -> str | None:
    """The niche's title-punctuation convention, if the title uses one.

    Long-form essay channels converge hard on one of these ("… — Carl Jung",
    "… | Carl Jung"), and matching it is free click-through.
    """
    for sep in ("—", "–", "|", ":", "-"):
        if f" {sep} " in title:
            return sep
    return None


def video_metrics(record: dict) -> dict | None:
    """Flatten one transcript record into per-video numbers, or ``None``.

    A record is unusable without a duration and a non-empty transcript: WPM is
    the whole point and it needs both.
    """
    if not isinstance(record, dict):
        return None
    if record.get("status") not in (None, "success"):
        return None
    try:
        duration = float(record.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        return None
    segments = transcript_segments(record)
    words = word_count(segments)
    if duration <= 0 or words == 0:
        return None
    title = str(record.get("title") or "").strip()
    return {
        "video_id": record.get("video_id"),
        "title": title,
        "duration_s": round(duration, 1),
        "words": words,
        "wpm": round(words / (duration / 60.0), 1),
        "segments": len(segments),
        "hook_words": len(window_text(segments, 0, HOOK_WINDOW_S).split()),
        "title_chars": len(title),
        "title_separator": title_separator(title),
        "views": record.get("view_count"),
        "published_at": record.get("published_at"),
        "auto_captions": bool(record.get("is_auto_generated")),
    }


# ---------------------------------------------------------------------------
# Cohort aggregation (pure)
# ---------------------------------------------------------------------------


def distribution(values: list[float]) -> dict:
    """Median, quartiles, n, and how tightly the niche holds this parameter.

    Quartiles are taken by position on the sorted values rather than by
    interpolation, so a cohort of three still reports something meaningful
    instead of raising.
    """
    clean = sorted(float(v) for v in values if isinstance(v, (int, float)))
    if not clean:
        return {"median": None, "p25": None, "p75": None, "n": 0, "strictness": None}
    n = len(clean)
    at = lambda q: clean[min(int(q * n), n - 1)]
    median = statistics.median(clean)
    p25, p75 = at(0.25), at(0.75)
    iqr_ratio = (p75 - p25) / median if median else 0.0
    return {
        "median": round(median, 1),
        "p25": round(p25, 1),
        "p75": round(p75, 1),
        "n": n,
        "strictness": "strict" if iqr_ratio <= STRICTNESS_IQR_RATIO else "loose",
    }


def dominant_separator(metrics: list[dict]) -> dict:
    """The most common title separator and how much of the cohort uses it."""
    seps = [m["title_separator"] for m in metrics if m.get("title_separator")]
    if not seps:
        return {"separator": None, "share": 0.0}
    top = max(set(seps), key=seps.count)
    return {"separator": top, "share": round(seps.count(top) / len(metrics), 2)}


def build_cohort(metrics: list[dict], *, channel: dict | None = None,
                 now: dt.datetime | None = None) -> dict:
    """Assemble the cohort spec from per-video metrics."""
    now = now or dt.datetime.now()
    channel = channel or {}
    return {
        "built_at": now.isoformat(timespec="seconds"),
        "channel_id": channel.get("channel_id"),
        "channel_name": channel.get("channel_name"),
        "cohort_size": len(metrics),
        "scope": "narration only — palette and scene rhythm still require format_spec",
        "wpm": distribution([m["wpm"] for m in metrics]),
        "duration_s": distribution([m["duration_s"] for m in metrics]),
        "words": distribution([m["words"] for m in metrics]),
        "hook_words": distribution([m["hook_words"] for m in metrics]),
        "title_chars": distribution([m["title_chars"] for m in metrics]),
        "title_convention": dominant_separator(metrics),
        "auto_caption_share": round(
            sum(1 for m in metrics if m["auto_captions"]) / len(metrics), 2)
        if metrics else 0.0,
        "videos": sorted(metrics, key=lambda m: -(m.get("views") or 0)),
    }


def prompt_block(cohort: dict) -> str:
    """Render a cohort spec as prompt guidance for ``script_gen``.

    Only parameters the niche is actually strict about are stated as targets.
    Reporting a median for a parameter with a 40% spread would invent a
    constraint the niche does not have.
    """
    if not cohort or not cohort.get("cohort_size"):
        return ""
    lines = [f"# Niche norms measured across {cohort['cohort_size']} videos "
             f"in this category", ""]
    labels = {"wpm": "narration pace (words per minute)",
              "duration_s": "video length (seconds)",
              "words": "total narration words",
              "hook_words": "words in the first 30 seconds",
              "title_chars": "title length (characters)"}
    for key, label in labels.items():
        dist = cohort.get(key) or {}
        if not dist.get("median"):
            continue
        if dist.get("strictness") == "strict":
            lines.append(f"- {label}: aim for {dist['median']:g} "
                         f"(the niche holds this tightly: {dist['p25']:g}-{dist['p75']:g})")
        else:
            lines.append(f"- {label}: anywhere in {dist['p25']:g}-{dist['p75']:g} "
                         f"is normal here; this is not a tight constraint")
    convention = cohort.get("title_convention") or {}
    if convention.get("separator") and convention.get("share", 0) >= 0.5:
        lines.append(f"- titles in this niche usually read "
                     f"\"<hook> {convention['separator']} <subject>\" "
                     f"({convention['share']:.0%} of the cohort)")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Provider (network, injectable)
# ---------------------------------------------------------------------------


def fetch_channel_transcripts(channel_url: str, *, top_n: int = DEFAULT_TOP_N,
                              language: str = DEFAULT_LANGUAGE, **call_kw) -> list:
    """Transcript records for the channel's most recent ``top_n`` videos.

    ``include_transcript_text`` stays off: the timestamped ``transcript`` array
    carries everything needed, and the flat duplicate of it would double the
    payload for nothing.
    """
    call_kw.setdefault("wait_s", WAIT_S)
    call_kw.setdefault("ttl_s", CACHE_TTL_S)
    output = monid_client.call(
        PROVIDER, TRANSCRIPT_ENDPOINT,
        body={"channel_url": channel_url,
              "max_videos": max(1, min(int(top_n), 200)),
              "language": language,
              "include_transcript_text": False},
        **call_kw)
    return output if isinstance(output, list) else []


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def channel_slug_from_url(url: str) -> str:
    """A filesystem-safe identifier for the channel a spec was built from."""
    tail = re.sub(r"[?#].*$", "", (url or "").rstrip("/")).rsplit("/", 1)[-1]
    return re.sub(r"[^A-Za-z0-9_@-]+", "_", tail) or "channel"


def build(channel_url: str, *, top_n: int = DEFAULT_TOP_N,
          min_duration_s: int = DEFAULT_MIN_DURATION_S,
          language: str = DEFAULT_LANGUAGE, provider=fetch_channel_transcripts,
          now: dt.datetime | None = None, call_kwargs: dict | None = None) -> dict:
    """Fetch, filter and aggregate a channel's recent videos into a cohort spec."""
    try:
        records = provider(channel_url, top_n=top_n, language=language,
                           **(call_kwargs or {}))
        error = None
    except monid_client.MonidError as exc:
        records, error = [], str(exc)

    metrics = [m for m in (video_metrics(r) for r in records) if m is not None]
    kept = [m for m in metrics if m["duration_s"] >= min_duration_s]
    channel = next((r for r in records if isinstance(r, dict) and r.get("channel_id")), {})
    cohort = build_cohort(kept, channel=channel, now=now)
    cohort["source_url"] = channel_url
    cohort["fetched"] = len(records)
    cohort["dropped_short"] = len(metrics) - len(kept)
    cohort["errors"] = [error] if error else []
    return cohort


def out_path(channel_url: str, out_dir: Path | None = None) -> Path:
    directory = Path(out_dir) if out_dir else ROOT / "specs"
    return directory / f"cohort_{channel_slug_from_url(channel_url)}.json"


def write_spec(path: Path, cohort: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cohort, indent=2, ensure_ascii=False))


def load_spec(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("channel_url")
    ap.add_argument("--top-n", type=int, default=DEFAULT_TOP_N,
                    help="Videos to fetch — this is the cost dial ($0.0075 each)")
    ap.add_argument("--min-duration", type=int, default=DEFAULT_MIN_DURATION_S,
                    help="Drop anything shorter (Shorts have a different grammar)")
    ap.add_argument("--language", default=DEFAULT_LANGUAGE)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--cache-dir", type=Path, default=None)
    args = ap.parse_args()

    call_kwargs = {"cache_dir": args.cache_dir} if args.cache_dir else {}
    cohort = build(args.channel_url, top_n=args.top_n,
                   min_duration_s=args.min_duration, language=args.language,
                   call_kwargs=call_kwargs)
    for err in cohort["errors"]:
        print(f"!! {err}", file=sys.stderr)
    if not cohort["cohort_size"]:
        print("!! no usable videos (fetch failed, or every video was too short "
              "/ had no transcript)")
        return 1

    print(f"[cohort_spec] {cohort.get('channel_name') or args.channel_url}: "
          f"{cohort['cohort_size']} of {cohort['fetched']} videos "
          f"({cohort['dropped_short']} dropped as too short)")
    for key in ("wpm", "duration_s", "words", "hook_words", "title_chars"):
        d = cohort[key]
        print(f"  {key:<12} median {d['median']:>8g}   "
              f"p25-p75 {d['p25']:g}-{d['p75']:g}   {d['strictness']}")
    convention = cohort["title_convention"]
    if convention["separator"]:
        print(f"  titles       '{convention['separator']}' in "
              f"{convention['share']:.0%} of the cohort")

    path = out_path(args.channel_url, args.out)
    write_spec(path, cohort)
    print(f"\nSaved → {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
