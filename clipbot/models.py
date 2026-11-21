"""Typed data models for the Grok-style Clip Bot pipeline."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

ASRProviderName = Literal["auto", "deepgram", "faster-whisper", "srt"]
LayoutMode = Literal["auto", "speaker_crop", "split_screen", "quote_card"]
CaptionStyleName = Literal["pop", "highlight", "boxed", "sweep"]
DraftStatus = Literal["draft", "approved", "rejected", "handed_off"]
CardFormatName = Literal["1080x1350", "1080x1920"]


@dataclass(frozen=True)
class WordToken:
    """One verbatim spoken word with millisecond timestamps and speaker index."""

    text: str
    start_ms: int
    end_ms: int
    speaker: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


# Public alias used by Phase 8 Content Flywheel specs & callers
WordTiming = WordToken


@dataclass(frozen=True)
class TranscriptResult:
    """Full verbatim word-timed transcript produced by an ASR provider."""

    words: tuple[WordToken, ...]
    language: str
    provider: str
    speaker_count: int

    def as_dict(self) -> dict:
        return {
            "words": [w.as_dict() for w in self.words],
            "language": self.language,
            "provider": self.provider,
            "speaker_count": self.speaker_count,
        }


@dataclass(frozen=True)
class ViralityScore:
    """0-100 multi-axis virality estimate computed from verbatim speech structure."""

    total: int
    hook_strength: int
    shareability: int
    story_quality: int
    emotional_impact: int

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class MomentCandidate:
    """A single-idea sentence-bounded highlight window grounded strictly in source words."""

    start_ms: int
    end_ms: int
    title: str
    quote_text: str
    words: tuple[WordToken, ...]
    speakers: tuple[int, ...]
    score: float
    reasons: tuple[str, ...]
    virality: ViralityScore
    hashtags: str = "#PodcastClips #Highlights #Shorts"
    highlight_word: str | None = None

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)

    def as_dict(self) -> dict:
        return {
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "title": self.title,
            "quote_text": self.quote_text,
            "words": [w.as_dict() for w in self.words],
            "speakers": list(self.speakers),
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
            "virality": self.virality.as_dict(),
            "hashtags": self.hashtags,
            "highlight_word": self.highlight_word,
        }


@dataclass(frozen=True)
class QAReport:
    """Automated guardrail checks ensuring no hallucinated quotes/timestamps and valid 9:16 output."""

    passed: bool
    duration_ok: bool
    sentence_bounds_ok: bool
    verbatim_grounded: bool
    speakers_grounded: bool
    timestamps_monotonic: bool
    media_valid: bool
    draft_only: bool
    width: int
    height: int
    duration_ms: int
    has_audio: bool
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {**asdict(self), "notes": list(self.notes)}


@dataclass
class PipelineRunRequest:
    """Parameters for running the multi-bot clipping pipeline on a recording or URL."""

    source: str  # local file path or URL
    min_seconds: int = 20
    max_seconds: int = 90
    max_clips: int = 5
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"
    language: str | None = None
    hashtags: str = "#Clips #Podcast #Highlights"
    srt_path: str | None = None
    watchlist_id: str | None = None
    tenant_id: str = "default"
    is_admin: bool = True
    pre_reserved_seconds: int = 0


@dataclass
class ClipDraftRecord:
    """A saved draft clip awaiting human review (never auto-published)."""

    id: str
    run_id: str
    source: str
    source_title: str
    clip_index: int
    status: DraftStatus
    title: str
    quote_text: str
    hashtags: str
    start_ms: int
    end_ms: int
    duration_ms: int
    speakers: list[int]
    asr_provider: str
    layout_used: str
    caption_style: str
    virality: dict[str, int]
    qa: dict
    mp4_path: str
    srt_path: str
    vtt_path: str
    words: list[dict] = field(default_factory=list)
    handoff: dict | None = None
    created_at: str = ""
    updated_at: str = ""
    watchlist_id: str | None = None
    flywheel: dict | None = None
    tenant_id: str = "default"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class WatchlistRecord:
    """A recurring 24/7 scouting & clipping routine polling a channel or podcast feed into drafts."""

    id: str
    name: str
    source_type: Literal["youtube_channel", "podcast_rss", "playlist"]
    feed_url: str
    interval_minutes: int = 60
    min_seconds: int = 20
    max_seconds: int = 90
    max_clips: int = 3
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"
    status: Literal["active", "paused"] = "active"
    seen_ids: list[str] = field(default_factory=list)
    last_checked_at: str | None = None
    last_error: str | None = None
    created_at: str = ""
    tenant_id: str = "default"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class HandoffReceipt:
    """Receipt from handing off an APPROVED draft clip to Notion or a social scheduler webhook."""

    target: Literal["notion", "webhook"]
    ok: bool
    draft_id: str
    external_id: str | None
    publish_mode: str
    detail: str
    delivered_at: str

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class QuoteCardSlide:
    """One rendered verbatim ASR quote-card slide in a 4:5 (1080x1350) or 9:16 (1080x1920) carousel."""

    slide_index: int
    slide_count: int
    format: CardFormatName
    aspect_ratio: Literal["4:5", "9:16"]
    width: int
    height: int
    quote_text: str
    word_start_idx: int
    word_end_idx: int
    start_ms: int
    end_ms: int
    speakers: tuple[int, ...]
    speaker_label: str
    timestamp_pill: str
    filename: str
    path: str
    status: Literal["draft"] = "draft"
    draft_only: bool = True
    auto_published: bool = False

    def as_dict(self) -> dict:
        data = asdict(self)
        data["speakers"] = list(self.speakers)
        return data


@dataclass(frozen=True)
class BlogDraftArtifact:
    """Deterministic Markdown show-notes / blog draft built strictly from verbatim ASR word turns."""

    draft_id: str
    title: str
    filename: str
    path: str
    markdown: str
    pull_quote: str
    section_count: int
    start_ms: int
    end_ms: int
    speakers: tuple[int, ...]
    status: Literal["draft"] = "draft"
    draft_only: bool = True
    auto_published: bool = False

    def as_dict(self) -> dict:
        data = asdict(self)
        data["speakers"] = list(self.speakers)
        return data
