"""
Channel-Aware Editorial, Cold-Open Proof, Mid-Roll Cadence & Quote-Safe Green-Icon Auditor
(`piq_story_engine/cpm_script_auditor.py`, `studio_core` v2.2.0)

Upgrades:
1. Source Grounding: Every `cited_fact_id` in `DirectorBlueprint` must exist in `EvidenceVault`.
2. Verbatim Quote Protection & Green-Icon Ad-Suitability Shield:
   - Direct quotes inside `"..."` or `“...”` are strictly preserved verbatim and NEVER flagged or
     altered by currency expansion or ad-safety regexes.
   - Unquoted narrator prose and working titles are audited for Tier-1 Green-Icon ad suitability.
3. Cold Open `0:00–0:35` Proof-First Scoring:
   - Scores concrete receipt/date/figure grounding, contradiction/curiosity hook tension, zero
     throat-clearing intro fluff, and early visual proof pacing inside the opening 35 seconds.
4. Pre-Midroll Open-Loop Bridge & Cadence Auditing:
   - Enforces `>= 90s` first mid-roll slot, `125s–165s` target cadence window, `+/- 45s` sponsor
     exclusion buffer, clean sentence boundaries, and open-loop cliffhanger tension bridges.
5. Editorial Integrity (`Power In Question` & `6ixInsider`):
   - Never forces non-financial subjects into financial-scandal CPM jargon (`high_cpm_term_hits` is
     recorded strictly as an informational metric, never a blocking failure).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .schemas import ChapterBlueprint, DirectorBlueprint, EvidenceVault

HIGH_CPM_INSTITUTIONAL_TERMS = frozenset(
    [
        "balance", "sheet", "treasury", "fiduciary", "liability", "bondholders",
        "disclosure", "filing", "10-k", "10-q", "8-k", "collateral", "clearing",
        "liquidity", "underwriting", "valuation", "subsidiary", "equity", "credit",
        "capital", "yield", "sovereign", "audit", "compliance", "statutory",
        "contract", "shareholders", "institutional", "derivatives", "insolvency",
    ]
)

INTRO_FLUFF_PATTERNS = [
    re.compile(
        r"^\s*(hey guys|welcome back to power in question|welcome back to 6ixinsider|welcome back|in today's video|before we dive in)[,!.\s]*",
        re.I,
    ),
]

OUTRO_SIGNPOST_PATTERNS = [
    re.compile(
        r"\b(in conclusion|to wrap things up|to summarize everything|thanks for watching|don't forget to like and subscribe)[,!.\s]*",
        re.I,
    ),
]

QUOTE_SPAN_RE = re.compile(r'(".*?"|“.*?”)', re.S)

HARD_AD_EXCLUSION_PATTERNS: Dict[str, str] = {
    r"\bf+u+c+k(?:ing|ed|er|s)?\b": "Explicit profanity triggers Yellow-Icon ad limitation outside verbatim quotes.",
    r"\bs+h+i+t(?:ty|s)?\b": "Strong profanity in unquoted narrator prose/title limits Tier-1 ad inventory.",
    r"\bbullshit\b": "Strong profanity in unquoted narrator prose/title limits Tier-1 ad inventory.",
    r"\bbehead(?:ed|ing|s)?\b": "Graphic violence verb triggers advertiser exclusion outside verbatim quotes.",
    r"\bdismember(?:ed|ment|ing)?\b": "Graphic gore terminology triggers advertiser exclusion outside verbatim quotes.",
    r"\bgorefest\b": "Graphic gore terminology triggers advertiser exclusion outside verbatim quotes.",
}

FIRST_60S_AD_RISK_PATTERNS: Dict[str, str] = {
    r"\bmassacre(?:d|s)?\b": "High yellow-icon risk in opening 60s/title; prefer concrete documented figures.",
    r"\bslaughter(?:ed|ing)?\b": "High yellow-icon risk in opening 60s/title; prefer neutral factual attribution.",
    r"\bterrorist\s+manifesto\b": "High yellow-icon risk in opening 60s; cite formal agency/docket filing title.",
    r"\bsuicid(?:e|al)\b": "Self-harm keyword in opening 60s/title triggers automated yellow-icon review.",
    r"\bbloodbath\b": "Shock-violence metaphor in opening 60s/title risks yellow-icon limitation.",
}

COLD_OPEN_SHOCK_REWRITES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bbloodbath\b", re.I), "financial rout"),
    (re.compile(r"\bgorefest\b", re.I), "severe breakdown"),
)

OPEN_LOOP_BRIDGE_PATTERNS: Tuple[Tuple[re.Pattern[str], float, str], ...] = (
    (re.compile(r"\?"), 1.8, "interrogative_cliffhanger"),
    (re.compile(r"\bwhat\s+happened\s+next\b", re.I), 1.7, "what_happened_next"),
    (re.compile(r"\bburied\s+(?:on|in)\s+(?:page|footnote|section|exhibit|clause|line|table)\b", re.I), 1.6, "buried_on_page"),
    (re.compile(r"\binternal\b", re.I), 1.15, "internal_exhibit"),
    (re.compile(r"\buntil\b", re.I), 1.15, "until_pivot"),
    (re.compile(r"\bhowever\b", re.I), 1.05, "however_reversal"),
    (re.compile(r"\b(?:but\s+what|yet|meanwhile|instead)\b", re.I), 0.9, "contrast_hinge"),
    (
        re.compile(
            r"\b(?:revealed|contradict(?:ed|s|ing)?|discrepancy|unsealed|redacted|question|footnote|nobody\s+noticed|one\s+problem|who|where|how|why)\b",
            re.I,
        ),
        0.9,
        "evidentiary_reveal",
    ),
)

PROOF_RECEIPT_RE = re.compile(
    r"(\$\d|\b\d+(?:\.\d+)?\s*(?:billion|million|trillion|thousand|percent|%)\b|"
    r"\b(?:19|20)\d{2}\b|\b(?:10-k|10-q|8-k|def\s*14a|footnote|section|exhibit|page|docket|filing|hearing|audit|ledger|model|capture|frame|trailer)\b|"
    r"\b(?:monday|tuesday|wednesday|thursday|friday|january|february|march|april|may|june|july|august|september|october|november|december)\b)",
    re.I,
)

PROOF_TENSION_RE = re.compile(
    r"(\?|\b(?:yet|but|however|until|despite|vanished|hid|hidden|contradict|competing|starkly|never|zero|unindexed|discrepancy|exposed)\b)",
    re.I,
)


def strip_verbatim_quotes(text: str) -> str:
    """Replaces text inside straight (`\"...\"`) or typographic (`“...”`) quotes with empty quote placeholders."""
    return QUOTE_SPAN_RE.sub(' "" ', text)


def _transform_outside_quotes(text: str, fn) -> str:
    """Applies text transformations strictly outside verbatim quotation marks."""
    parts = QUOTE_SPAN_RE.split(text)
    out: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
        else:
            out.append(fn(part))
    return "".join(out)


def _preserve_initial_case(match_text: str, replacement: str) -> str:
    if match_text.isupper():
        return replacement.upper()
    if match_text and match_text[0].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement


@dataclass
class ScriptAuditReport:
    passed: bool
    total_spoken_words: int
    estimated_runtime_minutes: float
    chapter_count: int
    midroll_hinge_count: int
    soundbite_count: int
    organic_cta_count: int
    high_cpm_term_hits: int
    avg_words_per_sentence: float
    channel_id: str = "power_in_question"
    evidence_gaps: List[str] = field(default_factory=list)
    auto_fixes_applied: List[str] = field(default_factory=list)
    blocking_errors: List[str] = field(default_factory=list)
    green_icon_ready: bool = True
    verbatim_quotes_protected: int = 0
    ad_suitability_warnings: List[str] = field(default_factory=list)
    cold_open_proof_score: float = 0.0
    cold_open_proof_signals: List[str] = field(default_factory=list)
    midroll_open_loop_ratio: float = 1.0
    midroll_audit: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class CPMScriptAuditor:
    """Audits and heals a DirectorBlueprint while protecting verbatim quotes and editorial neutrality."""

    WORDS_PER_MINUTE = 155.0
    COLD_OPEN_WINDOW_SEC = 35.0
    MIN_MIDROLL_ELIGIBLE_SEC = 480.0
    FIRST_MIDROLL_MIN_SEC = 90.0
    MIDROLL_CADENCE_MIN_SEC = 125.0
    MIDROLL_CADENCE_MAX_SEC = 165.0
    SPONSOR_EXCLUSION_SEC = 45.0

    @classmethod
    def auto_clean_narration_for_fish_tts(
        cls, text: str, is_cold_open: bool = False, is_final_chapter: bool = False
    ) -> tuple[str, List[str]]:
        fixes: List[str] = []
        cleaned = text.strip()

        no_prefix = re.sub(r"^(NARRATOR|DIRECTOR|VOICEOVER|HOST)\s*:\s*", "", cleaned, flags=re.I)
        if no_prefix != cleaned:
            fixes.append("Removed speaker label prefix from narration.")
            cleaned = no_prefix

        def _strip_stage_brackets(seg: str) -> str:
            return re.sub(r"\[[^\]]*\]", "", seg)

        no_brackets = _transform_outside_quotes(cleaned, _strip_stage_brackets)
        if no_brackets != cleaned:
            fixes.append("Stripped bracketed stage cue outside verbatim quotes.")
            cleaned = no_brackets.strip()

        if is_cold_open:
            for rx in INTRO_FLUFF_PATTERNS:
                if rx.search(cleaned) and not cleaned.startswith(('"', "“")):
                    cleaned = rx.sub("", cleaned).strip()
                    if cleaned:
                        cleaned = cleaned[0].upper() + cleaned[1:]
                    fixes.append("Removed throat-clearing intro phrase in Cold Open.")

            def _soften_cold_open_shock(seg: str) -> str:
                out_s = seg
                for rx, repl in COLD_OPEN_SHOCK_REWRITES:
                    out_s = rx.sub(lambda m, r=repl: _preserve_initial_case(m.group(0), r), out_s)
                return out_s

            softened = _transform_outside_quotes(cleaned, _soften_cold_open_shock)
            if softened != cleaned:
                fixes.append("Replaced yellow-icon shock metaphor outside verbatim quotes in Cold Open.")
                cleaned = softened

        if is_final_chapter:
            def _strip_outro(seg: str) -> str:
                out_s = seg
                for rx in OUTRO_SIGNPOST_PATTERNS:
                    out_s = rx.sub("", out_s)
                return out_s

            trimmed_outro = _transform_outside_quotes(cleaned, _strip_outro)
            if trimmed_outro != cleaned:
                fixes.append("Removed generic outro signpost phrase.")
                cleaned = trimmed_outro

        def _expand_money_outside_quotes(seg: str) -> str:
            def _expand_money(m: re.Match) -> str:
                num = m.group(1)
                unit = m.group(2).upper()
                unit_word = {"B": "billion", "M": "million", "T": "trillion", "K": "thousand"}[unit]
                return f"{num} {unit_word} dollars"

            s2 = re.sub(r"\$(\d+(?:\.\d+)?)\s*([BMTKbmtk])\b", _expand_money, seg)
            return s2.replace("§", "Section ").replace(" & ", " and ")

        expanded = _transform_outside_quotes(cleaned, _expand_money_outside_quotes)
        if expanded != cleaned:
            fixes.append("Expanded currency/statute symbols outside verbatim quotes for TTS clarity.")
            cleaned = expanded

        cleaned = _transform_outside_quotes(cleaned, lambda s: re.sub(r"\s{2,}", " ", s)).strip()
        return cleaned, fixes

    @classmethod
    def score_cold_open_proof_first(
        cls,
        cold_open_chapter: Optional[ChapterBlueprint],
    ) -> Dict[str, Any]:
        """Scores Cold Open `0:00–0:35` (~first 90 words) for proof-first receipts, hook tension, and visual velocity."""
        if cold_open_chapter is None:
            return {"score": 0.0, "proof_ready": False, "signals": [], "window_words": 0}

        words_per_sec = cls.WORDS_PER_MINUTE / 60.0
        max_window_words = int(round(cls.COLD_OPEN_WINDOW_SEC * words_per_sec))
        full_text = " ".join(cold_open_chapter.spoken_narration_paragraphs).strip()
        words = full_text.split()
        window_text = " ".join(words[:max_window_words])
        unquoted_window = strip_verbatim_quotes(window_text)

        score = 0.0
        signals: List[str] = []

        if not any(rx.search(unquoted_window) for rx in INTRO_FLUFF_PATTERNS) and len(words) >= 12:
            score += 2.5
            signals.append("zero_intro_fluff_0_35s")

        receipt_hits = len(PROOF_RECEIPT_RE.findall(window_text)) + len(QUOTE_SPAN_RE.findall(window_text))
        if receipt_hits >= 2:
            score += 3.5
            signals.append("multi_receipt_anchor_0_35s")
        elif receipt_hits == 1:
            score += 2.5
            signals.append("primary_receipt_anchor_0_35s")

        if PROOF_TENSION_RE.search(window_text):
            score += 2.0
            signals.append("contradiction_or_curiosity_gap_0_35s")

        beats = cold_open_chapter.visual_beats or []
        if beats:
            early_durs = [float(b.est_duration_sec) for b in beats[:8] if float(b.est_duration_sec) > 0]
            mean_hold = (sum(early_durs) / len(early_durs)) if early_durs else 5.0
            has_proof_gfx = any(
                b.v3_template and b.v3_template != "clean_broll_breather" for b in beats[:3]
            )
            if mean_hold <= 4.8 or has_proof_gfx:
                score += 2.0
                signals.append("kinetic_visual_proof_0_35s")
            else:
                score += 1.0
                signals.append("visual_beat_present_0_35s")

        final_score = round(min(10.0, score), 2)
        return {
            "score": final_score,
            "proof_ready": final_score >= 5.0,
            "signals": signals,
            "window_words": min(len(words), max_window_words),
            "window_sec": cls.COLD_OPEN_WINDOW_SEC,
        }

    @classmethod
    def audit_green_icon_ad_suitability(
        cls,
        blueprint: DirectorBlueprint,
        candidate_titles: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """
        Quote-safe Green-Icon ad-suitability check:
        - NEVER flags verbatim `\"...\"` or `“...”` quotes from primary filings or sworn testimony.
        - Flags explicit profanity/gore outside quotes (`hard_blocks`) and opening-60s yellow-icon terms (`warnings`).
        """
        hard_blocks: List[str] = []
        warnings: List[str] = []
        quotes_protected = 0
        words_per_sec = cls.WORDS_PER_MINUTE / 60.0

        titles = list(blueprint.working_titles or []) + list(candidate_titles or [])
        for idx, raw_title in enumerate(titles):
            quotes_protected += len(QUOTE_SPAN_RE.findall(raw_title))
            unquoted_title = strip_verbatim_quotes(raw_title)
            for pat, reason in HARD_AD_EXCLUSION_PATTERNS.items():
                m = re.search(pat, unquoted_title, flags=re.I)
                if m:
                    hard_blocks.append(f"WorkingTitle[{idx}] unquoted '{m.group(0)}': {reason}")
            for pat, reason in FIRST_60S_AD_RISK_PATTERNS.items():
                m = re.search(pat, unquoted_title, flags=re.I)
                if m:
                    warnings.append(f"WorkingTitle[{idx}] unquoted '{m.group(0)}': {reason}")

        cum_sec = 0.0
        for ch in blueprint.chapters:
            ch_text = " ".join(ch.spoken_narration_paragraphs)
            quotes_protected += len(QUOTE_SPAN_RE.findall(ch_text))
            unquoted = strip_verbatim_quotes(ch_text)
            est_sec = max(3.0, len(ch_text.split()) / words_per_sec)

            for pat, reason in HARD_AD_EXCLUSION_PATTERNS.items():
                m = re.search(pat, unquoted, flags=re.I)
                if m:
                    hard_blocks.append(f"CH {ch.chapter_index:02d} unquoted '{m.group(0)}': {reason}")

            if cum_sec < 60.0:
                unquoted_60s = unquoted
                if cum_sec + est_sec > 60.0:
                    rem_words = max(1, int(round((60.0 - cum_sec) * words_per_sec)))
                    unquoted_60s = " ".join(unquoted.split()[:rem_words])
                for pat, reason in FIRST_60S_AD_RISK_PATTERNS.items():
                    m = re.search(pat, unquoted_60s, flags=re.I)
                    if m:
                        warnings.append(f"CH {ch.chapter_index:02d} opening-60s unquoted '{m.group(0)}': {reason}")

            cum_sec += est_sec

        return {
            "green_icon_ready": len(hard_blocks) == 0,
            "hard_blocks": hard_blocks,
            "first_60s_warnings": warnings,
            "verbatim_quotes_protected": quotes_protected,
        }

    @staticmethod
    def is_mid_sentence_break(text: str) -> bool:
        stripped = text.strip()
        if not stripped:
            return False
        core = stripped.rstrip('"\'”’)] ')
        if not core:
            return False
        if core[-1] in (",", ";", ":", "—", "–", "-"):
            return True
        if core[-1] not in (".", "?", "!", "…"):
            return True
        return False

    @classmethod
    def score_open_loop_bridge(
        cls,
        chapter_narration: str,
        open_loop_question: str = "",
        next_chapter_narration: str = "",
    ) -> Tuple[float, bool, List[str]]:
        txt = chapter_narration.strip()
        lead_in = txt[-180:] if len(txt) > 180 else txt
        probe = f"{lead_in} {open_loop_question.strip()}".strip()
        signals: List[str] = []
        bonus = 0.0
        for rx, weight, label in OPEN_LOOP_BRIDGE_PATTERNS:
            if rx.search(probe):
                bonus += weight
                signals.append(label)

        nxt_head = next_chapter_narration.strip()[:90]
        if nxt_head and re.search(
            r"^\s*(?:until|however|but\s+when|yet|within\s+\d+|twenty-four\s+hours|three\s+days|covering)\b",
            nxt_head,
            flags=re.I,
        ):
            bonus += 0.45
            signals.append("next_chapter_pivot")

        clean_end = not cls.is_mid_sentence_break(txt) if txt else False
        score = round(2.2 + (0.25 if clean_end else 0.0) + min(4.2, bonus), 3)
        return score, len(signals) > 0, signals

    @classmethod
    def audit_midroll_cadence_and_bridges(
        cls,
        blueprint: DirectorBlueprint,
        enforce_feature_length: bool = True,
    ) -> Dict[str, Any]:
        """
        Audits pre-midroll open-loop bridges, `>= 90s` first-slot rule, `125s–165s` target cadence,
        and `+/- 45s` baked-in sponsor exclusion windows.
        """
        words_per_sec = cls.WORDS_PER_MINUTE / 60.0
        chapter_windows: List[Dict[str, Any]] = []
        cum_sec = 0.0

        for ch in blueprint.chapters:
            ch_text = " ".join(ch.spoken_narration_paragraphs).strip()
            spoken_sec = len(ch_text.split()) / words_per_sec
            sb_sec = sum(max(0.0, float(s.end_sec) - float(s.start_sec)) + 0.40 for s in ch.soundbite_splices)
            dur_sec = max(3.0, spoken_sec + sb_sec + (0.65 if ch.midroll_hinge_after_chapter else 0.50))
            start_s = round(cum_sec, 2)
            end_s = round(cum_sec + dur_sec, 2)
            chapter_windows.append(
                {
                    "chapter_index": ch.chapter_index,
                    "start_sec": start_s,
                    "end_sec": end_s,
                    "duration_sec": round(dur_sec, 2),
                    "is_sponsor_slot": bool(ch.is_sponsor_slot),
                    "midroll_hinge": bool(ch.midroll_hinge_after_chapter),
                    "open_loop_question": ch.midroll_open_loop_question,
                    "text": ch_text,
                }
            )
            cum_sec += dur_sec

        total_sec = round(cum_sec, 2)
        sponsor_exclusions = [
            (
                round(max(0.0, w["start_sec"] - cls.SPONSOR_EXCLUSION_SEC), 2),
                round(w["end_sec"] + cls.SPONSOR_EXCLUSION_SEC, 2),
            )
            for w in chapter_windows
            if w["is_sponsor_slot"]
        ]

        blocking_violations: List[str] = []
        cadence_advisories: List[str] = []
        hinge_slots: List[Dict[str, Any]] = []
        last_slot_sec: Optional[float] = None
        open_loop_hits = 0

        for idx, w in enumerate(chapter_windows):
            if not w["midroll_hinge"]:
                continue
            ch_idx = w["chapter_index"]
            slot_sec = w["end_sec"]
            nxt_txt = chapter_windows[idx + 1]["text"] if (idx + 1) < len(chapter_windows) else ""
            sc, has_ol, sigs = cls.score_open_loop_bridge(w["text"], w["open_loop_question"], nxt_txt)
            if has_ol:
                open_loop_hits += 1

            in_sp_excl = w["is_sponsor_slot"] or any(r0 <= slot_sec <= r1 for r0, r1 in sponsor_exclusions)
            if in_sp_excl:
                blocking_violations.append(
                    f"CH {ch_idx:02d} mid-roll hinge at {slot_sec:.1f}s violates +/-{cls.SPONSOR_EXCLUSION_SEC:.0f}s sponsor exclusion window."
                )

            if enforce_feature_length and slot_sec < cls.FIRST_MIDROLL_MIN_SEC:
                blocking_violations.append(
                    f"CH {ch_idx:02d} first mid-roll hinge at {slot_sec:.1f}s precedes {cls.FIRST_MIDROLL_MIN_SEC:.0f}s minimum opening hold."
                )

            if cls.is_mid_sentence_break(w["text"]):
                blocking_violations.append(
                    f"CH {ch_idx:02d} mid-roll break lacks clean terminal punctuation."
                )
            elif enforce_feature_length and not has_ol:
                blocking_violations.append(
                    f"CH {ch_idx:02d} mid-roll hinge lacks an open-loop tension bridge ('?', pivot, or unresolved filing hook)."
                )

            gap_sec = round(slot_sec - last_slot_sec, 2) if last_slot_sec is not None else slot_sec
            if last_slot_sec is not None:
                if gap_sec < cls.MIDROLL_CADENCE_MIN_SEC:
                    cadence_advisories.append(
                        f"CH {ch_idx:02d} mid-roll spacing ({gap_sec:.1f}s) tighter than {cls.MIDROLL_CADENCE_MIN_SEC:.0f}s-{cls.MIDROLL_CADENCE_MAX_SEC:.0f}s target cadence."
                    )
                elif gap_sec > cls.MIDROLL_CADENCE_MAX_SEC:
                    cadence_advisories.append(
                        f"CH {ch_idx:02d} chapter-hinge gap ({gap_sec:.1f}s) exceeds {cls.MIDROLL_CADENCE_MAX_SEC:.0f}s; intra-chapter clause slot recommended for 125s-165s cadence."
                    )
            last_slot_sec = slot_sec
            hinge_slots.append(
                {
                    "chapter_index": ch_idx,
                    "timestamp_sec": slot_sec,
                    "gap_from_prev_sec": gap_sec,
                    "bridge_score": sc,
                    "has_open_loop": has_ol,
                    "signals": sigs,
                }
            )

        recommended_cadence_slots: List[float] = []
        if total_sec >= cls.MIN_MIDROLL_ELIGIBLE_SEC:
            probe_t = max(cls.FIRST_MIDROLL_MIN_SEC, 135.0)
            while probe_t <= (total_sec - 35.0):
                if not any(r0 <= probe_t <= r1 for r0, r1 in sponsor_exclusions):
                    recommended_cadence_slots.append(round(probe_t, 1))
                    probe_t += 145.0
                else:
                    probe_t += 25.0

        ratio = round(open_loop_hits / max(1, len(hinge_slots)), 3) if hinge_slots else 1.0
        return {
            "midroll_eligible_8min": total_sec >= cls.MIN_MIDROLL_ELIGIBLE_SEC,
            "estimated_total_sec": total_sec,
            "first_slot_min_sec": cls.FIRST_MIDROLL_MIN_SEC,
            "target_cadence_sec": [cls.MIDROLL_CADENCE_MIN_SEC, cls.MIDROLL_CADENCE_MAX_SEC],
            "sponsor_exclusion_sec": cls.SPONSOR_EXCLUSION_SEC,
            "sponsor_exclusion_windows": sponsor_exclusions,
            "hinge_slots": hinge_slots,
            "recommended_125_165s_slots_sec": recommended_cadence_slots,
            "open_loop_bridge_ratio": ratio,
            "blocking_violations": blocking_violations,
            "cadence_advisories": cadence_advisories,
        }

    @classmethod
    def audit_and_heal_blueprint(
        cls,
        blueprint: DirectorBlueprint,
        vault: Optional[EvidenceVault] = None,
        min_words: int = 2500,
        max_words: int = 3650,
        channel_id: str = "power_in_question",
        enforce_feature_length: bool = True,
    ) -> ScriptAuditReport:
        auto_fixes: List[str] = []
        errors: List[str] = []
        evidence_gaps: List[str] = []

        valid_fact_ids = {f.fact_id for f in vault.facts} | {c.pair_id for c in vault.contradictions} if vault else set()

        total_words = 0
        all_sentences: List[str] = []
        cpm_hits = 0
        midroll_count = 0
        soundbite_count = 0
        cta_count = 0

        num_ch = len(blueprint.chapters)
        if enforce_feature_length and channel_id == "power_in_question" and num_ch < 8:
            errors.append(f"16-22m feature requires >= 8 chapters; found {num_ch}.")

        for idx, ch in enumerate(blueprint.chapters):
            is_first = idx == 0
            is_last = idx == (num_ch - 1)
            new_paras: List[str] = []

            for p in ch.spoken_narration_paragraphs:
                cleaned_p, p_fixes = cls.auto_clean_narration_for_fish_tts(
                    p, is_cold_open=is_first, is_final_chapter=is_last
                )
                for fx in p_fixes:
                    auto_fixes.append(f"CH {ch.chapter_index:02d}: {fx}")
                if cleaned_p:
                    new_paras.append(cleaned_p)

            ch.spoken_narration_paragraphs = new_paras
            ch_text = " ".join(new_paras)
            ch_words = ch_text.split()
            ch_wc = len(ch_words)
            total_words += ch_wc

            min_ch_words = 75 if enforce_feature_length else 20
            if ch_wc < min_ch_words:
                errors.append(
                    f"CH {ch.chapter_index:02d} has only {ch_wc} spoken words (<{min_ch_words} minimum)."
                )

            if "http://" in ch_text or "https://" in ch_text:
                errors.append(f"CH {ch.chapter_index:02d} contains raw URL inside spoken narration.")

            sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", ch_text) if s.strip()]
            all_sentences.extend(sents)

            tokens_lower = [re.sub(r"[^a-z0-9\-]", "", w.lower()) for w in ch_words]
            cpm_hits += sum(1 for t in tokens_lower if t in HIGH_CPM_INSTITUTIONAL_TERMS)

            if vault is not None:
                if not ch.cited_fact_ids and not ch.is_sponsor_slot:
                    gap = f"CH {ch.chapter_index:02d} cites zero fact_ids from EvidenceVault."
                    evidence_gaps.append(gap)
                    errors.append(gap)
                for fid in ch.cited_fact_ids:
                    if fid not in valid_fact_ids:
                        gap = f"CH {ch.chapter_index:02d} cites unverified fact_id '{fid}' (evidence gap)."
                        evidence_gaps.append(gap)
                        errors.append(gap)

            if not ch.visual_beats:
                errors.append(f"CH {ch.chapter_index:02d} is missing visual_beats for PICTURE / B-ROLL.")

            if ch.midroll_hinge_after_chapter:
                midroll_count += 1

            soundbite_count += len(ch.soundbite_splices)
            if ch.organic_cta_included:
                cta_count += 1

        cold_open_eval = cls.score_cold_open_proof_first(blueprint.chapters[0] if blueprint.chapters else None)
        if enforce_feature_length and not cold_open_eval["proof_ready"]:
            errors.append(
                f"Cold Open 0:00-0:35 proof-first score ({cold_open_eval['score']}/10.0) lacks concrete receipt/hook grounding."
            )

        ad_audit = cls.audit_green_icon_ad_suitability(blueprint)
        errors.extend(ad_audit["hard_blocks"])

        midroll_audit = cls.audit_midroll_cadence_and_bridges(
            blueprint, enforce_feature_length=enforce_feature_length
        )
        errors.extend(midroll_audit["blocking_violations"])

        est_min = round(total_words / cls.WORDS_PER_MINUTE, 2)
        if enforce_feature_length and (total_words < min_words or total_words > max_words):
            errors.append(
                f"Total spoken word count ({total_words} words / ~{est_min:.1f} min) outside target ({min_words}-{max_words} words)."
            )

        # NOTE: We intentionally DO NOT fail scripts on `cpm_hits < 18` or hard-coded CTA counts.
        # Non-financial political, civic, and gaming topics must never be distorted into financial-scandal vocabulary.
        avg_sent_len = round(total_words / max(1, len(all_sentences)), 1)
        if avg_sent_len > 28.0:
            errors.append(
                f"Average sentence length ({avg_sent_len} words) exceeds spoken clarity ceiling (<=28.0 words)."
            )

        return ScriptAuditReport(
            passed=len(errors) == 0,
            total_spoken_words=total_words,
            estimated_runtime_minutes=est_min,
            chapter_count=num_ch,
            midroll_hinge_count=midroll_count,
            soundbite_count=soundbite_count,
            organic_cta_count=cta_count,
            high_cpm_term_hits=cpm_hits,
            avg_words_per_sentence=avg_sent_len,
            channel_id=channel_id,
            evidence_gaps=evidence_gaps,
            auto_fixes_applied=auto_fixes,
            blocking_errors=errors,
            green_icon_ready=bool(ad_audit["green_icon_ready"]),
            verbatim_quotes_protected=int(ad_audit["verbatim_quotes_protected"]),
            ad_suitability_warnings=list(ad_audit["first_60s_warnings"]),
            cold_open_proof_score=float(cold_open_eval["score"]),
            cold_open_proof_signals=list(cold_open_eval["signals"]),
            midroll_open_loop_ratio=float(midroll_audit["open_loop_bridge_ratio"]),
            midroll_audit=midroll_audit,
        )
