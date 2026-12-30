#!/usr/bin/env python3
"""
broll_plan — make the B-roll relevant to the spoken word.

The script only carries a handful of chapter-level mood cues (e.g. 4 cues for a
3-minute chapter), which video_assemble then repeats across ~10 segments — so
the footage on screen rarely matches what's being said at that moment.

This stage splits each chapter's narration into one beat per B-roll segment
(matching the channel's scene length) and asks the LLM for a concrete, literal,
license-safe stock-footage query for EACH beat, in narration order. It writes
those per-beat queries back into the timing JSON as each chapter's
``broll_cues`` (one cue per segment), which video_assemble then steps through in
order — so the visual changes with, and matches, the narration.

Usage:
    ./broll_plan.py scripts/<slug>/<base>.json \\
        --timing voiceovers/<slug>/<base>.timing.json \\
        --config channels/<slug>/config.yml
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from env_utils import load_dotenv_safe

from captions_gen import split_sentences  # single source — handles quotes/parens

ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = "claude-opus-4-7"

PROMPT = """You are the B-roll editor for a faceless, contemplative YouTube video.

Below are {n} narration excerpts, in order. For EACH excerpt return ONE concrete,
literal stock-footage search query (3 to 6 words) describing a filmable scene a
viewer would SEE that visually matches the excerpt — physical things: nature,
weather, light, water, objects, hands, doorways, paths, silhouettes, textures.

Rules:
- LITERAL and concrete. Never abstract concepts ("the unconscious", "meaning").
  Translate the idea into something filmable (e.g. "facing the shadow" →
  "long shadow stretching across stone").
- License-safe and generic: NO text, logos, brands, or identifiable real people.
- Cinematic, moody, slow — fitting a calm, reflective tone.
- Vary the imagery beat to beat; avoid repeating the same query.

Return ONLY a JSON array of exactly {n} strings, in the same order, nothing else.

Excerpts:
{numbered}
"""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def split_narration(text: str, n: int) -> list[str]:
    """Split narration into ``n`` ordered, roughly balanced excerpts.

    Sentences are distributed across n contiguous buckets proportionally; an
    empty bucket (more beats than sentences) inherits the previous excerpt so
    every beat gets some context.
    """
    if n <= 0:
        return []
    sents = split_sentences(text)
    if not sents:
        return [""] * n
    if n == 1:
        return [" ".join(sents)]
    buckets: list[list[str]] = [[] for _ in range(n)]
    for i, s in enumerate(sents):
        buckets[min(i * n // len(sents), n - 1)].append(s)
    out = [" ".join(b) for b in buckets]
    last = next((x for x in out if x.strip()), "")
    for i in range(n):
        if out[i].strip():
            last = out[i]
        else:
            out[i] = last
    return out


def segment_count(duration_s: float, scene_len: float) -> int:
    """B-roll segment count for a chapter — must match render_broll_segments."""
    return max(int(duration_s // scene_len), 1)


def narration_by_index(script: dict) -> dict:
    """Map chapter index → narration text (incl. the CTA under index 'cta')."""
    out: dict = {ch["index"]: ch.get("narration", "") for ch in script.get("chapters", [])}
    cta = script.get("cta", {}) or {}
    if cta.get("narration"):
        out["cta"] = cta["narration"]
    return out


def build_beats(script: dict, timing: dict, scene_len: float) -> list[tuple]:
    """Return ``(chapter_list_index, excerpt)`` beats for every B-roll segment,
    in render order. ``chapter_list_index`` is the position in timing['chapters'].
    """
    nar = narration_by_index(script)
    beats: list[tuple] = []
    for ci, ch in enumerate(timing.get("chapters", [])):
        n = segment_count(ch["duration_s"], scene_len)
        for excerpt in split_narration(nar.get(ch["index"], ""), n):
            beats.append((ci, excerpt))
    return beats


def parse_queries(text: str, n: int) -> list[str]:
    """Parse a JSON array of query strings; pad/truncate to exactly ``n``."""
    text = text.strip()
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        arr = json.loads(text)
    except json.JSONDecodeError:
        arr = []
    queries = [str(q).strip() for q in arr if str(q).strip()]
    if not queries:
        return [""] * n
    if len(queries) < n:
        queries += [queries[-1]] * (n - len(queries))
    return queries[:n]


def apply_queries(timing: dict, beats: list[tuple], queries: list[str]) -> dict:
    """Write per-beat queries back into each timing chapter's broll_cues (in order)."""
    per_chapter: dict[int, list[str]] = {}
    for (ci, _excerpt), q in zip(beats, queries, strict=True):
        per_chapter.setdefault(ci, []).append(q)
    for ci, cues in per_chapter.items():
        timing["chapters"][ci]["broll_cues"] = cues
    return timing


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


def plan_queries(excerpts: list[str], model: str = DEFAULT_MODEL) -> list[str]:
    """Ask the LLM for one literal footage query per excerpt (in order)."""
    from anthropic import Anthropic

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SystemExit("ANTHROPIC_API_KEY not set (in .env or shell).")
    numbered = "\n".join(f"{i + 1}. {e}" for i, e in enumerate(excerpts))
    prompt = PROMPT.format(n=len(excerpts), numbered=numbered)
    client = Anthropic(api_key=key)
    resp = client.messages.create(
        model=model, max_tokens=12000,   # headroom so long videos (100s of beats) don't truncate
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    return parse_queries(text, len(excerpts))


def main() -> int:  # pragma: no cover - CLI glue; pure logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("script_json", type=Path)
    ap.add_argument("--timing", type=Path, required=True)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--model", type=str, default=DEFAULT_MODEL)
    args = ap.parse_args()

    load_dotenv_safe(ROOT / ".env")
    channel = yaml.safe_load(args.config.read_text())
    scene_len = float(channel.get("visuals", {}).get("avg_scene_length_s", 25))
    script = json.loads(args.script_json.read_text())
    timing = json.loads(args.timing.read_text())

    beats = build_beats(script, timing, scene_len)
    if not beats:
        raise SystemExit("no beats — empty narration/timing")
    print(f"[broll_plan] planning {len(beats)} beats across "
          f"{len(timing['chapters'])} chapters with {args.model} ...")
    queries = plan_queries([e for _, e in beats], args.model)
    # Guard: a parse/truncation failure yields all-blank queries. Overwriting the
    # cues with blanks would make EVERY segment fall back to a palette clip —
    # worse than not planning at all — so keep the existing cues instead.
    if not any(q.strip() for q in queries):
        raise SystemExit("broll_plan: model returned no usable queries — keeping existing cues")
    apply_queries(timing, beats, queries)
    args.timing.write_text(json.dumps(timing, indent=2, ensure_ascii=False))
    print(f"[broll_plan] wrote {len(queries)} narration-aligned cues → {args.timing}")
    for ci, ch in enumerate(timing["chapters"][:3]):
        print(f"  ch{ci}: {ch.get('broll_cues', [])[:4]} ...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
