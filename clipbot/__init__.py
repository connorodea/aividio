"""Grok-style multi-bot long-form video clipping engine for clip-machine.

Chained bots:
  1. Scout Bot      (clipbot.scout)     - YouTube channel / playlist & Podcast RSS discovery + deduplication
  2. ASR Engine     (clipbot.asr)       - Configurable Deepgram Nova-3 + local faster-whisper + speaker diarization
  3. Moment Bot     (clipbot.moments)   - 20-90s single-idea sentence-boundary highlight finder + virality scorer
  4. Reframe/Render (clipbot.reframe,   - Smart 9:16 speaker/face crop + 2-speaker podcast split-screen +
                     clipbot.captions)    burned-in word-by-word animated captions
  5. QA Guardrail   (clipbot.qa)        - Verifies verbatim transcript/speaker/timestamp grounding & 1080x1920 MP4
  6. Handoff Bot    (clipbot.handoff)   - Notion database & signed webhook draft handoff after human approval
"""

from .blog import generate_blog_draft, verify_blog_grounding
from .cards import (
    FlywheelError,
    FlywheelGroundingError,
    generate_quote_cards,
    verify_cards_grounding,
)
from .models import (
    BlogDraftArtifact,
    ClipDraftRecord,
    HandoffReceipt,
    MomentCandidate,
    PipelineRunRequest,
    QAReport,
    QuoteCardSlide,
    TranscriptResult,
    ViralityScore,
    WatchlistRecord,
    WordTiming,
    WordToken,
)
from .pipeline import ClipBotPipeline

__all__ = [
    "BlogDraftArtifact",
    "ClipBotPipeline",
    "ClipDraftRecord",
    "FlywheelError",
    "FlywheelGroundingError",
    "HandoffReceipt",
    "MomentCandidate",
    "PipelineRunRequest",
    "QAReport",
    "QuoteCardSlide",
    "TranscriptResult",
    "ViralityScore",
    "WatchlistRecord",
    "WordTiming",
    "WordToken",
    "generate_blog_draft",
    "generate_quote_cards",
    "verify_blog_grounding",
    "verify_cards_grounding",
]
