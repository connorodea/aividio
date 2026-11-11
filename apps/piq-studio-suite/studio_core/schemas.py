"""
Versioned Episode Specification, Unified Script Parser & Canonical Edit Plan (`studio_core/schemas.py`)

Separates creative/editorial decisions (`EpisodeSpec`) from deterministic timeline execution
(`CanonicalEditPlan`) so DaVinci Resolve (API / FCPXML 1.10) and FFmpeg consume the exact same plan.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from docx import Document

from .timecode import RationalFrameRate

SPEC_SCHEMA_VERSION = "2.0.0"
PLAN_SCHEMA_VERSION = "2.0.0"

VALID_BEAT_PURPOSES = frozenset(
    [
        "explain_claim",
        "establish_place_time",
        "show_evidence",
        "clarify_relationship",
        "carry_emotion",
        "intentional_pause",
    ]
)

VALID_EPISTEMIC_STATUS = frozenset(
    ["CONFIRMED", "RUMOR", "INFERENCE", "ATTRIBUTED_ARGUMENT", "DOCUMENTED_FACT"]
)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256_text(canonical)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class ChannelProfile:
    channel_id: str
    channel_name: str
    profile_version: str
    editorial_mode: str
    require_competing_arguments: bool
    require_epistemic_badges: bool
    forbid_forced_scandal_framing: bool
    video: Dict[str, Any]
    audio: Dict[str, Any]
    design_tokens: Dict[str, Any]
    epistemic_tiers: List[str] = field(default_factory=list)
    footage_provenance_classes: List[str] = field(default_factory=list)

    @property
    def profile_hash(self) -> str:
        return sha256_json(asdict(self))

    @property
    def rate(self) -> RationalFrameRate:
        return RationalFrameRate(int(self.video.get("fps_num", 30)), int(self.video.get("fps_den", 1)))

    @classmethod
    def load(cls, path: Path) -> "ChannelProfile":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(**raw)


@dataclass
class SourceReference:
    source_id: str
    title: str
    provenance: str  # e.g. "City Auditor Official Filing", "Rockstar Games Official Trailer 1"
    date: str
    url_or_locator: str
    rights_basis: str  # "public_domain_gov", "licensed_editorial", "fair_use_commentary_reviewed", "owned_capture"
    public_access_only_not_sufficient_checked: bool = True
    timecode_in_sec: float = 0.0
    timecode_out_sec: float = 0.0
    footage_class: str = "AUTHENTIC_ARCHIVE"  # or CONFIRMED_GAMEPLAY, OFFICIAL_SCREENSHOT, CONCEPT_RECONSTRUCTION, ILLUSTRATIVE
    is_illustrative_or_reconstructed: bool = False
    verbatim_excerpt: str = ""
    download_meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ClaimRecord:
    claim_id: str
    chapter_index: int
    statement: str
    epistemic_status: str  # CONFIRMED, RUMOR, INFERENCE, ATTRIBUTED_ARGUMENT, DOCUMENTED_FACT
    source_ids: List[str]
    asset_ids: List[str]
    attribution_speaker: str = ""
    competing_argument: str = ""
    uncertainty_note: str = ""
    evidence_gap: bool = False


@dataclass
class AssetRecord:
    asset_id: str
    kind: str  # "video", "image", "audio"
    original_path: str
    proxy_path: str = ""
    sha256: str = ""
    width: int = 1920
    height: int = 1080
    duration_sec: float = 0.0
    fps_str: str = "30/1"
    color_characteristics: str = "rec709_live"  # "rec709_live", "document_scan", "game_hud_rgb", "archival_flat"
    rights_note: str = ""
    source_id: str = ""
    online: bool = True


@dataclass
class NarrationSegment:
    segment_id: str
    chapter_index: int
    chapter_title: str
    text: str
    claim_ids: List[str] = field(default_factory=list)
    rhetorical_pause_after_ms: int = 0
    dramatic_silence_after_ms: int = 0
    is_sponsor_segment: bool = False
    cached_wav_path: str = ""
    duration_sec: float = 0.0


@dataclass
class SoundbiteRecord:
    soundbite_id: str
    chapter_index: int
    insert_after_segment_id: str
    speaker_name: str
    speaker_role: str
    verbatim_quote: str
    source_id: str
    audio_asset_id: str
    video_asset_id: str
    source_in_sec: float
    source_out_sec: float
    j_cut_lead_sec: float = 0.20
    l_cut_trail_sec: float = 0.25
    pre_breath_sec: float = 0.22
    post_breath_sec: float = 0.26


@dataclass
class GraphicOverlaySpec:
    graphic_id: str
    component_type: str
    payload: Dict[str, Any]
    aspect_ratio: str = "16:9"  # "16:9" or "9:16"
    region: str = "lower_left"  # "lower_left", "top_badge", "center_card", "split_frame", "full_card", "hud_callout"
    is_static_plate: bool = False


@dataclass
class ShotDecision:
    shot_id: str
    chapter_index: int
    segment_id: str
    beat_purpose: str
    duration_sec: float
    duration_rationale: str
    asset_id: str
    source_in_sec: float
    source_out_sec: float
    claim_id: str
    source_id: str
    graphic: Optional[GraphicOverlaySpec] = None
    transition_in: str = "cut"
    j_l_audio_bridge_sec: float = 0.0
    intentional_still_hold: bool = False
    intentional_silence: bool = False


@dataclass
class CaptionSettings:
    enabled: bool = True
    standalone_srt: bool = True
    standalone_vtt: bool = True
    burn_in_longform: bool = False
    max_chars_per_line: int = 42
    max_lines: int = 2


@dataclass
class OutputRequests:
    english_master: bool = True
    english_captions: bool = True
    essential_metadata: bool = True
    thumbnails: bool = True
    companion_short: bool = True
    # Optional derivatives — disabled by default so core release stays fast & truthful
    localized_subtitles: List[str] = field(default_factory=list)
    localized_audio_mla: List[str] = field(default_factory=list)
    newsletter_dispatch: bool = False
    community_pack: bool = False


@dataclass
class ApprovalRecord:
    approved: bool = False
    episode_id: str = ""
    revision_id: str = ""
    spec_sha256: str = ""
    approved_scene_locks: Dict[str, str] = field(default_factory=dict)  # scene_id -> exact dependency sha256


@dataclass
class EpisodeSpec:
    schema_version: str
    channel_id: str
    profile_version: str
    episode_id: str
    revision_id: str
    title_working: str
    frame_rate_num: int
    frame_rate_den: int
    width: int
    height: int
    audio_sample_rate: int
    script_sha256: str
    sources_sha256: str
    narration_segments: List[NarrationSegment]
    claims: List[ClaimRecord]
    sources: List[SourceReference]
    assets: List[AssetRecord]
    shot_decisions: List[ShotDecision]
    soundbites: List[SoundbiteRecord] = field(default_factory=list)
    caption_settings: CaptionSettings = field(default_factory=CaptionSettings)
    output_requests: OutputRequests = field(default_factory=OutputRequests)
    approval_state: ApprovalRecord = field(default_factory=ApprovalRecord)

    def compute_spec_hash(self) -> str:
        d = asdict(self)
        d.pop("approval_state", None)
        return sha256_json(d)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "EpisodeSpec":
        raw = json.loads(path.read_text(encoding="utf-8"))
        shots = []
        for s in raw.get("shot_decisions", []):
            gr = GraphicOverlaySpec(**s["graphic"]) if s.get("graphic") else None
            shots.append(ShotDecision(**{**s, "graphic": gr}))
        return cls(
            schema_version=raw.get("schema_version", SPEC_SCHEMA_VERSION),
            channel_id=raw["channel_id"],
            profile_version=raw["profile_version"],
            episode_id=raw["episode_id"],
            revision_id=raw["revision_id"],
            title_working=raw.get("title_working", raw["episode_id"]),
            frame_rate_num=int(raw["frame_rate_num"]),
            frame_rate_den=int(raw["frame_rate_den"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
            audio_sample_rate=int(raw.get("audio_sample_rate", 48000)),
            script_sha256=raw["script_sha256"],
            sources_sha256=raw["sources_sha256"],
            narration_segments=[NarrationSegment(**n) for n in raw.get("narration_segments", [])],
            claims=[ClaimRecord(**c) for c in raw.get("claims", [])],
            sources=[SourceReference(**sr) for sr in raw.get("sources", [])],
            assets=[AssetRecord(**a) for a in raw.get("assets", [])],
            shot_decisions=shots,
            soundbites=[SoundbiteRecord(**sb) for sb in raw.get("soundbites", [])],
            caption_settings=CaptionSettings(**raw.get("caption_settings", {})),
            output_requests=OutputRequests(**raw.get("output_requests", {})),
            approval_state=ApprovalRecord(**raw.get("approval_state", {})),
        )


@dataclass
class TransformSpec:
    scale_x: float = 1.0
    scale_y: float = 1.0
    pos_x: float = 0.0
    pos_y: float = 0.0
    crop_left: float = 0.0
    crop_right: float = 0.0
    crop_top: float = 0.0
    crop_bottom: float = 0.0
    motion_style: str = "none"  # "none" (true still/natural camera!), "restrained_push", "restrained_pan"


@dataclass
class EditDecision:
    decision_id: str
    timeline_start_frame: int  # INCLUSIVE
    timeline_end_frame: int    # EXCLUSIVE
    source_in_frame: int       # INCLUSIVE
    source_out_frame: int      # EXCLUSIVE
    track_type: str            # "video" | "audio" | "subtitle"
    track_index: int
    role: str                  # "primary_footage", "interview_video", "graphic_overlay", "narration", "interview_audio", "music", "ambience", "sfx"
    chapter_index: int
    asset_id: str
    media_path: str
    claim_id: str = ""
    source_id: str = ""
    beat_purpose: str = "explain_claim"
    duration_rationale: str = ""
    transform: TransformSpec = field(default_factory=TransformSpec)
    graphic_spec: Optional[GraphicOverlaySpec] = None
    gain_db: float = 0.0
    duck_keyed_by_speech: bool = False
    fade_in_frames: int = 0
    fade_out_frames: int = 0
    j_l_offset_frames: int = 0
    intentional_still_hold: bool = False
    intentional_silence: bool = False

    @property
    def duration_frames(self) -> int:
        return self.timeline_end_frame - self.timeline_start_frame


@dataclass
class CaptionCue:
    cue_id: str
    start_frame: int
    end_frame: int
    text: str
    speaker: str = ""


@dataclass
class ChapterMarker:
    chapter_index: int
    start_frame: int
    title: str
    is_sponsor: bool = False


@dataclass
class CanonicalEditPlan:
    schema_version: str
    episode_id: str
    revision_id: str
    channel_id: str
    profile_version: str
    spec_sha256: str
    frame_rate_num: int
    frame_rate_den: int
    width: int
    height: int
    audio_sample_rate: int
    total_frames: int
    decisions: List[EditDecision]
    captions: List[CaptionCue] = field(default_factory=list)
    chapter_markers: List[ChapterMarker] = field(default_factory=list)
    ducking_envelope_keyframes: List[Tuple[int, float]] = field(default_factory=list)

    @property
    def rate(self) -> RationalFrameRate:
        return RationalFrameRate(self.frame_rate_num, self.frame_rate_den)

    @property
    def total_duration_sec(self) -> float:
        return round(self.rate.frames_to_sec(self.total_frames), 4)

    def plan_hash(self) -> str:
        return sha256_json(asdict(self))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "CanonicalEditPlan":
        raw = json.loads(path.read_text(encoding="utf-8"))
        decisions = []
        for d in raw.get("decisions", []):
            tf = TransformSpec(**d.get("transform", {}))
            gr = GraphicOverlaySpec(**d["graphic_spec"]) if d.get("graphic_spec") else None
            decisions.append(EditDecision(**{**d, "transform": tf, "graphic_spec": gr}))
        return cls(
            schema_version=raw.get("schema_version", PLAN_SCHEMA_VERSION),
            episode_id=raw["episode_id"],
            revision_id=raw["revision_id"],
            channel_id=raw["channel_id"],
            profile_version=raw["profile_version"],
            spec_sha256=raw["spec_sha256"],
            frame_rate_num=int(raw["frame_rate_num"]),
            frame_rate_den=int(raw["frame_rate_den"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
            audio_sample_rate=int(raw.get("audio_sample_rate", 48000)),
            total_frames=int(raw["total_frames"]),
            decisions=decisions,
            captions=[CaptionCue(**c) for c in raw.get("captions", [])],
            chapter_markers=[ChapterMarker(**m) for m in raw.get("chapter_markers", [])],
            ducking_envelope_keyframes=[(int(k[0]), float(k[1])) for k in raw.get("ducking_envelope_keyframes", [])],
        )


def validate_episode_spec(spec: EpisodeSpec, profile: ChannelProfile) -> List[str]:
    """
    Validates EpisodeSpec BEFORE synthesis or rendering:
    - Marks and reports evidence gaps, missing sources, missing rights basis,
      altered verbatim quotes, or missing epistemic badges for 6ixInsider.
    """
    errors: List[str] = []
    source_map = {s.source_id: s for s in spec.sources}
    asset_map = {a.asset_id: a for a in spec.assets}

    if not spec.narration_segments:
        errors.append("EpisodeSpec has zero narration_segments.")

    for src in spec.sources:
        if not src.rights_basis or src.rights_basis.lower() in ("public_web", "accessible", "internet"):
            errors.append(f"Source '{src.source_id}' lacks valid reuse rights/review basis ('{src.rights_basis}').")

    for cl in spec.claims:
        if cl.evidence_gap or not cl.source_ids:
            errors.append(f"Evidence gap on claim '{cl.claim_id}': no verified source_ids linked.")
        for sid in cl.source_ids:
            if sid not in source_map:
                errors.append(f"Claim '{cl.claim_id}' references unknown source_id '{sid}'.")
        if profile.require_epistemic_badges and cl.epistemic_status not in profile.epistemic_tiers:
            errors.append(
                f"Channel '{profile.channel_id}' requires epistemic status in {profile.epistemic_tiers}; "
                f"claim '{cl.claim_id}' has '{cl.epistemic_status}'."
            )

    if profile.require_competing_arguments and len(spec.claims) >= 2:
        has_competing = any(bool(c.competing_argument.strip()) for c in spec.claims)
        if not has_competing:
            errors.append(f"Channel '{profile.channel_id}' requires fair representation of competing arguments.")

    for sb in spec.soundbites:
        src = source_map.get(sb.source_id)
        if not src:
            errors.append(f"Soundbite '{sb.soundbite_id}' references missing source '{sb.source_id}'.")
        elif src.verbatim_excerpt and sb.verbatim_quote.strip() not in src.verbatim_excerpt:
            errors.append(f"Soundbite '{sb.soundbite_id}' alters quote text relative to source verbatim_excerpt.")
        if sb.audio_asset_id not in asset_map:
            errors.append(f"Soundbite '{sb.soundbite_id}' references missing audio asset '{sb.audio_asset_id}'.")

    # Track repeat-use of identical source moments across shots
    used_moments: List[Tuple[str, float, float, str]] = []
    for sh in spec.shot_decisions:
        if sh.beat_purpose not in VALID_BEAT_PURPOSES:
            errors.append(f"Shot '{sh.shot_id}' has invalid beat_purpose '{sh.beat_purpose}'.")
        if sh.asset_id not in asset_map:
            errors.append(f"Shot '{sh.shot_id}' references unknown asset '{sh.asset_id}'.")
            continue
        asset = asset_map[sh.asset_id]
        if asset.kind == "video":
            clip_len = sh.source_out_sec - sh.source_in_sec
            if clip_len + 1e-3 < sh.duration_sec:
                errors.append(
                    f"Shot '{sh.shot_id}' duration ({sh.duration_sec:.2f}s) exceeds source excerpt "
                    f"[{sh.source_in_sec:.2f}s, {sh.source_out_sec:.2f}s) ({clip_len:.2f}s)."
                )
            if asset.duration_sec > 0 and sh.source_out_sec > asset.duration_sec + 0.05:
                errors.append(
                    f"Shot '{sh.shot_id}' source_out_sec ({sh.source_out_sec:.2f}s) overruns asset "
                    f"'{asset.asset_id}' duration ({asset.duration_sec:.2f}s)."
                )
            for prev_aid, p_in, p_out, prev_sid in used_moments:
                if prev_aid == sh.asset_id:
                    overlap = min(sh.source_out_sec, p_out) - max(sh.source_in_sec, p_in)
                    if overlap > 0.50:
                        errors.append(
                            f"Repeat-use collision: Shot '{sh.shot_id}' reuses {overlap:.2f}s of '{sh.asset_id}' "
                            f"already shown in '{prev_sid}'."
                        )
            used_moments.append((sh.asset_id, sh.source_in_sec, sh.source_out_sec, sh.shot_id))

        # Illustrative / reconstructed material must be explicitly labeled on-screen
        src_ref = source_map.get(sh.source_id)
        if src_ref and src_ref.is_illustrative_or_reconstructed:
            lbl_text = json.dumps(sh.graphic.payload if sh.graphic else {}).upper()
            if not any(tag in lbl_text for tag in ("ILLUSTRATIVE", "RECONSTRUCTION", "CONCEPT", "SPECULATIVE")):
                errors.append(
                    f"Shot '{sh.shot_id}' uses illustrative/reconstructed source '{src_ref.source_id}' "
                    "without an explicit on-screen label."
                )

    # Enforce real motion video ratio & ban repetitive still/document card spam (Anti-Reference Guard)
    if len(spec.shot_decisions) >= 4:
        total_shot_dur = sum(max(0.0, sh.duration_sec) for sh in spec.shot_decisions)
        vid_dur = sum(
            max(0.0, sh.duration_sec)
            for sh in spec.shot_decisions
            if sh.asset_id in asset_map and asset_map[sh.asset_id].kind == "video"
        )
        still_cnt = sum(
            1
            for sh in spec.shot_decisions
            if (sh.asset_id in asset_map and asset_map[sh.asset_id].kind == "image")
        )
        min_vid_ratio = float(profile.video.get("min_video_duration_ratio", 0.70))
        max_still_ratio = float(profile.video.get("max_still_hold_ratio", 0.25))
        if total_shot_dur > 0 and (vid_dur / total_shot_dur) + 1e-4 < min_vid_ratio:
            errors.append(
                f"Real motion video duration ratio ({vid_dur / total_shot_dur:.1%}) is below channel minimum "
                f"({min_vid_ratio:.0%}). Harvest additional real B-roll video clips before TTS/rendering."
            )
        if (still_cnt / float(len(spec.shot_decisions))) - 1e-4 > max_still_ratio:
            errors.append(
                f"Static image/document card ratio ({still_cnt}/{len(spec.shot_decisions)} = "
                f"{still_cnt / len(spec.shot_decisions):.1%}) exceeds channel maximum ({max_still_ratio:.0%})."
            )

    return errors


def parse_docx_unified(docx_path: Path) -> List[Dict[str, Any]]:
    """
    Single canonical .docx screenplay parser shared across all packages
    (replaces the 3 divergent parsers in audio_gate, director_docx_compiler, and semantic_slot_matcher).
    """
    doc = Document(str(docx_path))
    chapters: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    in_narration = False

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        low = txt.lower()
        if low.startswith("chapter ") or low.startswith("scene ") or bool(re.match(r"^\d{2}\s*/\s*", txt)):
            if cur and cur["narration_lines"]:
                chapters.append(cur)
            cur = {
                "chapter_index": len(chapters) + 1,
                "title": txt,
                "narration_lines": [],
                "broll_lines": [],
            }
            in_narration = True
            continue
        if any(h in low for h in ("picture / b-roll", "picture/b-roll", "b-roll:", "visual:", "on-screen text", "visual notes")):
            in_narration = False
            if cur is not None:
                cur["broll_lines"].append(txt)
            continue
        if cur is not None:
            if in_narration:
                cur["narration_lines"].append(txt)
            else:
                cur["broll_lines"].append(txt)

    if cur and cur["narration_lines"]:
        chapters.append(cur)

    normalized: List[Dict[str, Any]] = []
    for c in chapters:
        full_narration = " ".join(c["narration_lines"]).strip()
        broll_joined = " ".join(c["broll_lines"]).strip()
        t_low = c["title"].lower()
        is_sponsor = (
            "sponsor" in t_low
            or "partner briefing" in t_low
            or "[sponsor_slot]" in broll_joined.lower()
        )
        normalized.append(
            {
                "chapter_index": c["chapter_index"],
                "title": c["title"],
                "narration": full_narration,
                "narration_lines": list(c["narration_lines"]),
                "broll_notes": broll_joined,
                "broll_lines": list(c["broll_lines"]),
                "word_count": len(full_narration.split()),
                "sha256": sha256_text(full_narration),
                "is_sponsor_slot": is_sponsor,
            }
        )
    return normalized
