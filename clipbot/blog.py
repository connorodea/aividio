"""Phase 8 Content Flywheel (`CM-P8.2`): Deterministic verbatim Markdown blog / show-notes generator.

Builds a review-queue Markdown draft (`blog_draft.md`) strictly from a clip draft's verbatim `WordTiming`
turns—zero LLM/network calls, zero invented prose, speakers, or timestamps, and `status: draft` always.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .cards import (
    FlywheelGroundingError,
    coerce_word_timings,
    format_mm_ss,
    format_speaker_label,
    format_timestamp_pill,
    validate_safe_draft_id,
    verify_words_match_draft_and_transcript,
)
from .models import BlogDraftArtifact, ClipDraftRecord, WordTiming, WordToken
from .moments import _hook_score, is_sentence_ending, split_into_sentences
from .netguard import ensure_contained_path

BLOG_FILENAME = "blog_draft.md"


@dataclass(frozen=True)
class BlogTurnSection:
    """One timestamped, speaker-attributed verbatim transcript turn."""

    speaker: int
    speaker_label: str
    start_ms: int
    end_ms: int
    timestamp_tag: str
    word_start_idx: int
    word_end_idx: int
    verbatim_text: str


def _group_speaker_sections(words: Sequence[WordToken], max_sentences_per_section: int = 2) -> list[BlogTurnSection]:
    """Group verbatim `WordToken`s into contiguous speaker-attributed sections without altering any word."""
    sections: list[BlogTurnSection] = []
    start_idx = 0
    sent_count = 0

    for idx, tok in enumerate(words):
        next_tok = words[idx + 1] if idx + 1 < len(words) else None
        next_gap = (next_tok.start_ms - tok.end_ms) if next_tok is not None else 0
        if is_sentence_ending(tok.text, next_tok.text if next_tok else None, next_gap):
            sent_count += 1

        speaker_switches = next_tok is not None and next_tok.speaker != tok.speaker
        section_full = next_tok is not None and sent_count >= max_sentences_per_section
        is_last = idx == len(words) - 1

        if speaker_switches or section_full or is_last:
            chunk = words[start_idx : idx + 1]
            spk = chunk[0].speaker
            s_ms, e_ms = chunk[0].start_ms, chunk[-1].end_ms
            sections.append(
                BlogTurnSection(
                    speaker=spk,
                    speaker_label=format_speaker_label((spk,)),
                    start_ms=s_ms,
                    end_ms=e_ms,
                    timestamp_tag=f"[{format_mm_ss(s_ms)}]",
                    word_start_idx=start_idx,
                    word_end_idx=idx,
                    verbatim_text=" ".join(w.text for w in chunk),
                )
            )
            start_idx = idx + 1
            sent_count = 0

    return sections


def _select_pull_quote(words: Sequence[WordToken]) -> tuple[str, str, int]:
    """Select the highest-hook verbatim sentence span from `words` (never altering tokens)."""
    spans = split_into_sentences(words)
    best_span = max(spans, key=lambda sp: (_hook_score(sp.text)[0], -sp.start_ms))
    span_words = words[best_span.word_start : best_span.word_end + 1]
    speakers = tuple(sorted({w.speaker for w in span_words}))
    return best_span.text, format_speaker_label(speakers), best_span.start_ms


def verify_blog_grounding(
    pull_quote: str,
    sections: Sequence[BlogTurnSection],
    draft_words: Sequence[WordTiming | dict],
    *,
    raise_on_error: bool = True,
) -> bool:
    """Verify pull quote and all blog sections map 100% contiguously to `draft.words`."""
    try:
        words = coerce_word_timings(draft_words)
        if not sections:
            raise FlywheelGroundingError("blog sections are empty")

        pq_tokens = [t for t in pull_quote.split(" ") if t]
        if not pq_tokens or " ".join(pq_tokens) != pull_quote:
            raise FlywheelGroundingError("blog pull_quote is empty or whitespace-tampered")
        word_texts = [w.text for w in words]
        pq_matched = any(
            word_texts[i : i + len(pq_tokens)] == pq_tokens
            for i in range(max(0, len(word_texts) - len(pq_tokens) + 1))
        )
        if not pq_matched:
            raise FlywheelGroundingError("blog pull_quote is not a contiguous verbatim slice of draft.words")

        cursor = 0
        for idx, sec in enumerate(sections, start=1):
            if sec.word_start_idx != cursor or sec.word_end_idx < sec.word_start_idx or sec.word_end_idx >= len(words):
                raise FlywheelGroundingError(f"blog section {idx} word bounds are non-contiguous")
            chunk = words[sec.word_start_idx : sec.word_end_idx + 1]
            if any(w.speaker != sec.speaker for w in chunk):
                raise FlywheelGroundingError(f"blog section {idx} mixes speakers within a single-speaker turn")
            if sec.verbatim_text != " ".join(w.text for w in chunk):
                raise FlywheelGroundingError(f"blog section {idx} text deviates from verbatim ASR words")
            if sec.start_ms != chunk[0].start_ms or sec.end_ms != chunk[-1].end_ms:
                raise FlywheelGroundingError(f"blog section {idx} timestamps deviate from verbatim word bounds")
            if sec.timestamp_tag != f"[{format_mm_ss(sec.start_ms)}]":
                raise FlywheelGroundingError(f"blog section {idx} timestamp tag mismatch")
            cursor = sec.word_end_idx + 1

        if cursor != len(words):
            raise FlywheelGroundingError("blog sections do not cover all verbatim words of the draft")
        return True
    except FlywheelGroundingError:
        if raise_on_error:
            raise
        return False


def _yaml_str(value: str) -> str:
    """Encode a string scalar safely for YAML 1.2 frontmatter (JSON double-quoted string)."""
    return json.dumps(str(value or ""), ensure_ascii=False)


def generate_blog_draft(
    draft: ClipDraftRecord,
    output_dir: str | Path,
    *,
    transcript_words: Sequence[WordTiming | dict] | None = None,
) -> BlogDraftArtifact:
    """Generate a deterministic verbatim Markdown blog/show-notes draft (`blog_draft.md`) atomically."""
    safe_id = validate_safe_draft_id(draft.id)
    words = coerce_word_timings(draft.words)
    verify_words_match_draft_and_transcript(draft, words, transcript_words=transcript_words)

    sections = _group_speaker_sections(words)
    pull_quote, pull_speaker, pull_start_ms = _select_pull_quote(words)
    verify_blog_grounding(pull_quote, sections, words, raise_on_error=True)

    speakers = tuple(sorted({w.speaker for w in words}))
    speakers_yaml = "[" + ", ".join(str(s) for s in speakers) + "]"
    window_pill = format_timestamp_pill(draft.start_ms, draft.end_ms)
    clean_title = " ".join((draft.title or "Clip Draft").split()).strip() or "Clip Draft"

    lines: list[str] = [
        "---",
        f"title: {_yaml_str(clean_title)}",
        f"draft_id: {_yaml_str(safe_id)}",
        "status: draft",
        "draft_only: true",
        "auto_published: false",
        f"source: {_yaml_str(draft.source)}",
        f"source_title: {_yaml_str(draft.source_title)}",
        f"start_ms: {int(draft.start_ms)}",
        f"end_ms: {int(draft.end_ms)}",
        f"speakers: {speakers_yaml}",
        f"hashtags: {_yaml_str(draft.hashtags)}",
        "---",
        "",
        f"# {clean_title}",
        "",
        f"*Draft review required — verbatim ASR transcript {window_pill} (never auto-published).*",
        "",
        f'> "{pull_quote}"',
        f"> — {pull_speaker} ([{format_mm_ss(pull_start_ms)}])",
        "",
    ]

    for sec in sections:
        lines.append(f"## {sec.timestamp_tag} {sec.speaker_label}")
        lines.append("")
        lines.append(sec.verbatim_text)
        lines.append("")

    if draft.hashtags.strip():
        lines.append(f"**Tags:** {draft.hashtags.strip()}")
        lines.append("")

    markdown = "\n".join(lines)

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    flywheel_dir = ensure_contained_path(out_root / "flywheel" / safe_id, out_root)
    flywheel_dir.mkdir(parents=True, exist_ok=True)

    final_md = ensure_contained_path(flywheel_dir / BLOG_FILENAME, flywheel_dir)
    if final_md.is_symlink():
        raise PermissionError("refusing to overwrite symlink in flywheel directory")

    uid = uuid.uuid4().hex[:8]
    tmp_md = ensure_contained_path(flywheel_dir / f".{BLOG_FILENAME}.partial.{uid}", flywheel_dir)
    try:
        tmp_md.write_text(markdown, encoding="utf-8")
        tmp_md.replace(final_md)
    finally:
        tmp_md.unlink(missing_ok=True)

    return BlogDraftArtifact(
        draft_id=safe_id,
        title=clean_title,
        filename=BLOG_FILENAME,
        path=str(final_md),
        markdown=markdown,
        pull_quote=pull_quote,
        section_count=len(sections),
        start_ms=draft.start_ms,
        end_ms=draft.end_ms,
        speakers=speakers,
        status="draft",
        draft_only=True,
        auto_published=False,
    )
