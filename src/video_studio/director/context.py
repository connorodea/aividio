"""What every stage gets: the job, its settings and template, LLM access, media sources and earlier artifacts."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel

from video_studio.config import Settings
from video_studio.director.llm import Chat, Director
from video_studio.director.models import Candidate, GateResult
from video_studio.providers.base import MediaProvider, TTSProvider
from video_studio.templates import Template
from video_studio.timeline import VERTICAL_CANVAS, Canvas

if TYPE_CHECKING:
    from video_studio.pipeline import CaptionChoice
    from video_studio.research import FactSheet, Researcher
    from video_studio.templates import Look


class StockSource(Protocol):
    """Stock search returning candidates with a local thumbnail; `fetch` downloads the full file when chosen."""

    name: str

    def search(
        self,
        query: str,
        kind: str,
        n: int,
        page: int,
        thumbs: Path,
        exclude: set[str],
        subject: str = "",
        avoid: list[str] | None = None,
        rank: str = "",
        per_page: int = 20,
        *,
        canvas: Canvas = VERTICAL_CANVAS,
    ) -> list[Candidate]: ...

    def fetch(self, candidate: Candidate, dest_dir: Path) -> Path: ...


class ImageSource(Protocol):
    """Text-to-image generation; returns already-downloaded candidates and their cost in USD."""

    name: str

    def available(self) -> bool: ...

    def generate(
        self, prompt: str, n: int, dest_dir: Path, tag: str, *, canvas: Canvas = VERTICAL_CANVAS
    ) -> tuple[list[Candidate], float]: ...


class Aligner(Protocol):
    def words(self, wav_path: Path) -> list: ...


@dataclass
class DirectorDeps:
    chat: Chat
    tts: Callable[[str | None, float], TTSProvider]  # (voice, speed) -> provider
    stock: StockSource | None = None
    images: ImageSource | None = None  # primary AI images: Replicate, or fal when Replicate is not configured
    images_backup: ImageSource | None = None  # fal when Replicate is primary and a fal key is set
    images_fallback: ImageSource | None = None  # used when `images` is unavailable or fails (OpenRouter images)
    researcher: "Researcher | None" = None
    aligner: Callable[[], Aligner | None] = lambda: None
    # Offline fallback when no stock source is configured: one still per shot.
    fallback_media: MediaProvider | None = None
    # The job's chosen Kokoro voice (POST /v1/jobs `voice`); None uses the template's voice.
    voice: str | None = None
    generated_images_only: bool = False


@dataclass
class Ctx:
    topic: str
    job_dir: Path
    settings: Settings
    template: Template
    director: Director
    deps: DirectorDeps
    max_duration_ms: int | None = None
    seed: str = ""
    progress: Callable[[str, float, str], None] = lambda _s, _f, _d: None
    artifacts: dict[str, BaseModel] = field(default_factory=dict)
    sheet: "FactSheet | None" = None
    ai_rescues: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    check_cancelled: Callable[[str], None] = lambda _stage: None
    style_bible: dict | None = None
    look: "Look | None" = None
    captions: "CaptionChoice | None" = None
    library_media: dict | None = None
    brand_kit_id: object | None = None
    lower_thirds: tuple[dict, ...] = ()
    character_id: object | None = None
    character_identity_hash: str | None = None
    tenant_id: object | None = None

    def take_ai_shot(self) -> bool:
        """Reserve one AI image for a stock shot nothing matched; planned AI shots and rescues share the limit."""
        shots = self.artifacts.get("shots")
        planned = sum(s.source == "ai_image" for s in shots.shots) if shots is not None else 0  # type: ignore[attr-defined]
        with self._lock:
            if planned + self.ai_rescues >= self.settings.director_max_ai_shots:
                return False
            self.ai_rescues += 1
            return True

    @property
    def dir(self) -> Path:
        return self.job_dir / "director"

    def note(self, stage: str, fraction: float, detail: str) -> None:
        self.progress(stage, fraction, detail)


def judged(
    total: float | None,
    threshold: float,
    problems: list[str],
    feedback: str = "",
    deterministic: list[str] | None = None,
) -> GateResult:
    """Combine deterministic problems with a judge's total. A missing total (judge skipped) is a degraded pass."""
    hard = list(deterministic or [])
    if total is None:
        return GateResult(passed=not hard, problems=hard, feedback="\n".join(hard), degraded=True, threshold=threshold)
    passed = not hard and total >= threshold
    low = [] if total >= threshold else [f"judge score {total:.1f} is below {threshold:.1f}"]
    return GateResult(
        passed=passed,
        score=round(total, 2),
        threshold=threshold,
        problems=hard + low + problems if not passed else problems,
        feedback="\n".join([*hard, *low, *problems, feedback]).strip(),
    )


def checked(problems: list[str]) -> GateResult:
    """A deterministic-only gate."""
    return GateResult(passed=not problems, problems=problems, feedback="\n".join(problems))


def revision(ctx: Ctx, stage: str, feedback: str, what: str) -> str:
    """Retry instructions: the previous draft plus what was wrong with it, so the writer edits instead of starting
    over (a fresh draft fixes the old problems and brings new ones)."""
    previous = ctx.artifacts.get(stage)
    if previous is None:
        return f"\n\nThe previous {what} was rejected. Fix this:\n{feedback}"
    draft = previous.model_dump_json(exclude_none=True)
    return (
        f"\n\nYour previous {what} was rejected. Revise it: keep what works and change only what the problems "
        f"below require.\nPrevious {what}:\n{draft}\nProblems:\n{feedback}"
    )
