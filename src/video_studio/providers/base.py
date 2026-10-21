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


class ScriptProvider(Protocol):
    name: str

    def generate(self, topic: str) -> Script: ...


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
