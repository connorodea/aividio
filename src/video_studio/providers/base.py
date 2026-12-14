"""Provider interfaces. Every external capability sits behind one of these."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from video_studio.timeline import Provenance


@dataclass(frozen=True)
class Script:
    title: str
    sentences: list[str]
    search_terms: list[str] = field(default_factory=list)
    # User-script markup (script_text.py). None: every sentence is its own scene with no extra pause.
    scenes: list[int] | None = None  # scene index per sentence, 0-based and non-decreasing
    pauses_ms: list[int] | None = None  # extra silence after each sentence
    lead_ms: int = 0  # silence before the first sentence
    notes: list[str] | None = None  # visual note per scene ("" = none)
    # Multi-speaker dialogue and AI news scripts (VS-10-011).
    speakers: list[str] | None = None  # speaker id per sentence
    speaker_voices: dict[str, dict] | None = None  # speaker_id -> {name, voice, speed, ...}
    sources: list[dict] | None = None  # cited public HTTPS sources (news mode)
    dialogue_mode: str | None = None  # "dialogue" | "news"
    description: str | None = None  # pre-built description citing sources
    show_speaker_labels: bool = True
    # True for user-authored custom scripts and uploaded voiceovers whose scene boundaries/timing must be preserved.
    user_authored: bool = False

    def scene_of(self) -> list[int]:
        return self.scenes if self.scenes is not None else list(range(len(self.sentences)))

    def pauses(self) -> list[int]:
        return self.pauses_ms if self.pauses_ms is not None else [0] * len(self.sentences)


# Script styles a draft can ask for (POST /v1/drafts), each with the direction given to an LLM writer.
SCRIPT_STYLES = {
    "listicle": "a numbered list: announce how many points there are, then give each one in turn",
    "story": "a short story with a character, a problem and a turning point",
    "how-to": "practical steps in order, each one an instruction the viewer can follow",
    "news": "a news report: lead with what happened, then why it matters",
    "motivational": "a direct, encouraging talk that ends with one thing the viewer can do today",
}


class ScriptProvider(Protocol):
    name: str

    def generate(self, topic: str, style: str | None = None) -> Script: ...


@dataclass(frozen=True)
class MediaResult:
    path: Path
    kind: str  # "image" | "video"
    provenance: Provenance


class MediaProvider(Protocol):
    name: str

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult: ...


class TTSProvider(Protocol):
    name: str

    def synthesize(self, text: str, out_path: Path) -> Path:
        """Write a mono 16-bit PCM WAV for `text` to `out_path` and return it."""
        ...


class ProviderError(RuntimeError):
    """A provider failed. `retryable` tells the job runner whether to retry."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable
