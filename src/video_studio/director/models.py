"""Typed artifacts, one per director stage. Each is written to <job>/director/<NN>_<stage>.json.

The models double as the JSON schemas the LLM stages must return (validated with pydantic), so a malformed or
out-of-range reply is caught before any deterministic gate runs.
"""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, field_validator

from video_studio.director.pacing import MAX_SCRIPT_LINES, MAX_SHOTS
from video_studio.director.speech import pronounce

Score = float  # 0-10 on every rubric


def _beat_id(value: object) -> object:
    """Models write beat ids as b1, B1, beat1 or 1; all mean b1."""
    text = str(value)
    if isinstance(value, int) or re.fullmatch(r"\s*(?:b|beat)?\s*_?\d{1,2}\s*", text, re.I):
        return f"b{int(re.sub(r'[^0-9]', '', text))}"
    return value


BeatId = Annotated[str, BeforeValidator(_beat_id), Field(pattern=r"^b\d{1,2}$")]


class Brief(BaseModel):
    audience: str = Field(min_length=3, max_length=500)
    goal: str = Field(min_length=3, max_length=500, description="What the viewer should know or feel at the end")
    tone: str = Field(min_length=3, max_length=200)
    length_s: int = Field(ge=5, le=300, description="Target spoken length in seconds")
    key_message: str = Field(min_length=3, max_length=500)


class Hook(BaseModel):
    text: str = Field(min_length=3, max_length=160, description="The first spoken line, under 3 seconds")
    on_screen: str = Field(min_length=1, max_length=120, description="Bold text shown over the first shot")
    device: str = Field(default="", max_length=120, description="question, surprising fact, myth, stakes, ...")


class Angle(BaseModel):
    angle: str = Field(min_length=3, max_length=600, description="The single take that makes this video worth it")
    hooks: list[Hook] = Field(min_length=3, max_length=3)


class HookScore(BaseModel):
    index: int = Field(ge=0, le=2)
    scores: dict[str, Score]
    total: Score = Field(ge=0, le=10)
    note: str = ""


class AngleDecision(BaseModel):
    """The judge's pick among the three hooks; stored next to the angle."""

    hooks: list[HookScore]
    chosen: int = Field(ge=0, le=2)
    feedback: str = ""


class Beat(BaseModel):
    id: BeatId
    role: Literal["hook", "setup", "point", "turn", "payoff", "close"]
    purpose: str = Field(min_length=3, max_length=400)
    start_s: float = Field(ge=0)
    duration_s: float = Field(gt=0, le=60)


class Outline(BaseModel):
    beats: list[Beat] = Field(min_length=2, max_length=20)

    @property
    def total_s(self) -> float:
        return round(sum(b.duration_s for b in self.beats), 2)


class Line(BaseModel):
    beat: BeatId
    text: str = Field(min_length=1, max_length=400, description="What the captions show")
    say: str = Field(default="", max_length=600, description="What the voice says, when it must differ from text")
    claims: list[str] = Field(default_factory=list, max_length=6)

    @property
    def spoken(self) -> str:
        """What the voice reads: `say` if given, else the caption text; codes and units spelled out either way."""
        return pronounce(self.say.strip() or self.text)


class DirectorScript(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    lines: list[Line] = Field(min_length=3, max_length=MAX_SCRIPT_LINES)

    @property
    def words(self) -> int:
        return sum(len(line.spoken.split()) for line in self.lines)


class Critique(BaseModel):
    scores: dict[str, Score]
    total: Score = Field(ge=0, le=10)
    problems: list[str] = Field(default_factory=list, max_length=40)
    feedback: str = ""


def _palette_str(value: object) -> object:
    if isinstance(value, list):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return value


class StyleBible(BaseModel):
    """Single canonical style bible shared by director ShotList, ChannelProfileVersion, and film production."""

    look: str = Field(
        default="Deep dark stage with a thin muted floor line and clean negative space.",
        min_length=3,
        max_length=600,
        description="One visual world for the whole video",
    )
    palette: Annotated[str, BeforeValidator(_palette_str)] = Field(
        default="#0d1017, #1a2030, #4ea8de, #ff4d6d, #f8f9fa",
        min_length=3,
        max_length=400,
    )
    lighting: str = Field(
        default=(
            "Diegetic practical light sources only (lamps, screens, streetlights, moonlight) with soft radial glows."
        ),
        min_length=3,
        max_length=400,
    )
    lens: str = Field(
        default="locked static frame, side-on 2D stage view",
        min_length=3,
        max_length=400,
    )
    avoid: list[str] = Field(default_factory=list, max_length=30)
    # Channel/film production rules (all defaulted so ShotList.style stays compact and backward-compatible).
    style_id: str | None = None
    width: int = Field(default=1920, ge=320, le=3840)
    height: int = Field(default=1080, ge=320, le=2160)
    fps: int = Field(default=30, ge=12, le=60)
    min_duration_s: int = Field(default=120, ge=5, le=1200)
    max_duration_s: int = Field(default=180, ge=5, le=1200)
    letterbox_px: int = Field(default=44, ge=0, le=240)
    voiceover: bool = False
    camera_perspective: str = Field(default="side-on 2D stage view", max_length=160)
    line_style: str = Field(default="simple flat shapes with subtle wobbly grey outlines", max_length=240)
    protagonist: str = Field(
        default=(
            "Minimalist round-headed figure in a signature colour, dot eyes, expressive single-line brows, "
            "simple limbs."
        ),
        max_length=500,
    )
    secondary_character: str = Field(
        default=(
            "Taller pure-black silhouette with a glowing accent outline and narrow slit eyes "
            "representing inner tension."
        ),
        max_length=500,
    )
    primary_color: str = Field(default="#4ea8de", max_length=32)
    accent_color: str = Field(default="#ff4d6d", max_length=32)
    font: str = Field(default="Comic Neue", max_length=80)
    narrator_max_words: int = Field(default=8, ge=1, le=25)
    narrator_position: Literal["top_center", "bottom_center", "center"] = "top_center"
    narrator_color: str = Field(default="#ffffff", max_length=32)
    dialogue_color: str = Field(default="#ff4d6d", max_length=32)
    text_transition: Literal["fade", "cut", "typewriter"] = "fade"
    calm_shot_min_s: float = Field(default=4.0, ge=0.5, le=30.0)
    calm_shot_max_s: float = Field(default=8.0, ge=0.5, le=60.0)
    montage_shot_s: float = Field(default=1.0, ge=0.2, le=10.0)
    emotional_move: str = Field(default="slow push-in on emotional beats", max_length=160)
    object_cuts: str = Field(default="hard cut to tight close-ups of key props", max_length=160)
    procedural_sfx_only: bool = True
    sfx_cues: list[str] = Field(
        default_factory=lambda: ["whoosh", "pop", "hit", "typewriter", "ui_click", "riser"],
        max_length=20,
    )
    title_card_duration_s: float = Field(default=12.0, ge=1.0, le=30.0)
    title_card_reveal: Literal["typewriter", "fade", "pop"] = "typewriter"
    title_card_end_fade: Literal["black", "white", "none"] = "black"
    hud_counter: str = Field(default="DAY", max_length=40)
    notes: str = Field(default="", max_length=4000)

    @field_validator("width", "height")
    @classmethod
    def _even_dims(cls, value: int) -> int:
        if value % 2:
            raise ValueError("width and height must be even for yuv420p output")
        return value

    @field_validator("style_id")
    @classmethod
    def _valid_style_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        from video_studio.film_styles import normalize_style_id

        return normalize_style_id(value)

    @property
    def palette_colors(self) -> list[str]:
        """Extract hex color tokens from `palette`, falling back to defaults when palette is prose."""
        found = re.findall(r"#[0-9a-fA-F]{6}\b", self.palette)
        return found if len(found) >= 5 else ["#0d1017", "#1a2030", "#4ea8de", "#ff4d6d", "#f8f9fa"]


class Shot(BaseModel):
    id: str = Field(pattern=r"^s\d{1,2}$")
    beat: BeatId
    line: int = Field(default=0, ge=0, description="Index of the script line the shot illustrates")
    intent: str = Field(min_length=3, max_length=400, description="What the viewer must see, literally")
    source: Literal["stock_video", "stock_photo", "ai_image"]
    subject: str = Field(default="", max_length=60, description="The one thing that must be visible (1-2 words)")
    exclude: list[str] = Field(
        default_factory=list, max_length=10, description="Words a matching picture must not have"
    )
    query: str = Field(default="", max_length=160, description="Stock search words (2-5 concrete nouns)")
    prompt: str = Field(default="", max_length=1200, description="AI image prompt (ai_image shots)")
    camera: str = Field(default="", max_length=160, description="push in, pull out, static, pan")
    on_screen: str = Field(default="", max_length=120, description="Optional short text over the shot")
    weight: float = Field(default=1.0, gt=0, le=10, description="Share of the beat's time this shot gets")


class ShotList(BaseModel):
    style: StyleBible
    shots: list[Shot] = Field(min_length=3, max_length=MAX_SHOTS)


class Candidate(BaseModel):
    id: str
    source: str  # pexels_video | pexels_photo | replicate | fal | openrouter_image | procedural | doodle-kit
    kind: Literal["image", "video"]
    thumb: str  # path relative to the job dir
    url: str | None = None  # remote file to download when chosen (stock)
    path: str | None = None  # local file when already downloaded (AI images)
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    author: str | None = None
    page: str | None = None
    license: str = ""
    model: str | None = None
    visual_style: str | None = None
    quality_tier: str | None = None
    fallback_from: str | None = None
    fallback_reason: str | None = None
    qa_score: float | None = None
    qa_method: str | None = None


class CandidateScore(BaseModel):
    index: int = Field(ge=0)
    relevance: Score = Field(ge=0, le=10)
    quality: Score = Field(ge=0, le=10, description="sharpness, no artifacts, no warped anatomy")
    text_in_image: bool = False
    style: Score = Field(ge=0, le=10)
    note: str = ""

    @property
    def total(self) -> float:
        return round(0.6 * self.relevance + 0.25 * self.quality + 0.15 * self.style, 2)


class VisionVerdict(BaseModel):
    candidates: list[CandidateScore]
    better_query: str = ""
    better_prompt: str = ""


class FactLine(BaseModel):
    index: int
    verdict: Literal["ok", "imprecise", "false"]
    rewrite: str | None = None
    reason: str = ""


class FactCheck(BaseModel):
    lines: list[FactLine]


class ShotChoice(BaseModel):
    shot: str
    attempts: int
    candidate: Candidate | None
    score: float | None = None
    scores: list[CandidateScore] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    file: str | None = None  # chosen asset, relative to the job dir
    sha256: str | None = None
    dropped: bool = False  # no candidate passed; the beat's other shots cover its time
    reason: str = ""


class AssetSet(BaseModel):
    choices: list[ShotChoice]


class VoiceLine(BaseModel):
    beat: str
    file: str
    start_ms: int
    duration_ms: int
    words: int


class Voice(BaseModel):
    voice: str | None
    speed: float
    engine: str | None = None  # the service that narrated (fish_audio, deepgram, ...); None on older artifacts
    wpm: float
    loudness_lufs: float
    file: str
    sha256: str
    lines: list[VoiceLine]


class TimedShot(BaseModel):
    shot: str
    start_ms: int
    duration_ms: int


class CaptionCue(BaseModel):
    text: str
    start_ms: int
    duration_ms: int


class Timing(BaseModel):
    method: Literal["whisper", "estimate"]
    shots: list[TimedShot]
    captions: list[CaptionCue]
    duration_ms: int
    max_drift_ms: int | None = None


class FrameScore(BaseModel):
    index: int
    visual: Score = Field(ge=0, le=10)
    caption_legible: bool = True
    matches_narration: Score = Field(ge=0, le=10)
    note: str = ""


class FinalReview(BaseModel):
    frames: list[FrameScore]
    total: Score = Field(ge=0, le=10)
    problems: list[str] = Field(default_factory=list)


class GateResult(BaseModel):
    passed: bool
    score: float | None = None  # judge total, 0-10, when the gate has a judge
    threshold: float | None = None
    problems: list[str] = Field(default_factory=list)
    feedback: str = ""  # what the stage's next attempt is told
    degraded: bool = False  # passed on deterministic checks only (cost cap or no judge model)
    final: bool = False  # a retry cannot change the outcome (same inputs): fail without retrying


StageStatus = Literal["pending", "running", "passed", "failed", "skipped"]


class StageRecord(BaseModel):
    stage: str
    status: StageStatus = "pending"
    attempts: int = 0
    gates: list[GateResult] = Field(default_factory=list)
    cost_usd: float = 0.0
    tokens: int = 0
    seconds: float = 0.0
    artifact: str | None = None
    note: str = ""

    @property
    def score(self) -> float | None:
        return self.gates[-1].score if self.gates else None


# --- per-stage artifact wrappers (what <NN>_<stage>.json holds when a stage produces more than one model) ------


class ResearchArtifact(BaseModel):
    active: bool
    reason: str = ""
    claims: int = 0
    sources: int = 0


class AnglePlan(BaseModel):
    angle: Angle
    decision: AngleDecision | None = None  # None when the judge was skipped (cost cap)

    @property
    def hook(self) -> Hook:
        return self.angle.hooks[self.decision.chosen if self.decision else 0]


class Verification(BaseModel):
    method: Literal["research", "factcheck", "skipped"]
    rows: list[dict] = Field(default_factory=list)
    coverage: float = 1.0
    script: DirectorScript  # the script as it ships: rewrites applied, unsupported lines removed


class CandidatePool(BaseModel):
    shots: dict[str, list[Candidate]]
    notes: list[str] = Field(default_factory=list)


class Assembly(BaseModel):
    finisher: str | None = None
    finisher_reason: str | None = None
    output: str
    timeline: str
    effects: bool
    music: bool
    narration_gain_db: float = 0.0
    caption_box: bool = False
    dropped_overlays: list[str] = Field(default_factory=list)  # on-screen text the fact-check rules kept off


class FinalQA(BaseModel):
    media: dict
    review: FinalReview | None = None
    transcript_wer: float | None = None
    unheard_lines: list[int] = Field(default_factory=list)
    caption_overlaps: int = 0


class Published(BaseModel):
    files: list[str]
    sidecar_sha256: dict[str, str] = Field(default_factory=dict)
