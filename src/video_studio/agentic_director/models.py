"""Data models and contracts for the Agentic Director production mode.

Encodes the production workflow and every quality invariant distilled from the Fable 5.2
reference experiment (fable-experiment/PROCESS.md & REPORT.md):
  a. Topic gate (evergreen, verifiable, no living-person likeness, knowledge cutoff check)
  b. Independent fact-check before narration with URL + excerpt per claim and script rewrites
  c. Code-drawn data graphics backbone + AI-GENERATED tagging + licensed/PD media for real people
  d. Per-scene narration + word timestamps + transcript-vs-script diff (catches skipped lines & spoken prompts)
  e. Stock synthetic voices only + one consistent TTS model across the entire video
  f. Per-scene pace normalize (132-158 wpm, max +-13%) & -17 LUFS + multi-act ducked master (-14 LUFS/-1.2 dBTP)
  g. Half-res review frames -> contact sheets -> vision critic (up to 3 passes) + 60-frame final overview
  h. TV-range yuv420p bt709 CRF~18 faststart master + publish kit (thumb, SRT, metadata <=5000 chars, SOURCES.md)
  i. Per-provider cost log with request IDs & commercial license + honest not_verified list
  j. Local SSD temp staging for headless Chromium & paid fal defaults within budget
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

DirectorFormat = Literal["16:9", "9:16"]
SceneKind = Literal["code_graphics", "ai_illustration", "ai_video", "licensed_archive", "stock"]
TaskStatus = Literal["pending", "in_progress", "done", "skipped", "failed"]
CritiqueAction = Literal["keep", "regenerate", "re_edit"]
ClaimVerdict = Literal["true", "partly", "false", "unverified"]

# Resolution defaults per format (long-form 16:9 1080p30 and 9:16 shorts 1080x1920@30).
FORMAT_DIMENSIONS: dict[DirectorFormat, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
}

# VS-15-003 long-form 16:9 target range (3-12 min = 180-720s; short fixture runs allowed >= 6s in offline/test mode)
LONGFORM_MIN_S = 180
LONGFORM_MAX_S = 720
SHORTS_MIN_S = 15
SHORTS_MAX_S = 90


def utc_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class DirectorRunSpec:
    brief: str
    format: DirectorFormat = "16:9"
    target_duration_s: int = 300
    channel_id: str | None = None
    style_profile: dict[str, Any] = field(default_factory=dict)
    benchmark_profile: dict[str, Any] = field(default_factory=dict)
    budget_usd: float = 10.0
    model: str = "anthropic/claude-opus-5.5"
    repair_model: str = "anthropic/claude-sonnet-5.5"
    vision_model: str = "anthropic/claude-opus-5.5"
    provider_preferences: list[str] = field(default_factory=lambda: ["fal", "higgsfield", "gemini"])
    voice_model: str = "fal-ai/gemini-tts:gemini-2.5-pro-tts"
    voice_id: str = "Charon"
    music_mode: Literal["auto", "fal", "cc0", "off"] = "auto"
    max_narration_attempts: int = 3
    max_repairs_per_scene: int = 2
    knowledge_cutoff: str = "2026-06-01"
    max_review_passes: int = 3
    fps: int = 30
    offline_fixture: bool = False
    allow_colab: bool = False
    tenant_id: str | None = None

    def dimensions(self) -> tuple[int, int]:
        return FORMAT_DIMENSIONS[self.format]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskItem:
    id: str
    phase: str
    title: str
    status: TaskStatus = "pending"
    tool_calls: list[str] = field(default_factory=list)
    notes: str = ""
    started_at: str | None = None
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TopicGateResult:
    accepted: bool
    evergreen: bool
    verifiable: bool
    no_living_person_likeness: bool
    past_knowledge_cutoff: bool
    research_confirmed: bool
    reasons: list[str] = field(default_factory=list)
    normalized_topic: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FactCheckClaim:
    claim_id: str
    claim_text: str
    verdict: ClaimVerdict
    source_url: str
    source_title: str
    excerpt: str
    script_rewrite: str | None = None
    paywalled_note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FactCheckReport:
    claims: list[FactCheckClaim] = field(default_factory=list)
    rewrites_applied: list[dict[str, str]] = field(default_factory=list)
    checked_before_narration: bool = True
    checker_role: str = "independent_web_checker"

    @property
    def verified_count(self) -> int:
        return sum(1 for c in self.claims if c.verdict in ("true", "partly"))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["verified_count"] = self.verified_count
        return data


@dataclass
class StyleFrame:
    name: str
    palette: dict[str, str]
    font_display: str
    font_body: str
    lighting: str
    illustration_style: str
    source_line_style: str = "bottom-left muted caption bar"
    ai_badge_style: str = "top-right high-contrast dark pill (#0B0E14/88% with #F8FAFC text)"
    seed: int = 435

    def prompt_anchor(self) -> str:
        return (
            f"Style frame '{self.name}': {self.illustration_style}, {self.lighting}, "
            f"palette bg={self.palette.get('bg', '#0F172A')} accent={self.palette.get('accent', '#F59E0B')} "
            f"ink={self.palette.get('ink', '#F8FAFC')}, no garbled text, no watermark."
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BeatItem:
    beat_id: str
    act_index: int
    act_mood: str
    title: str
    narration: str
    scene_kind: SceneKind
    visual_intent: str
    source_line: str | None = None
    data_spec: dict[str, Any] | None = None
    depicts_real_person: bool = False
    licensed_media_source: str | None = None
    reveal_cue_word: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WordTiming:
    word: str
    start_s: float
    end_s: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StoryboardScene:
    scene_id: str
    beat_id: str
    act_index: int
    act_mood: str
    kind: SceneKind
    title: str
    narration_text: str
    target_duration_s: float
    source_line: str | None = None
    ai_generated: bool = False
    ai_badge_text: str | None = None
    depicts_real_person: bool = False
    licensed_media_source: str | None = None
    visual_prompt: str | None = None
    motion_code: str | None = None
    motion_template: str | None = None
    data_spec: dict[str, Any] = field(default_factory=dict)
    asset_path: str | None = None
    review_frame_paths: list[str] = field(default_factory=list)
    audio_path: str | None = None
    word_timings: list[dict[str, Any]] = field(default_factory=list)
    cue_anchors: list[dict[str, Any]] = field(default_factory=list)
    revision: int = 1
    provider_used: str | None = None
    provider_request_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FrameCritique:
    pass_number: int
    scene_id: str
    scores: dict[str, float]
    overall_score: float
    defects: list[str]
    passed: bool
    action: CritiqueAction
    fix_notes: str = ""
    frame_paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VisionReviewPass:
    pass_number: int
    contact_sheet_path: str | None
    critiques: list[FrameCritique] = field(default_factory=list)
    scenes_regenerated: list[str] = field(default_factory=list)
    scenes_reedited: list[str] = field(default_factory=list)
    budget_halted: bool = False

    @property
    def all_passed(self) -> bool:
        return bool(self.critiques) and all(c.passed for c in self.critiques)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["all_passed"] = self.all_passed
        return data


@dataclass
class WholeVideoReview:
    overview_sheet_path: str | None
    sampled_frame_count: int
    transcript_checked: bool
    black_frames_count: int
    duration_s: float
    audio_lufs: float | None
    peak_dbtp: float | None
    pixel_format: str
    color_range: str
    color_primaries: str
    scores: dict[str, float]
    passed: bool
    defects: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SceneAudioQC:
    scene_id: str
    raw_wpm: float
    normalized_wpm: float
    stretch_factor: float
    target_lufs: float
    measured_lufs: float | None
    transcript_match_ratio: float
    missing_words: list[str] = field(default_factory=list)
    spoken_style_prompt_detected: bool = False
    passed: bool = True
    attempts: int = 1
    rerecord_reasons: list[str] = field(default_factory=list)
    tts_provider: str | None = None
    tts_request_id: str | None = None
    asr_provider: str | None = None
    asr_request_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AudioQCReport:
    voice_model: str
    voice_id: str
    voice_is_stock_synthetic: bool
    single_model_consistent: bool
    scenes: list[SceneAudioQC] = field(default_factory=list)
    act_music_beds: list[dict[str, Any]] = field(default_factory=list)
    sfx_cues: list[dict[str, Any]] = field(default_factory=list)
    sidechain_ducked: bool = True
    apad_applied: bool = True
    master_lufs: float | None = None
    master_peak_dbtp: float | None = None
    target_master_lufs: float = -14.0
    target_master_dbtp: float = -1.2

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PublishKit:
    master_mp4_path: str
    thumbnail_path: str
    thumbnail_width: int
    thumbnail_height: int
    thumbnail_clipping_checked: bool
    thumbnail_clipping_defects: list[str]
    captions_srt_path: str
    metadata_json_path: str
    youtube_metadata_md_path: str
    sources_md_path: str
    master_probe: dict[str, Any]
    description_chars: int
    ai_disclosure: str
    chapters: list[dict[str, Any]] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CostLogEntry:
    provider: str
    model: str
    operation: str
    estimated_usd: float
    settled_usd: float
    provider_request_id: str
    commercial_license: str
    commercial_allowed: bool
    status: str = "settled"
    timestamp: str = field(default_factory=utc_iso)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_cost_step(operation: str) -> str:
    """Group per-call cost operations into stable production-step buckets for reporting."""
    op = (operation or "unknown").strip()
    base = op.split(":", 1)[0]
    mapping = {
        "director.plan_tasks": "plan_tasks",
        "director.design_style_frame": "design_style_frame",
        "director.write_beat_sheet": "write_beat_sheet",
        "director.write_motion_code": "write_motion_code",
        "director.write_motion_code_repair": "write_motion_code_repair",
        "director.refine_scene": "refine_scene",
        "director.factcheck": "factcheck",
        "factcheck": "factcheck",
        "vision.critique_scene": "vision_critique",
        "vision.review_whole_video": "vision_whole_video",
        "tts": "narration_tts",
        "narration": "narration_tts",
        "asr": "narration_asr",
        "whisper": "narration_asr",
        "music": "music",
        "generate_image": "assets",
        "generate_video": "assets",
        "image": "assets",
    }
    if base in mapping:
        return mapping[base]
    for prefix, step_name in mapping.items():
        if base.startswith(prefix):
            return step_name
    return base or "unknown"


def summarize_step_costs(cost_log: list[CostLogEntry]) -> dict[str, dict[str, Any]]:
    """Aggregate per-call `CostLogEntry` rows into per-step call counts, USD totals, and models used."""
    buckets: dict[str, dict[str, Any]] = {}
    for entry in cost_log:
        step = normalize_cost_step(entry.operation)
        row = buckets.get(step)
        if row is None:
            row = {"calls": 0, "settled_usd": 0.0, "estimated_usd": 0.0, "models": set()}
            buckets[step] = row
        row["calls"] += 1
        row["settled_usd"] += float(entry.settled_usd)
        row["estimated_usd"] += float(entry.estimated_usd)
        if entry.model:
            row["models"].add(str(entry.model))
    out: dict[str, dict[str, Any]] = {}
    for step in sorted(buckets):
        row = buckets[step]
        out[step] = {
            "calls": int(row["calls"]),
            "settled_usd": round(float(row["settled_usd"]), 6),
            "estimated_usd": round(float(row["estimated_usd"]), 6),
            "models": sorted(row["models"]),
        }
    return out


@dataclass
class ProductionLog:
    run_id: str
    model: str
    repair_model: str | None = None
    topic_gate: TopicGateResult | None = None
    factcheck: FactCheckReport | None = None
    style_frame: StyleFrame | None = None
    scenes: list[StoryboardScene] = field(default_factory=list)
    canonical_storyboard: dict[str, Any] | None = None
    audio_qc: AudioQCReport | None = None
    vision_passes: list[VisionReviewPass] = field(default_factory=list)
    whole_video_review: WholeVideoReview | None = None
    publish_kit: PublishKit | None = None
    cost_log: list[CostLogEntry] = field(default_factory=list)
    pacing_summary: dict[str, Any] | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    not_verified: list[str] = field(default_factory=list)
    ops_notes: list[str] = field(default_factory=list)

    @property
    def total_cost_usd(self) -> float:
        return round(sum(e.settled_usd for e in self.cost_log), 6)

    @property
    def cost_by_step(self) -> dict[str, dict[str, Any]]:
        return summarize_step_costs(self.cost_log)

    @property
    def finished_duration_s(self) -> float:
        if self.publish_kit and isinstance(self.publish_kit.master_probe, dict):
            dur = self.publish_kit.master_probe.get("duration_s")
            if isinstance(dur, (int, float)) and dur > 0:
                return round(float(dur), 3)
        return round(sum(max(0.0, float(s.target_duration_s)) for s in self.scenes), 3)

    @property
    def cost_per_finished_minute_usd(self) -> float | None:
        dur = self.finished_duration_s
        if dur <= 0:
            return None
        return round(self.total_cost_usd / (dur / 60.0), 6)

    def to_dict(self) -> dict[str, Any]:
        pacing_doc = self.pacing_summary
        if pacing_doc is None:
            from video_studio.agentic_director.pacing import build_pacing_summary

            pacing_doc = build_pacing_summary(
                self.scenes,
                total_duration_s=self.finished_duration_s,
            )
        return {
            "run_id": self.run_id,
            "model": self.model,
            "repair_model": self.repair_model,
            "topic_gate": self.topic_gate.to_dict() if self.topic_gate else None,
            "factcheck": self.factcheck.to_dict() if self.factcheck else None,
            "style_frame": self.style_frame.to_dict() if self.style_frame else None,
            "scenes": [s.to_dict() for s in self.scenes],
            "canonical_storyboard": self.canonical_storyboard,
            "audio_qc": self.audio_qc.to_dict() if self.audio_qc else None,
            "vision_passes": [p.to_dict() for p in self.vision_passes],
            "whole_video_review": self.whole_video_review.to_dict() if self.whole_video_review else None,
            "publish_kit": self.publish_kit.to_dict() if self.publish_kit else None,
            "cost_log": [c.to_dict() for c in self.cost_log],
            "cost_by_step": self.cost_by_step,
            "total_cost_usd": self.total_cost_usd,
            "finished_duration_s": self.finished_duration_s,
            "cost_per_finished_minute_usd": self.cost_per_finished_minute_usd,
            "pacing_summary": pacing_doc,
            "decisions": list(self.decisions),
            "not_verified": list(self.not_verified),
            "ops_notes": list(self.ops_notes),
        }
