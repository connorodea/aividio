"""
High-CPM Monetization, Green-Icon Ad-Suitability Shield, Mid-Roll Ad-Break Planner &
Retention Velocity Scorecard (`studio_core/cpm_engine.py`, v2.2.0)

Designed for `Power In Question` (investigative documentary) and `6ixInsider` (GTA/gaming analysis)
under strict editorial integrity rules:
1. Quote-Safe Pre-TTS "Green-Icon" Advertiser-Suitability Shield:
   - Protects Tier-1 brand-safe ad auctions before spending Fish Audio TTS credits by scanning
     titles, thumbnails, and opening 60s narration OUTSIDE verbatim `"..."` evidentiary quotes.
   - Verbatim attributed quotes inside `"..."` are NEVER altered or censored.
2. Deterministic `8:00+` (`480.0s`) Mid-Roll Ad-Break Architecture:
   - Identifies natural pause/chapter-hinge mid-roll slots (`>= 90s` first slot, `>= 125s` spacing)
     for `>= 480s` features, maintains a `+/- 45s` exclusion buffer around baked-in sponsor reads,
     flags `450s..479.9s` near-miss runtimes honestly (never auto-padding with fluff!), and exports
     `youtube_studio_midroll_timecodes.json` + `MIDROLL_STUDIO_PASTE.txt`.
3. Retention Velocity & Honest Contextual Advertiser Vertical Classification:
   - Audits Cold-Open (`0:00–0:30`) visual cut velocity, time-to-first-evidence graphic, final-20s
     end-screen stage readiness, A/B/C title mobile truncation (`<= 72` chars), and maps actual
     episode subject matter to contextual advertiser categories without stuffing irrelevant buzzwords.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .schemas import CanonicalEditPlan, ChannelProfile, EpisodeSpec, MidRollBreakMarker
from .timecode import RationalFrameRate

HARD_AD_EXCLUSION_PATTERNS: Dict[str, str] = {
    r"\bf+u+c+k(?:ing|ed|er|s)?\b": "Explicit profanity triggers automatic Yellow-Icon ad limitation in opening 60s/packaging.",
    r"\bs+h+i+t(?:ty|s)?\b": "Strong profanity in unquoted narrator hook/title limits Tier-1 brand-safe ad inventory.",
    r"\bbullshit\b": "Strong profanity in unquoted narrator hook/title limits Tier-1 brand-safe ad inventory.",
    r"\bbehead(?:ed|ing|s)?\b": "Graphic violence verb triggers advertiser exclusion.",
    r"\bdismember(?:ed|ment|ing)?\b": "Graphic gore terminology triggers advertiser exclusion.",
    r"\bgorefest\b": "Graphic gore terminology triggers advertiser exclusion.",
}

FIRST_60S_AD_RISK_PATTERNS: Dict[str, str] = {
    r"\bmassacre(?:d|s)?\b": "High yellow-icon risk in first 60s/title; prefer 'contested operation' or 'casualty inquiry' in narrator prose.",
    r"\bslaughter(?:ed|ing)?\b": "High yellow-icon risk in first 60s/title; prefer 'heavy losses' or specific documented figures.",
    r"\bterrorist\s+manifesto\b": "High yellow-icon risk in first 60s; attribute via formal agency/court filing title.",
    r"\bsuicid(?:e|al)\b": "Self-harm keyword in first 60s/title frequently triggers automated yellow-icon review.",
    r"\bbloodbath\b": "Shock-violence metaphor in title/hook risks yellow-icon ad limitation; use concrete stakes instead.",
}

CONTEXTUAL_VERTICALS: Dict[str, Tuple[str, ...]] = {
    "defense_aerospace_public_finance": (
        "pentagon", "defense", "comptroller", "procurement", "appropriation", "audit", "gao", "contract", "inspector general", "military"
    ),
    "macroeconomics_fiscal_policy": (
        "treasury", "budget", "deficit", "bond", "tariff", "inflation", "federal reserve", "tax", "subsidy", "appropriations"
    ),
    "institutional_finance_legal_compliance": (
        "fiduciary", "balance sheet", "10-k", "repo", "clearing", "custodian", "underwriting", "counsel", "indemnity", "deposition", "sec"
    ),
    "enterprise_cloud_cyber_systems": (
        "enterprise", "cloud", "semiconductor", "cybersecurity", "data center", "telemetry", "encryption", "compute", "protocol", "saas"
    ),
    "infrastructure_energy_transit": (
        "transit", "corridor", "grid", "energy", "highway", "rail", "reservoir", "watershed", "municipal", "utility", "zoning"
    ),
    "regulatory_oversight_governance": (
        "committee", "subpoena", "testimony", "hearing", "statute", "filing", "oversight", "compliance", "court", "disclosure"
    ),
    "gaming_hardware_aaa_engine_analysis": (
        "gta", "leonida", "vice", "rockstar", "gameplay", "shader", "ray tracing", "frame", "trailer", "hud", "open world", "console", "npc"
    ),
}

ADVERTISER_COHORT_TIERS: Dict[str, str] = {
    "defense_aerospace_public_finance": "tier_1_b2b_institutional_hnw",
    "macroeconomics_fiscal_policy": "tier_1_b2b_institutional_hnw",
    "institutional_finance_legal_compliance": "tier_1_b2b_institutional_hnw",
    "regulatory_oversight_governance": "tier_1_b2b_institutional_hnw",
    "enterprise_cloud_cyber_systems": "tier_1_b2b_enterprise_tech",
    "infrastructure_energy_transit": "tier_1_b2b_infrastructure_esg",
    "gaming_hardware_aaa_engine_analysis": "tier_1_gaming_hardware_tech",
}

OPEN_LOOP_TENSION_PATTERNS: Tuple[Tuple[str, float, str], ...] = (
    (r"\?", 1.8, "interrogative_cliffhanger"),
    (r"\bwhat\s+happened\s+next\b", 1.7, "what_happened_next"),
    (r"\bburied\s+(?:on|in)\s+(?:page|footnote|section|exhibit|clause|line|table)\b", 1.6, "buried_on_page"),
    (r"\binternal\b", 1.15, "internal_exhibit"),
    (r"\buntil\b", 1.15, "until_pivot"),
    (r"\bhowever\b", 1.05, "however_reversal"),
    (r"\b(?:but\s+what|yet|meanwhile)\b", 0.9, "contrast_hinge"),
    (
        r"\b(?:revealed|contradict(?:ed|s|ing)?|discrepancy|unsealed|redacted|question|footnote|nobody\s+noticed|one\s+problem)\b",
        0.9,
        "evidentiary_reveal",
    ),
)


def strip_verbatim_quotes(text: str) -> str:
    """
    Removes text enclosed in straight (`"..."`) or typographic (`“...”`) double quotes
    so verbatim evidentiary quotes are NEVER flagged or altered by ad-suitability checks.
    """
    return re.sub(r'[“"][^"”]*[”"]', ' "" ', text)


def format_youtube_studio_tc(seconds: float) -> str:
    tot_s = max(0, int(round(seconds)))
    h = tot_s // 3600
    m = (tot_s % 3600) // 60
    s = tot_s % 60
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


@dataclass
class AdSuitabilityAudit:
    green_icon_ready: bool
    hard_blocks: List[str] = field(default_factory=list)
    first_60s_warnings: List[str] = field(default_factory=list)
    verbatim_quotes_protected: int = 0


@dataclass
class CPMReadinessReport:
    episode_id: str
    channel_id: str
    green_icon_ad_safe: bool
    contextual_vertical: str
    midroll_eligible_8min: bool
    near_miss_8min_warning: str
    midroll_count: int
    midroll_timecodes_studio: List[str]
    sponsor_slot_present: bool
    cold_open_shots_first_30s: int
    cold_open_mean_shot_sec: float
    time_to_first_graphic_sec: float
    end_screen_stage_present: bool
    packaging_mobile_titles_ok: bool
    cpm_readiness_score_100: int
    ad_suitability: Dict[str, Any]
    midroll_slots: List[Dict[str, Any]]
    actionable_recommendations: List[str] = field(default_factory=list)
    open_loop_slot_count: int = 0
    open_loop_slot_ratio: float = 0.0
    advertiser_cohort_tier: str = "tier_1_b2b_institutional_hnw"
    cold_open_proof_score: int = 0
    pacing_cadence_ok: bool = True
    mean_midroll_spacing_sec: float = 0.0
    feature_16_22m_target_met: bool = False

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path


class HighCPMMonetizationEngine:
    MIN_MIDROLL_ELIGIBLE_SEC = 480.0
    NEAR_MISS_FLOOR_SEC = 450.0
    FIRST_MIDROLL_MIN_SEC = 90.0
    MIN_MIDROLL_SPACING_SEC = 125.0
    OPTIMAL_MIDROLL_MAX_SPACING_SEC = 165.0
    FEATURE_HIGH_CPM_MIN_SEC = 960.0
    FEATURE_HIGH_CPM_MAX_SEC = 1320.0
    SPONSOR_EXCLUSION_BUFFER_SEC = 45.0
    TAIL_BUFFER_SEC = 35.0

    @classmethod
    def audit_green_icon_ad_suitability(
        cls,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        candidate_titles: Optional[Sequence[str]] = None,
    ) -> AdSuitabilityAudit:
        hard_blocks: List[str] = []
        warnings: List[str] = []
        quotes_protected = 0

        titles_to_check = [spec.title_working, *(candidate_titles or [])]
        for idx, t in enumerate(titles_to_check):
            for pat, reason in HARD_AD_EXCLUSION_PATTERNS.items():
                m = re.search(pat, t, flags=re.IGNORECASE)
                if m:
                    hard_blocks.append(f"Title[{idx}] '{m.group(0)}': {reason}")
            for pat, reason in FIRST_60S_AD_RISK_PATTERNS.items():
                m = re.search(pat, t, flags=re.IGNORECASE)
                if m:
                    warnings.append(f"Title[{idx}] '{m.group(0)}': {reason}")

        cum_est_sec = 0.0
        for seg in spec.narration_segments:
            quotes_protected += len(re.findall(r'[“"][^"”]+[”"]', seg.text))
            unquoted = strip_verbatim_quotes(seg.text)
            seg_dur = seg.duration_sec if seg.duration_sec > 0 else max(3.0, len(seg.text.split()) / 2.5)
            in_first_60s = cum_est_sec < 60.0

            for pat, reason in HARD_AD_EXCLUSION_PATTERNS.items():
                m = re.search(pat, unquoted, flags=re.IGNORECASE)
                if m:
                    hard_blocks.append(f"Segment '{seg.segment_id}' (unquoted '{m.group(0)}'): {reason}")

            if in_first_60s:
                for pat, reason in FIRST_60S_AD_RISK_PATTERNS.items():
                    m = re.search(pat, unquoted, flags=re.IGNORECASE)
                    if m:
                        warnings.append(f"Opening 60s '{seg.segment_id}' (unquoted '{m.group(0)}'): {reason}")

            cum_est_sec += seg_dur

        return AdSuitabilityAudit(
            green_icon_ready=(len(hard_blocks) == 0),
            hard_blocks=hard_blocks,
            first_60s_warnings=warnings,
            verbatim_quotes_protected=quotes_protected,
        )

    @classmethod
    def classify_contextual_vertical(cls, spec: EpisodeSpec, profile: ChannelProfile) -> str:
        corpus = " ".join(
            [spec.title_working]
            + [c.statement for c in spec.claims]
            + [s.text for s in spec.narration_segments[:4]]
        ).lower()
        best_v = "gaming_hardware_aaa_engine_analysis" if profile.channel_id == "six_insider" else "regulatory_oversight_governance"
        best_hits = 0
        for vert, terms in CONTEXTUAL_VERTICALS.items():
            hits = sum(1 for t in terms if t in corpus)
            if hits > best_hits:
                best_hits = hits
                best_v = vert
        return best_v

    @classmethod
    def classify_advertiser_cohort_tier(
        cls,
        vertical: str,
        profile: ChannelProfile,
        green_icon_ready: bool = True,
    ) -> str:
        if not green_icon_ready:
            return "limited_yellow_icon_risk"
        default_tier = (
            "tier_1_gaming_hardware_tech"
            if profile.channel_id == "six_insider"
            else "tier_1_b2b_institutional_hnw"
        )
        return ADVERTISER_COHORT_TIERS.get(vertical, default_tier)

    @classmethod
    def is_mid_sentence_break(cls, text: str) -> bool:
        """
        Guards against placing a `YT_MIDROLL_SLOT` mid-sentence (e.g., trailing comma,
        colon, em-dash, or dangling preposition/conjunction without terminal punctuation).
        """
        stripped = text.strip()
        if not stripped:
            return False
        core = stripped.rstrip('"\'”’)] ')
        if not core:
            return False
        if core[-1] in (",", ";", ":", "—", "–", "-"):
            return True
        if core[-1] not in (".", "?", "!", "…") and re.search(
            r"\b(?:and|or|but|because|while|although|the|a|an|of|to|in|for|with|from|by|at|into|that|which|who|whose)\s*$",
            core,
            flags=re.IGNORECASE,
        ):
            return True
        return False

    @classmethod
    def score_open_loop_bridge(
        cls,
        text: str,
        is_chapter_hinge: bool,
        next_text: str = "",
    ) -> Tuple[float, bool, str, List[str]]:
        """
        Scores pre-midroll open-loop tension bridges (`?`, `until`, `however`,
        `what happened next`, `buried on page`, `internal`, chapter cliffhangers)
        so `YT_MIDROLL_SLOT` breaks land at peak curiosity retention hinges.
        """
        txt = text.strip()
        lead_in = txt[-160:] if len(txt) > 160 else txt
        signals: List[str] = []
        tension_bonus = 0.0

        for pat, weight, label in OPEN_LOOP_TENSION_PATTERNS:
            if re.search(pat, lead_in, flags=re.IGNORECASE):
                tension_bonus += weight
                signals.append(label)

        nxt_head = next_text.strip()[:90]
        if is_chapter_hinge and nxt_head and re.search(
            r"^\s*(?:until|however|but\s+when|yet|within\s+\d+|twenty-four\s+hours|three\s+days)\b",
            nxt_head,
            flags=re.IGNORECASE,
        ):
            tension_bonus += 0.45
            signals.append("next_chapter_pivot")

        clean_end = lead_in.rstrip('"\'”’)] ').endswith((".", "?", "!", "…"))
        sentence_bonus = 0.25 if clean_end else 0.0
        has_open_loop = len(signals) > 0
        base = 2.2 if is_chapter_hinge else 1.0
        score = round(base + sentence_bonus + min(4.2, tension_bonus), 3)

        if is_chapter_hinge and has_open_loop:
            b_type = "open_loop_chapter_hinge"
        elif has_open_loop:
            b_type = "open_loop_tension_bridge"
        else:
            b_type = "natural_clause_valley"
        return score, has_open_loop, b_type, signals

    @classmethod
    def has_open_loop_tension(cls, text: str) -> bool:
        return cls.score_open_loop_bridge(text, is_chapter_hinge=False)[1]

    @classmethod
    def plan_midroll_ad_breaks(
        cls,
        spec: EpisodeSpec,
        rate: RationalFrameRate,
        segment_timings: Sequence[Dict[str, Any]],
        soundbite_windows: Sequence[Dict[str, Any]],
        total_frames: int,
    ) -> Tuple[List[MidRollBreakMarker], str]:
        total_sec = rate.frames_to_sec(total_frames)
        if total_sec < cls.MIN_MIDROLL_ELIGIBLE_SEC:
            near_miss = ""
            if total_sec >= cls.NEAR_MISS_FLOOR_SEC:
                gap_s = round(cls.MIN_MIDROLL_ELIGIBLE_SEC - total_sec, 1)
                near_miss = (
                    f"Episode runtime is {format_youtube_studio_tc(total_sec)} ({total_sec:.1f}s) — "
                    f"{gap_s:.1f}s short of YouTube's 8:00 (480s) mid-roll threshold. "
                    "Add verified primary-source analysis if mid-roll ad inventory is desired (never pad with empty filler)."
                )
            return [], near_miss

        sponsor_ranges = [
            (
                float(s["start_sec"]) - cls.SPONSOR_EXCLUSION_BUFFER_SEC,
                float(s["end_sec"]) + cls.SPONSOR_EXCLUSION_BUFFER_SEC,
            )
            for s in segment_timings
            if s.get("is_sponsor")
        ]
        sb_ranges = [
            (float(sb["timeline_start_sec"]) - 2.0, float(sb["timeline_end_sec"]) + 2.0)
            for sb in soundbite_windows
        ]

        candidates: List[Tuple[float, float, int, str, str, bool]] = []
        for idx, seg in enumerate(segment_timings):
            if seg.get("is_sponsor"):
                continue
            cand_sec = float(seg["end_sec"])
            if cand_sec < cls.FIRST_MIDROLL_MIN_SEC or cand_sec > (total_sec - cls.TAIL_BUFFER_SEC):
                continue
            if any(r0 <= cand_sec <= r1 for r0, r1 in sponsor_ranges):
                continue
            if any(r0 <= cand_sec <= r1 for r0, r1 in sb_ranges):
                continue

            txt = str(seg.get("text", "")).strip()
            if cls.is_mid_sentence_break(txt):
                continue

            last_sent = txt[-120:] if len(txt) > 120 else txt
            nxt_seg = segment_timings[idx + 1] if idx + 1 < len(segment_timings) else seg
            nxt_ch = nxt_seg["chapter_index"]
            nxt_txt = str(nxt_seg.get("text", "")) if idx + 1 < len(segment_timings) else ""
            is_chapter_hinge = int(nxt_ch) != int(seg["chapter_index"])
            score, has_open_loop, b_type, _ = cls.score_open_loop_bridge(
                txt, is_chapter_hinge=is_chapter_hinge, next_text=nxt_txt
            )
            candidates.append((cand_sec, score, int(seg["chapter_index"]), b_type, last_sent, has_open_loop))

        selected: List[MidRollBreakMarker] = []
        last_placed_sec = -999.0
        ordered = sorted(candidates, key=lambda x: x[0])
        for i, (cand_sec, sc, ch_idx, b_type, excerpt, has_open_loop) in enumerate(ordered):
            if cand_sec - last_placed_sec >= cls.MIN_MIDROLL_SPACING_SEC:
                if last_placed_sec < 0.0:
                    lookahead_limit = max(
                        cand_sec + (20.0 if not has_open_loop else 0.0),
                        min(cand_sec + 40.0, cls.OPTIMAL_MIDROLL_MAX_SPACING_SEC),
                    )
                else:
                    optimal_ceiling = last_placed_sec + cls.OPTIMAL_MIDROLL_MAX_SPACING_SEC
                    if cand_sec <= optimal_ceiling:
                        lookahead_limit = max(cand_sec + 15.0, optimal_ceiling)
                    else:
                        lookahead_limit = cand_sec + (25.0 if not has_open_loop else 10.0)

                if any(o[0] <= lookahead_limit and o[1] > sc for o in ordered[i + 1 :]):
                    continue
                slot_num = len(selected) + 1
                f_idx = min(total_frames - 1, max(1, rate.sec_to_frames(cand_sec)))
                selected.append(
                    MidRollBreakMarker(
                        slot_id=f"midroll_{slot_num:02d}",
                        frame=f_idx,
                        timestamp_sec=round(cand_sec, 3),
                        youtube_studio_tc=format_youtube_studio_tc(cand_sec),
                        chapter_index=ch_idx,
                        bridge_type=b_type,
                        lead_in_excerpt=excerpt,
                    )
                )
                last_placed_sec = cand_sec

        return selected, ""

    @classmethod
    def export_midroll_studio_files(cls, plan: CanonicalEditPlan, out_dir: Path) -> Optional[Dict[str, str]]:
        if not plan.midroll_markers:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        json_p = out_dir / "youtube_studio_midroll_timecodes.json"
        txt_p = out_dir / "MIDROLL_STUDIO_PASTE.txt"
        open_loop_cnt = sum(
            1
            for m in plan.midroll_markers
            if m.bridge_type.startswith("open_loop") or cls.has_open_loop_tension(m.lead_in_excerpt)
        )
        payload = {
            "episode_id": plan.episode_id,
            "total_duration_sec": plan.total_duration_sec,
            "midroll_eligible": True,
            "slot_count": len(plan.midroll_markers),
            "open_loop_slot_count": open_loop_cnt,
            "open_loop_slot_ratio": round(open_loop_cnt / max(1, len(plan.midroll_markers)), 3),
            "optimal_cadence_window_sec": [cls.MIN_MIDROLL_SPACING_SEC, cls.OPTIMAL_MIDROLL_MAX_SPACING_SEC],
            "sponsor_exclusion_buffer_sec": cls.SPONSOR_EXCLUSION_BUFFER_SEC,
            "studio_timecodes": [m.youtube_studio_tc for m in plan.midroll_markers],
            "slots": [asdict(m) for m in plan.midroll_markers],
        }
        json_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        lines = [
            f"# YouTube Studio Manual Mid-Roll Paste Sheet — {plan.episode_id}",
            f"# Total Runtime: {format_youtube_studio_tc(plan.total_duration_sec)} ({plan.total_duration_sec:.1f}s)",
            "",
            *[
                f"{m.youtube_studio_tc}  # {m.slot_id} (Ch {m.chapter_index:02d} — {m.bridge_type})"
                for m in plan.midroll_markers
            ],
        ]
        txt_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"midroll_json": str(json_p), "midroll_paste_txt": str(txt_p)}

    @classmethod
    def compute_cold_open_proof_score(
        cls,
        spec: EpisodeSpec,
        total_sec: float,
        mean_cold_35s: float,
        first_gfx_s: float,
        ad_audit: AdSuitabilityAudit,
    ) -> int:
        """
        Scores the `0:00–0:35` proof-first Cold Open hook (`0..100`) across visual cut
        velocity, early `V3` evidence reveal, concrete citation/open-loop tension, and
        Green-Icon opening safety.
        """
        if total_sec < 15.0 or mean_cold_35s <= 4.5:
            pace_pts = 35
        elif mean_cold_35s <= 6.0:
            pace_pts = 25
        elif mean_cold_35s <= 8.0:
            pace_pts = 14
        else:
            pace_pts = 5

        if first_gfx_s <= 8.0:
            gfx_pts = 30
        elif first_gfx_s <= 12.0:
            gfx_pts = 22
        elif first_gfx_s <= 20.0:
            gfx_pts = 12
        else:
            gfx_pts = 0

        cum_s = 0.0
        opening_parts: List[str] = []
        for seg in spec.narration_segments:
            if cum_s >= 35.0 and opening_parts:
                break
            opening_parts.append(seg.text)
            seg_d = seg.duration_sec if seg.duration_sec > 0 else max(3.0, len(seg.text.split()) / 2.5)
            cum_s += seg_d
        opening_corpus = " ".join(opening_parts + [c.statement for c in spec.claims[:2]])
        has_concrete_proof = bool(
            re.search(
                r"(?:\$\d|\d+(?:\.\d+)?%|\b(?:19|20)\d{2}\b|\bpage\s+\d+|\bsection\s+\d+|\bform\s+10-k|\bgao\b|\baudit\b|\bfiling\b|\bsubpoena\b|\bconfirmed\b|\btrailer\b|\bframe\b)",
                opening_corpus,
                flags=re.IGNORECASE,
            )
        )
        has_quote_or_hook = bool(re.search(r'[“"][^"”]+[”"]', opening_corpus)) or cls.has_open_loop_tension(opening_corpus)
        proof_pts = (12 if has_concrete_proof else 4) + (8 if has_quote_or_hook else 0)

        if ad_audit.green_icon_ready and not ad_audit.first_60s_warnings:
            safety_pts = 15
        elif ad_audit.green_icon_ready:
            safety_pts = 8
        else:
            safety_pts = 0

        return max(0, min(100, pace_pts + gfx_pts + proof_pts + safety_pts))

    @classmethod
    def evaluate_episode_cpm_readiness(
        cls,
        spec: EpisodeSpec,
        plan: CanonicalEditPlan,
        profile: ChannelProfile,
        packaging_concepts: Sequence[Dict[str, Any]],
        out_report_path: Optional[Path] = None,
    ) -> CPMReadinessReport:
        rate = plan.rate
        titles = [str(c.get("title", "")) for c in packaging_concepts]
        ad_audit = cls.audit_green_icon_ad_suitability(spec, profile, candidate_titles=titles)
        vertical = cls.classify_contextual_vertical(spec, profile)
        cohort_tier = cls.classify_advertiser_cohort_tier(
            vertical, profile, green_icon_ready=ad_audit.green_icon_ready
        )

        f_30s = rate.sec_to_frames(min(30.0, plan.total_duration_sec))
        f_35s = rate.sec_to_frames(min(35.0, plan.total_duration_sec))
        v1_shots = sorted(
            [d for d in plan.decisions if d.track_type == "video" and d.track_index == 1],
            key=lambda d: d.timeline_start_frame,
        )
        v3_gfx = sorted(
            [d for d in plan.decisions if d.track_type == "video" and d.track_index == 3],
            key=lambda d: d.timeline_start_frame,
        )
        cold_shots = [d for d in v1_shots if d.timeline_start_frame < f_30s]
        cold_window_s = min(30.0, max(1.0, plan.total_duration_sec))
        mean_cold_s = round(cold_window_s / max(1, len(cold_shots)), 2)

        cold_shots_35s = [d for d in v1_shots if d.timeline_start_frame < f_35s]
        cold_window_35s = min(35.0, max(1.0, plan.total_duration_sec))
        mean_cold_35s = round(cold_window_35s / max(1, len(cold_shots_35s)), 2)

        first_gfx_s = round(rate.frames_to_sec(v3_gfx[0].timeline_start_frame), 2) if v3_gfx else 999.0
        has_end_card = any(
            d.graphic_spec and d.graphic_spec.component_type == "chapter_end_card"
            and d.graphic_spec.payload.get("mode") == "end_card"
            for d in v3_gfx
        )
        sponsor_present = any(s.is_sponsor_segment for s in spec.narration_segments)
        titles_mobile_ok = bool(titles) and all(len(t) <= 72 for t in titles)

        total_sec = plan.total_duration_sec
        midroll_elig = total_sec >= cls.MIN_MIDROLL_ELIGIBLE_SEC
        feature_target_met = cls.FEATURE_HIGH_CPM_MIN_SEC <= total_sec <= cls.FEATURE_HIGH_CPM_MAX_SEC
        near_miss_msg = ""
        if cls.NEAR_MISS_FLOOR_SEC <= total_sec < cls.MIN_MIDROLL_ELIGIBLE_SEC:
            near_miss_msg = (
                f"Runtime {format_youtube_studio_tc(total_sec)} is {480.0 - total_sec:.1f}s shy of 8:00 mid-roll unlock."
            )

        markers = list(plan.midroll_markers)
        open_loop_cnt = sum(
            1
            for m in markers
            if m.bridge_type.startswith("open_loop") or cls.has_open_loop_tension(m.lead_in_excerpt)
        )
        open_loop_ratio = round(open_loop_cnt / len(markers), 3) if markers else 0.0

        gaps = [
            round(markers[k].timestamp_sec - markers[k - 1].timestamp_sec, 3)
            for k in range(1, len(markers))
        ]
        mean_spacing_s = round(sum(gaps) / len(gaps), 2) if gaps else 0.0

        sponsor_chapter_starts = [
            rate.frames_to_sec(cm.start_frame)
            for cm in plan.chapter_markers
            if cm.is_sponsor
        ]
        non_sponsor_gaps = [
            markers[k].timestamp_sec - markers[k - 1].timestamp_sec
            for k in range(1, len(markers))
            if not any(markers[k - 1].timestamp_sec <= sp_s <= markers[k].timestamp_sec for sp_s in sponsor_chapter_starts)
        ]

        cold_pace_ok = (total_sec < 30.0) or (mean_cold_s <= 6.5)
        midroll_cadence_ok = True
        if midroll_elig:
            if not markers:
                midroll_cadence_ok = False
            else:
                first_ok = markers[0].timestamp_sec >= (cls.FIRST_MIDROLL_MIN_SEC - 0.5)
                min_gap_ok = all(g >= (cls.MIN_MIDROLL_SPACING_SEC - 0.5) for g in gaps)
                feature_density_ok = True
                if total_sec >= cls.FEATURE_HIGH_CPM_MIN_SEC and non_sponsor_gaps:
                    feature_density_ok = (sum(non_sponsor_gaps) / len(non_sponsor_gaps)) <= 185.0
                midroll_cadence_ok = first_ok and min_gap_ok and feature_density_ok
        pacing_cadence_ok = bool(cold_pace_ok and midroll_cadence_ok)

        cold_proof_score = cls.compute_cold_open_proof_score(
            spec=spec,
            total_sec=total_sec,
            mean_cold_35s=mean_cold_35s,
            first_gfx_s=first_gfx_s,
            ad_audit=ad_audit,
        )

        recs: List[str] = []
        score = 100
        if not ad_audit.green_icon_ready:
            score -= 40
            recs.extend(ad_audit.hard_blocks)
        if ad_audit.first_60s_warnings:
            score -= 8
            recs.extend(ad_audit.first_60s_warnings[:2])
        if total_sec >= 30.0 and mean_cold_s > 6.5:
            score -= 10
            recs.append(
                f"Cold-open visual pace averages {mean_cold_s:.1f}s/shot in 0:00–0:30; aim for <= 4.5s/shot to maximize early hold."
            )
        if first_gfx_s > 12.0 and total_sec >= 20.0:
            score -= 6
            recs.append(f"First on-screen evidence graphic appears at {first_gfx_s:.1f}s; surface visual proof within 0:00–0:08.")
        if total_sec >= 45.0 and not has_end_card:
            score -= 6
            recs.append("Add a final-20s chapter_end_card (mode='end_card') stage to drive binge-session click-through.")
        if near_miss_msg:
            score -= 5
            recs.append(near_miss_msg)
        if not titles_mobile_ok:
            score -= 5
            recs.append("Shorten at least one A/B/C packaging title to <= 65–70 chars to avoid mobile feed truncation.")
        if midroll_elig and markers and open_loop_ratio < 0.5:
            score -= 4
            recs.append(
                "Upgrade pre-midroll lead-ins with open-loop tension bridges ('?', 'until', 'however', 'buried on page') so >= 75% of YT_MIDROLL_SLOT breaks sit on cliffhangers."
            )

        report = CPMReadinessReport(
            episode_id=spec.episode_id,
            channel_id=profile.channel_id,
            green_icon_ad_safe=ad_audit.green_icon_ready,
            contextual_vertical=vertical,
            midroll_eligible_8min=midroll_elig,
            near_miss_8min_warning=near_miss_msg,
            midroll_count=len(markers),
            midroll_timecodes_studio=[m.youtube_studio_tc for m in markers],
            sponsor_slot_present=sponsor_present,
            cold_open_shots_first_30s=len(cold_shots),
            cold_open_mean_shot_sec=mean_cold_s,
            time_to_first_graphic_sec=first_gfx_s,
            end_screen_stage_present=has_end_card,
            packaging_mobile_titles_ok=titles_mobile_ok,
            cpm_readiness_score_100=max(0, min(100, score)),
            ad_suitability=asdict(ad_audit),
            midroll_slots=[asdict(m) for m in markers],
            actionable_recommendations=recs,
            open_loop_slot_count=open_loop_cnt,
            open_loop_slot_ratio=open_loop_ratio,
            advertiser_cohort_tier=cohort_tier,
            cold_open_proof_score=cold_proof_score,
            pacing_cadence_ok=pacing_cadence_ok,
            mean_midroll_spacing_sec=mean_spacing_s,
            feature_16_22m_target_met=feature_target_met,
        )
        if out_report_path is not None:
            report.save(out_report_path)
        return report
