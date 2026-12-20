"""Pick the best moments to clip from a transcript.

Two pickers:
  * ``heuristic`` (default) — scores candidate windows from signals in the
    transcript itself. No network, no API key, always available.
  * ``llm`` — asks an OpenAI-compatible endpoint (Ollama / OpenRouter) to rank
    moments, then validates its output hard and falls back to the heuristic if
    the model returns nothing usable.

Every number a user sees is computed from their actual video. Nothing here is a
hand-picked timestamp or a fixed "good clip" table.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from .transcribe import Transcript

logger = logging.getLogger(__name__)


@dataclass
class Clip:
    start: float
    end: float
    title: str
    reason: str
    score: float = 0.0


# Scoring weights for the heuristic picker. These are the tuning knobs: raise a
# weight to make that signal matter more. All scores are normalised to ~0..1
# before weighting, so the weights are directly comparable.
WEIGHTS = {
    "density": 0.8,  # words per second — proxy for energy / pace
    "hook": 1.5,  # opens or contains a question / exclamation
    "complete": 1.1,  # starts and ends on sentence boundaries
    "keywords": 0.7,  # curiosity / value trigger words
    "length_fit": 1.0,  # duration close to the ideal clip length
}

# Trigger words that tend to mark a self-contained, shareable point. This is a
# weak signal blended with the others, not a filter.
_TRIGGERS = {
    "you",
    "your",
    "how",
    "why",
    "what",
    "because",
    "never",
    "always",
    "secret",
    "mistake",
    "best",
    "worst",
    "most",
    "money",
    "free",
    "now",
    "stop",
    "start",
    "truth",
    "actually",
    "important",
    "remember",
    "listen",
}
_SENTENCE_END = (".", "?", "!")


def _title_from(text: str, limit: int = 48) -> str:
    text = re.sub(r"\s+", " ", text).strip().strip("-–—")
    if len(text) <= limit:
        return text or "Clip"
    return text[:limit].rsplit(" ", 1)[0] + "…"


def _candidate_windows(segments, min_dur, max_dur):
    """Yield (start_idx, end_idx) spans of consecutive segments whose total
    duration falls inside [min_dur, max_dur]."""
    n = len(segments)
    for i in range(n):
        for j in range(i, n):
            dur = segments[j].end - segments[i].start
            if dur < min_dur:
                continue
            if dur > max_dur:
                break
            yield i, j


def _score_window(segments, i, j, ideal_dur):
    span = segments[i : j + 1]
    text = " ".join(s.text.strip() for s in span).strip()
    if not text:
        return None
    start, end = segments[i].start, segments[j].end
    dur = max(1e-6, end - start)
    words = text.split()

    density = min(len(words) / dur / 3.5, 1.0)  # ~3.5 w/s is lively speech

    low = text.lower()
    hook = 0.0
    if "?" in text or "!" in text:
        hook += 0.6
    if low.split()[:1] and low.split()[0] in {"how", "why", "what", "the", "when"}:
        hook += 0.4
    hook = min(hook, 1.0)

    complete = 0.0
    if text.endswith(_SENTENCE_END):
        complete += 0.6
    first = span[0].text.strip()
    if first[:1].isupper():
        complete += 0.4
    complete = min(complete, 1.0)

    hits = sum(1 for w in words if w.strip(".,!?;:").lower() in _TRIGGERS)
    keywords = min(hits / 6.0, 1.0)

    length_fit = max(0.0, 1.0 - abs(dur - ideal_dur) / ideal_dur)

    raw = {
        "density": density,
        "hook": hook,
        "complete": complete,
        "keywords": keywords,
        "length_fit": length_fit,
    }
    score = sum(WEIGHTS[k] * v for k, v in raw.items())

    reason_bits = []
    if hook:
        reason_bits.append("strong hook")
    if keywords:
        reason_bits.append("value keywords")
    if density > 0.6:
        reason_bits.append("high energy")
    if complete >= 0.8:
        reason_bits.append("self-contained")
    reason = ", ".join(reason_bits) or "best available pacing/content"

    return Clip(start=start, end=end, title=_title_from(text), reason=reason, score=round(score, 3))


def _select_non_overlapping(clips, n):
    chosen: list[Clip] = []
    for clip in sorted(clips, key=lambda c: c.score, reverse=True):
        if all(clip.end <= c.start or clip.start >= c.end for c in chosen):
            chosen.append(clip)
        if len(chosen) >= n:
            break
    return sorted(chosen, key=lambda c: c.start)


def pick_heuristic(transcript: Transcript, n: int, min_dur: float, max_dur: float) -> list[Clip]:
    segments = transcript.segments
    if not segments:
        return []
    ideal = (min_dur + max_dur) / 2.0
    scored = [
        c for (i, j) in _candidate_windows(segments, min_dur, max_dur) if (c := _score_window(segments, i, j, ideal))
    ]
    if not scored:  # video shorter than min_dur, or one long segment
        start = segments[0].start
        end = min(segments[-1].end, start + max_dur)
        text = transcript.text
        return [Clip(start, end, _title_from(text), "whole clip", 1.0)]
    return _select_non_overlapping(scored, n)


# --------------------------------------------------------------------------- #
# Optional LLM picker
# --------------------------------------------------------------------------- #


def _transcript_for_prompt(transcript: Transcript) -> str:
    return "\n".join(f"[{s.start:.1f}-{s.end:.1f}] {s.text.strip()}" for s in transcript.segments)


def _coerce_float(v):
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"-?\d+(\.\d+)?", v)
        return float(m.group()) if m else None
    return None


def _validate_llm_clips(raw, duration, min_dur, max_dur, n):
    clips: list[Clip] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        start = _coerce_float(item.get("start"))
        end = _coerce_float(item.get("end"))
        if start is None or end is None:
            continue
        start = max(0.0, min(start, duration))
        end = max(0.0, min(end, duration))
        if end - start < max(1.0, min_dur * 0.5):
            continue
        if end - start > max_dur:
            end = start + max_dur
        clips.append(
            Clip(
                start=start,
                end=end,
                title=_title_from(str(item.get("title") or "Clip")),
                reason=str(item.get("reason") or "").strip() or "selected by model",
                score=float(_coerce_float(item.get("score")) or 1.0),
            )
        )
    return clips  # callers filter, then pick the top n once


def pick_llm(transcript, n, min_dur, max_dur, *, base_url, api_key, model, retries=3):
    """Returns [] on any failure so the caller can fall back to the heuristic."""
    import httpx

    prompt = (
        f"You are a short-form video editor. From the transcript below, choose "
        f"the {n} most engaging, self-contained moments for vertical clips. "
        f"Each clip must be {min_dur:.0f}-{max_dur:.0f} seconds long.\n\n"
        f"Transcript (seconds in brackets):\n{_transcript_for_prompt(transcript)}\n\n"
        'Reply with ONLY a JSON object: {"clips": [{"start": <sec>, "end": <sec>, '
        '"title": "...", "reason": "..."}]}. Use numeric seconds.'
    )
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
    }
    url = base_url.rstrip("/") + "/chat/completions"

    for _ in range(retries):
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=120)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            logger.warning("LLM picker request failed, retrying: %s", exc)
            continue
        data = _extract_json(content)
        raw = data.get("clips") if isinstance(data, dict) else data
        valid = _validate_llm_clips(raw, transcript.duration or _dur(transcript), min_dur, max_dur, n)
        # Drop silent windows before resolving overlaps, so they cannot evict spoken ones.
        spoken = [c for c in valid if any(seg.end > c.start and seg.start < c.end for seg in transcript.segments)]
        clips = _select_non_overlapping(spoken, n)
        if clips:
            return clips
    return []


def _dur(transcript):
    return transcript.segments[-1].end if transcript.segments else 0.0


def _extract_json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        logger.debug("LLM reply is not bare JSON; searching for an embedded object")
    m = re.search(r"\{.*\}|\[.*\]", text or "", re.DOTALL)
    if m:
        try:
            return json.loads(m.group())
        except ValueError:
            return {}
    return {}


def pick_clips(transcript, n, min_dur, max_dur, picker="heuristic", **llm):
    if picker == "llm":
        clips = pick_llm(transcript, n, min_dur, max_dur, **llm)
        if clips:
            return clips
        # Fall through to heuristic so we always produce clips.
    return pick_heuristic(transcript, n, min_dur, max_dur)
