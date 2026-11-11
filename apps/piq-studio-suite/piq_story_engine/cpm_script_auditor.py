"""
Channel-Aware Editorial & Narration Table-Read Auditor (`piq_story_engine/cpm_script_auditor.py`)

Upgrades:
1. Source Grounding: Every `cited_fact_id` in `DirectorBlueprint` must exist in `EvidenceVault`.
2. Verbatim Quote Protection: Direct quotes inside `"..."` or `“...”` are strictly preserved verbatim
   and never altered by currency expansion or ad-safety word-substitution regexes.
3. Editorial Integrity (`Power In Question` & `6ixInsider`):
   - Never forces non-financial subjects into financial-scandal CPM jargon (`high_cpm_term_hits` is
     recorded strictly as an informational metric, never a blocking failure).
   - Supports channel-aware auditing (`power_in_question` vs `six_insider`) and optional short-form
     or single-scene validation (`enforce_feature_length=False`).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import List, Optional

from .schemas import DirectorBlueprint, EvidenceVault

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
    re.compile(r"^\s*(hey guys|welcome back to power in question|welcome back to 6ixinsider|welcome back|in today's video)[,!.\s]*", re.I),
]

OUTRO_SIGNPOST_PATTERNS = [
    re.compile(r"\b(in conclusion|to wrap things up|to summarize everything|thanks for watching|don't forget to like and subscribe)[,!.\s]*", re.I),
]

QUOTE_SPAN_RE = re.compile(r'(".*?"|“.*?”)', re.S)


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

    def to_dict(self) -> dict:
        return asdict(self)


def _transform_outside_quotes(text: str, fn) -> str:
    """Applies text transformations strictly outside verbatim quotation marks."""
    parts = QUOTE_SPAN_RE.split(text)
    out: List[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside verbatim quotation marks — never alter quote wording!
            out.append(part)
        else:
            out.append(fn(part))
    return "".join(out)


class CPMScriptAuditor:
    """Audits and cleans a DirectorBlueprint while protecting verbatim quotes and editorial neutrality."""

    WORDS_PER_MINUTE = 155.0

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
            cleaned = no_brackets

        if is_cold_open:
            for rx in INTRO_FLUFF_PATTERNS:
                if rx.search(cleaned) and not cleaned.startswith(('"', "“")):
                    cleaned = rx.sub("", cleaned).strip()
                    if cleaned:
                        cleaned = cleaned[0].upper() + cleaned[1:]
                    fixes.append("Removed throat-clearing intro phrase in Cold Open.")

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
                if not ch.cited_fact_ids:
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
                if not ch.spoken_narration_paragraphs or not ch.spoken_narration_paragraphs[-1].endswith(("?", ".", "!")):
                    errors.append(f"CH {ch.chapter_index:02d} mid-roll break lacks clean terminal punctuation.")

            soundbite_count += len(ch.soundbite_splices)
            if ch.organic_cta_included:
                cta_count += 1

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
        )
