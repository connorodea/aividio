"""Moment detection & virality scoring along strict sentence boundaries (20-90s single-idea clips).

Guarantees:
  - Every candidate clip is a contiguous slice of `TranscriptResult.words` (zero invented words, speakers, or times).
  - Clips snap strictly to sentence starts and terminal sentence punctuation (`.`, `?`, `!`).
  - Default bounds are 20-90 seconds (configurable 5-300s).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

from .models import MomentCandidate, TranscriptResult, ViralityScore, WordToken
from .netguard import request_bytes, sanitize_error_message

logger = logging.getLogger(__name__)

SENTENCE_ENDINGS = (".", "?", "!")
_TITLE_ABBREVS = frozenset(
    {
        "dr.",
        "mr.",
        "mrs.",
        "ms.",
        "prof.",
        "rev.",
        "gen.",
        "col.",
        "lt.",
        "sgt.",
        "sen.",
        "rep.",
        "gov.",
        "pres.",
        "st.",
        "vs.",
        "e.g.",
        "i.e.",
        "fig.",
        "no.",
        "vol.",
        "approx.",
    }
)
_SUFFIX_ABBREVS = frozenset({"jr.", "sr.", "inc.", "ltd.", "corp.", "co.", "etc."})
_MULTI_DOT_ACRONYM_RE = re.compile(r"^(?:[A-Za-z]\.){2,}$")
_SINGLE_INITIAL_RE = re.compile(r"^[A-Z]\.$")

HOOK_WORDS = frozenset(
    {
        "why",
        "how",
        "secret",
        "mistake",
        "truth",
        "never",
        "stop",
        "biggest",
        "nobody",
        "everyone",
        "lesson",
        "rule",
        "problem",
        "reason",
    }
)
CONTRAST_WORDS = frozenset({"but", "however", "actually", "instead", "until", "except", "yet", "truth"})
EMOTION_WORDS = frozenset(
    [
        "love",
        "hate",
        "fear",
        "scared",
        "terrified",
        "angry",
        "shocked",
        "insane",
        "crazy",
        "unbelievable",
        "proud",
        "joy",
        "excited",
        "disaster",
        "nightmare",
        "brilliant",
        "terrible",
        "wild",
        "obsession",
        "breakthrough",
    ]
)
ADDRESS_WORDS = frozenset({"you", "your", "you're", "yours"})
STOPWORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "to",
        "of",
        "in",
        "on",
        "at",
        "for",
        "with",
        "from",
        "by",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "that",
        "this",
        "these",
        "those",
        "it",
        "its",
        "they",
        "them",
        "their",
        "we",
        "us",
        "our",
        "i",
        "me",
        "my",
        "he",
        "him",
        "his",
        "she",
        "her",
    ]
)


@dataclass(frozen=True)
class SentenceSpan:
    """One complete sentence grounded to exact word indices `[word_start, word_end]` inclusive."""

    word_start: int
    word_end: int
    start_ms: int
    end_ms: int
    text: str
    ends_sentence: bool


def is_sentence_ending(token_text: str, next_token_text: str | None = None, next_gap_ms: int = 0) -> bool:
    """Return True if `token_text` closes a sentence (avoiding false splits on Dr., U.S., e.g., etc.)."""
    core = (token_text or "").strip().rstrip("\"'’)”]")
    if not core.endswith(SENTENCE_ENDINGS):
        return False
    if core.endswith(("?", "!")):
        return True
    low = core.lower()
    if low in _TITLE_ABBREVS:
        return False
    if _SINGLE_INITIAL_RE.fullmatch(core):
        return False
    if _MULTI_DOT_ACRONYM_RE.fullmatch(core) or low in _SUFFIX_ABBREVS:
        if next_token_text is not None and next_gap_ms < 600:
            return False
        return next_token_text is None or next_gap_ms >= 600
    return True


def split_text_sentences(text: str) -> list[str]:
    """Abbreviation-aware sentence splitter for plain text."""
    tokens = [t for t in " ".join((text or "").split()).split(" ") if t]
    if not tokens:
        return []
    out: list[str] = []
    buf: list[str] = []
    for i, tok in enumerate(tokens):
        buf.append(tok)
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if is_sentence_ending(tok, nxt, 0) or i == len(tokens) - 1:
            out.append(" ".join(buf))
            buf = []
    return out


def split_into_sentences(
    words: Sequence[WordToken], max_pause_ms: int = 1200, max_span_ms: int = 14_000
) -> list[SentenceSpan]:
    """Group verbatim ASR words into sentence spans along punctuation or long speaker pauses."""
    spans: list[SentenceSpan] = []
    if not words:
        return spans
    start_idx = 0
    for i, tok in enumerate(words):
        next_tok = words[i + 1].text if i + 1 < len(words) else None
        next_gap = (words[i + 1].start_ms - tok.end_ms) if i + 1 < len(words) else 0
        ended_punct = is_sentence_ending(tok.text, next_tok, next_gap)
        speaker_changed = (i + 1 < len(words)) and (words[i + 1].speaker != tok.speaker) and next_gap >= 400
        too_long = (tok.end_ms - words[start_idx].start_ms) >= max_span_ms and next_gap >= 250
        if ended_punct or next_gap >= max_pause_ms or speaker_changed or too_long or i == len(words) - 1:
            chunk = words[start_idx : i + 1]
            text = " ".join(w.text for w in chunk).strip()
            spans.append(
                SentenceSpan(
                    word_start=start_idx,
                    word_end=i,
                    start_ms=chunk[0].start_ms,
                    end_ms=chunk[-1].end_ms,
                    text=text,
                    ends_sentence=ended_punct,
                )
            )
            start_idx = i + 1
    return spans


def _pct(val: float) -> int:
    return max(0, min(100, round(val * 100)))


def _hook_score(first_sentence: str) -> tuple[float, list[str]]:
    reasons: list[str] = []
    score = 0.0
    clean = first_sentence.strip()
    if clean.endswith("?"):
        score += 1.1
        reasons.append("hook:question")
    nums = re.findall(r"\b\d+(?:\.\d+)?%?\b", clean)
    if nums:
        score += 0.9
        reasons.append(f"hook:number({nums[0]})")
    lower_words = re.findall(r"[a-z']+", clean.lower())
    hits = sorted({w for w in lower_words if w in HOOK_WORDS})
    if hits:
        score += min(1.2, 0.55 * len(hits))
        reasons.append("hook:trigger(" + ",".join(hits[:3]) + ")")
    if any(w in ADDRESS_WORDS for w in lower_words[:10]):
        score += 0.45
        reasons.append("hook:direct-you")
    return score, reasons


def _density_score(wps: float) -> float:
    return max(0.0, 2.0 - 0.8 * abs(wps - 2.55))


def score_virality(text: str, wps: float, *, clean_start: bool, clean_end: bool) -> ViralityScore:
    words = re.findall(r"[a-z']+", text.lower())
    n = max(1, len(words))
    sentences = split_text_sentences(text)
    first_sent = sentences[0] if sentences else text
    hook_raw, _ = _hook_score(first_sent)
    hook_strength = _pct(hook_raw / 2.4)
    story = (0.45 if clean_end else 0.1) + (0.25 if clean_start else 0.0) + 0.30 * min(_density_score(wps) / 2.0, 1.0)
    emotion_hits = sum(w in EMOTION_WORDS for w in words) + text.count("!")
    emotional_impact = _pct(min(1.0, emotion_hits / max(1.0, n / 28.0)))
    avg_len = n / max(1, len(sentences))
    numbers = len(re.findall(r"\b\d+(?:\.\d+)?\b", text))
    shareable = (
        0.30 * min(1.0, sum(w in ADDRESS_WORDS for w in words) / max(1.0, n / 25.0))
        + 0.25 * min(numbers, 2) / 2.0
        + 0.25 * min(sum(w in CONTRAST_WORDS for w in words), 2) / 2.0
        + 0.20 * (1.0 if avg_len <= 16 else max(0.0, 1.0 - (avg_len - 16) / 20.0))
    )
    s_pct, st_pct = _pct(shareable), _pct(story)
    total = round(0.35 * hook_strength + 0.25 * s_pct + 0.25 * st_pct + 0.15 * emotional_impact)
    return ViralityScore(
        total=max(0, min(100, total)),
        hook_strength=hook_strength,
        shareability=s_pct,
        story_quality=st_pct,
        emotional_impact=emotional_impact,
    )


def derive_title_and_highlight(text: str, max_chars: int = 64) -> tuple[str, str | None]:
    """Derive a punchy verbatim title and highlight keyword strictly from the clip's own words."""
    sentences = split_text_sentences(text)
    first = sentences[0].strip() if sentences else " ".join(text.split()).strip()
    if len(first) > max_chars:
        first = first[:max_chars].rsplit(" ", 1)[0]
    title = first.rstrip(" ,;:-.")
    if title:
        title = title[0].upper() + title[1:]
    candidates = [
        re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", w)
        for w in first.split()
    ]
    salient = [w for w in candidates if len(w) >= 4 and w.lower() not in STOPWORDS]
    highlight = max(salient, key=lambda w: (w.lower() in HOOK_WORDS or w.lower() in EMOTION_WORDS, len(w))) if salient else None
    return title or "Highlight Clip", highlight


def derive_hashtags(text: str, base_hashtags: str = "#PodcastClips #Shorts") -> str:
    """Extract up to 2 topical tags from verbatim words + base hashtags."""
    words = [w for w in re.findall(r"[A-Za-z]{5,}", text) if w.lower() not in STOPWORDS]
    freq: dict[str, int] = {}
    for w in words:
        key = w.lower()
        freq[key] = freq.get(key, 0) + 1
    top = sorted(freq.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:2]
    auto_tags = [f"#{k.capitalize()}" for k, _ in top]
    existing = [t for t in base_hashtags.split() if t.startswith("#")]
    merged: list[str] = []
    for tag in [*auto_tags, *existing]:
        if tag.lower() not in {m.lower() for m in merged}:
            merged.append(tag)
    return " ".join(merged[:4]) or "#Clips #Shorts"


def _optional_llm_rerank(candidates: list[MomentCandidate], count: int) -> list[MomentCandidate] | None:
    """If OPENROUTER_API_KEY is set, let an LLM rank the pre-verified verbatim candidates without altering words/times."""
    key = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("VS_OPENROUTER_API_KEY") or "").strip()
    if not key or len(candidates) <= 1:
        return None
    pool = candidates[:12]
    model = os.environ.get("CLIPBOT_LLM_MODEL", "anthropic/claude-haiku-4.5")
    listing = [
        {
            "idx": idx,
            "duration_s": round(c.duration_ms / 1000, 1),
            "heuristic_virality": c.virality.total,
            "verbatim_excerpt": c.quote_text[:360],
        }
        for idx, c in enumerate(pool)
    ]
    prompt = (
        "Pick the strongest single-idea short-form highlight clips from these verbatim transcript windows. "
        "Return ONLY JSON: {\"picks\": [idx, ...]} with up to "
        f"{count} non-overlapping indices ordered best-first. Never invent text.\n\n"
        + json.dumps(listing)
    )
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 200,
        }
    ).encode("utf-8")
    try:
        resp = request_bytes(
            "https://openrouter.ai/api/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            body=body,
            allow_http=False,
            allow_loopback=False,
            timeout_s=20.0,
            max_bytes=1_048_576,
            max_retries=1,
        )
        if not (200 <= resp.status < 300):
            logger.warning("LLM rerank returned HTTP %s; falling back to heuristic ranking", resp.status)
            return None
        data = json.loads(resp.body.decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        try:
            parsed = json.loads(content)
        except ValueError:
            match = re.search(r"\{.*?\}", content, re.DOTALL)
            if not match:
                return None
            parsed = json.loads(match.group(0))
        picks = parsed.get("picks", [])
        if not isinstance(picks, list):
            return None
        chosen: list[MomentCandidate] = []
        for idx in picks:
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(pool):
                cand = pool[idx]
                if any(not (cand.end_ms <= prev.start_ms or cand.start_ms >= prev.end_ms) for prev in chosen):
                    continue
                chosen.append(cand)
                if len(chosen) >= count:
                    break
        return chosen or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM rerank failed (%s); falling back to heuristic ranking", sanitize_error_message(exc))
        return None


def find_highlight_moments(
    transcript: TranscriptResult,
    min_seconds: int = 20,
    max_seconds: int = 90,
    max_clips: int = 5,
    base_hashtags: str = "#PodcastClips #Shorts",
) -> list[MomentCandidate]:
    """Find top non-overlapping 20-90s single-idea clips strictly along sentence boundaries."""
    if min_seconds < 5 or max_seconds > 300 or min_seconds > max_seconds:
        raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")

    words = transcript.words
    if not words:
        return []
    sentences = split_into_sentences(words)
    min_ms, max_ms = min_seconds * 1000, max_seconds * 1000

    pool: list[MomentCandidate] = []
    for i, first in enumerate(sentences):
        clean_start = (i == 0 and not first.text.lstrip("\"'“‘(")[:1].islower()) or (
            i > 0 and sentences[i - 1].ends_sentence
        )
        for j in range(i, len(sentences)):
            last = sentences[j]
            dur_ms = last.end_ms - first.start_ms
            if dur_ms < min_ms:
                continue
            if dur_ms > max_ms:
                break
            if not last.ends_sentence:
                continue
            slice_words = words[first.word_start : last.word_end + 1]
            text = " ".join(w.text for w in slice_words).strip()
            alpha_words = re.findall(r"[A-Za-z']+", text)
            wps = len(alpha_words) / max(0.1, dur_ms / 1000.0)
            hook, reasons = _hook_score(first.text)
            density = _density_score(wps)
            clean_end = last.ends_sentence

            sweet_spot = 0.6 if 22_000 <= dur_ms <= 68_000 else 0.2
            score = (
                2.0 * hook
                + 1.4 * density
                + 1.2
                + (0.7 if clean_start else -0.75)
                + sweet_spot
            )
            reasons.append(f"density:{wps:.2f}wps")
            if clean_start and clean_end:
                reasons.append("bounds:sentence-aligned")

            virality = score_virality(text, wps, clean_start=clean_start, clean_end=clean_end)
            title, highlight = derive_title_and_highlight(text)
            speakers = tuple(sorted({w.speaker for w in slice_words}))
            pool.append(
                MomentCandidate(
                    start_ms=first.start_ms,
                    end_ms=last.end_ms,
                    title=title,
                    quote_text=text,
                    words=slice_words,
                    speakers=speakers,
                    score=score,
                    reasons=tuple(reasons),
                    virality=virality,
                    hashtags=derive_hashtags(text, base_hashtags),
                    highlight_word=highlight,
                )
            )

    pool.sort(key=lambda c: (-c.score, -c.virality.total, c.start_ms))

    reranked = _optional_llm_rerank(pool[:12], max_clips)
    if reranked:
        return sorted(reranked, key=lambda c: c.start_ms)

    selected: list[MomentCandidate] = []
    for cand in pool:
        if len(selected) >= max_clips:
            break
        if any(not (cand.end_ms <= s.start_ms or cand.start_ms >= s.end_ms) for s in selected):
            continue
        selected.append(cand)
    return sorted(selected, key=lambda c: c.start_ms)
