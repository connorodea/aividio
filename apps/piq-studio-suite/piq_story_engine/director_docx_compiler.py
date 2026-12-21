"""
`studio_core` v2.2.0 & `piq_engine`-Compatible `.docx` + Multi-Beat `DirectorBlueprint` Compiler
(`piq_story_engine/director_docx_compiler.py`)

Guarantees:
1. 100% deterministic `.docx` parser compatibility (`parse_docx_unified` / `parse_docx_chapters`):
   - Every chapter begins with `Chapter XX: <Title>` (starts `collecting_narration = True`).
   - Pure spoken narrator dialogue follows immediately — ZERO stage directions, ZERO brackets,
     ZERO URLs, ZERO soundbite tags so Fish Audio speaks ONLY the director's narration.
   - A literal `PICTURE / B-ROLL:` header halts `collecting_narration = False`.
2. Multi-Beat `DirectorBlueprint` v2.2.0 Enrichment (`compile_blueprint_to_episode_spec` ready):
   - Channel-aware `epistemic_status`: `CONFIRMED` / `RUMOR` / `INFERENCE` for `six_insider`,
     `DOCUMENTED_FACT` for `power_in_question`.
   - 11-component `studio_core` design-system mapping + spoken-word `trigger_terms` per beat
     for `faster-whisper` forced-alignment overlay sync.
   - Native `sponsor_disclosure_card` + `-4.0 dB` extra music ducking (`80ms` ramp) + `+/-45s`
     mid-roll exclusion metadata on sponsor chapters.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from docx import Document
from docx.shared import Inches, Pt, RGBColor

from .schemas import BeatVisualDirective, ChapterBlueprint, DirectorBlueprint, SoundbiteSplice, SponsorSlotSpec

STUDIO_CORE_11_COMPONENTS = (
    "lower_third_source_badge",
    "quotation_card",
    "document_highlight",
    "timeline_sequence",
    "comparison_matrix",
    "map_location_callout",
    "numerical_chart",
    "chapter_end_card",
    "gaming_screenshot_annotation",
    "gaming_zoom_loupe",
    "sponsor_disclosure_card",
)

LEGACY_V3_TO_11_COMPONENT: Dict[str, str] = {
    "sponsor_lower_third": "sponsor_disclosure_card",
    "sponsor_disclosure_card": "sponsor_disclosure_card",
    "split_screen_5050": "comparison_matrix",
    "pip_dossier_stamp": "document_highlight",
    "filing_excerpt": "document_highlight",
    "evidence_callout": "document_highlight",
    "document_callout": "document_highlight",
    "verbatim_quote": "quotation_card",
    "quote_card": "quotation_card",
    "timeline_strip": "timeline_sequence",
    "chronology_bar": "timeline_sequence",
    "bar_chart": "numerical_chart",
    "metric_chart": "numerical_chart",
    "ledger_chart": "numerical_chart",
    "geo_callout": "map_location_callout",
    "map_pin": "map_location_callout",
    "end_screen_funnel": "chapter_end_card",
    "end_card": "chapter_end_card",
    "hud_callout": "gaming_screenshot_annotation",
    "zoom_loupe": "gaming_zoom_loupe",
    "source_lower_third": "lower_third_source_badge",
}

TRIGGER_STOPWORDS = frozenset(
    [
        "about", "after", "again", "against", "almost", "along", "already", "also", "although",
        "always", "among", "another", "around", "because", "before", "behind", "being", "below",
        "between", "beyond", "both", "could", "despite", "during", "either", "enough", "every",
        "first", "following", "found", "from", "further", "given", "having", "however", "inside",
        "instead", "into", "itself", "later", "least", "listen", "meanwhile", "might", "never",
        "other", "often", "opened", "picture", "quite", "rather", "right", "second", "several",
        "should", "shown", "since", "single", "still", "their", "there", "these", "thing", "think",
        "those", "three", "through", "today", "total", "under", "until", "using", "where", "which",
        "while", "within", "without", "would",
    ]
)

SIX_INSIDER_RUMOR_RE = re.compile(
    r"\b(rumou?r(?:ed|s)?|leak(?:ed|s)?|alleged(?:ly)?|unverified|anonymous\s+tip|unconfirmed|insider\s+claim)\b",
    re.I,
)
SIX_INSIDER_INFERENCE_RE = re.compile(
    r"\b(infer(?:ence|red)?|suggest(?:s|ing)?|likely|projection|estimat(?:e|ed|ing)|extrapolat(?:e|ed|ing)|speculat(?:e|ive|ion)|implies)\b",
    re.I,
)
SIX_INSIDER_CHANNEL_HINT_RE = re.compile(
    r"\b(6ixinsider|six_insider|gta\s*vi|gta\s*6|leonida|rockstar\s+games|vice\s+city)\b",
    re.I,
)


def infer_blueprint_channel_id(blueprint: DirectorBlueprint, explicit_channel_id: Optional[str] = None) -> str:
    if explicit_channel_id in ("power_in_question", "six_insider"):
        return explicit_channel_id
    attr_ch = getattr(blueprint, "channel_id", "")
    if attr_ch in ("power_in_question", "six_insider"):
        return str(attr_ch)
    probe = f"{blueprint.episode_slug} {' '.join(blueprint.working_titles)} {blueprint.high_cpm_thesis}"
    if SIX_INSIDER_CHANNEL_HINT_RE.search(probe):
        return "six_insider"
    return "power_in_question"


def resolve_epistemic_status(
    text_probe: str,
    channel_id: str = "power_in_question",
    explicit_status: str = "",
) -> str:
    clean_exp = str(explicit_status or "").strip().upper()
    if channel_id == "six_insider":
        if clean_exp in ("CONFIRMED", "RUMOR", "INFERENCE"):
            return clean_exp
        if SIX_INSIDER_RUMOR_RE.search(text_probe):
            return "RUMOR"
        if SIX_INSIDER_INFERENCE_RE.search(text_probe):
            return "INFERENCE"
        return "CONFIRMED"
    return clean_exp if clean_exp == "DOCUMENTED_FACT" else "DOCUMENTED_FACT"


def resolve_11_component_type(
    v3_template: str,
    *,
    channel_id: str = "power_in_question",
    is_sponsor_slot: bool = False,
    beat_index: int = 1,
    is_final_episode_beat: bool = False,
    has_copy: bool = False,
    broll_description: str = "",
) -> str:
    raw = str(v3_template or "").strip()
    if is_sponsor_slot and beat_index == 1:
        return "sponsor_disclosure_card"
    if raw in STUDIO_CORE_11_COMPONENTS:
        return raw
    if raw in LEGACY_V3_TO_11_COMPONENT:
        mapped = LEGACY_V3_TO_11_COMPONENT[raw]
        if channel_id == "six_insider" and mapped == "document_highlight":
            if "zoom" in broll_description.lower() or "loupe" in broll_description.lower():
                return "gaming_zoom_loupe"
            return "gaming_screenshot_annotation"
        return mapped
    if is_final_episode_beat:
        return "chapter_end_card"
    if is_sponsor_slot:
        return "sponsor_disclosure_card" if has_copy else "lower_third_source_badge"
    if channel_id == "six_insider" and has_copy:
        return "gaming_screenshot_annotation"
    if beat_index == 1 or has_copy:
        return "lower_third_source_badge"
    return "document_highlight" if "exhibit" in broll_description.lower() else "lower_third_source_badge"


def slice_narration_across_beats(narration: str, beat_durations: Sequence[float]) -> List[str]:
    words = narration.split()
    n_beats = max(1, len(beat_durations))
    if not words:
        return [""] * n_beats
    if n_beats == 1:
        return [narration]
    tot_dur = sum(max(0.5, float(d)) for d in beat_durations) or float(n_beats)
    slices: List[str] = []
    cursor = 0
    acc_dur = 0.0
    for idx, dur in enumerate(beat_durations):
        acc_dur += max(0.5, float(dur))
        if idx == n_beats - 1:
            end_w = len(words)
        else:
            end_w = max(cursor + 1, min(len(words), int(round((acc_dur / tot_dur) * len(words)))))
        slices.append(" ".join(words[cursor:end_w]))
        cursor = end_w
    return slices


def extract_beat_trigger_terms(
    narration_slice: str,
    fallback_text: str = "",
    preferred_hints: Optional[Sequence[str]] = None,
    max_terms: int = 3,
) -> List[str]:
    """
    Extracts 2-4 spoken anchor words from `narration_slice` so `studio_core`'s `faster-whisper`
    `find_spoken_trigger_sec` aligns 11-component overlays to exact spoken timestamps.
    """
    raw_tokens = [
        re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9\-]+$", "", w)
        for w in (narration_slice or fallback_text).split()
    ]
    raw_tokens = [t for t in raw_tokens if len(t) >= 4]
    slice_lower_map = {t.lower(): t.lower() for t in raw_tokens}

    chosen: List[str] = []
    for hint in preferred_hints or ():
        for hw in str(hint).split():
            clean_h = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9\-]+$", "", hw).lower()
            if len(clean_h) >= 3 and clean_h in slice_lower_map and clean_h not in chosen:
                chosen.append(clean_h)
                if len(chosen) >= max_terms:
                    return chosen

    scored: List[tuple[int, int, str]] = []
    for pos, tok in enumerate(raw_tokens):
        low = tok.lower()
        if low in TRIGGER_STOPWORDS or low in chosen:
            continue
        bonus = 0
        if any(ch.isdigit() for ch in tok):
            bonus += 4
        if tok[0].isupper() and pos > 0:
            bonus += 3
        if len(low) >= 7:
            bonus += 2
        scored.append((-bonus, pos, low))

    for _, _, low in sorted(scored):
        if low not in chosen:
            chosen.append(low)
            if len(chosen) >= max_terms:
                break

    if not chosen and raw_tokens:
        chosen.append(raw_tokens[0].lower())
    return chosen[:max_terms]


def verify_docx_with_piq_parser(docx_path: Path) -> List[dict]:
    """Delegates to unified studio_core parser + enforces stage-cue leakage assertions."""
    from studio_core.schemas import parse_docx_unified
    parsed = parse_docx_unified(docx_path)
    for c in parsed:
        full_text = c["narration"]
        for forbidden in (
            "[B-ROLL",
            "[SOUNDBITE",
            "[ARCHIVAL_SOUNDBITE",
            "[V3_",
            "[MIDROLL_HINGE",
            "[SPONSOR_SLOT",
            "[SPONSOR_DUCKING",
            "http://",
            "https://",
        ):
            if forbidden.lower() in full_text.lower():
                raise RuntimeError(f"CRITICAL LEAKAGE in CH {c['chapter_index']}: '{forbidden}' leaked into narration!")
    return parsed


class DirectorDocxCompiler:
    """Compiles a verified DirectorBlueprint into `<slug>.docx` + enriched v2.2.0 `director_blueprint.json`."""

    @classmethod
    def serialize_blueprint_v2(
        cls,
        blueprint: DirectorBlueprint,
        channel_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Produces a multi-beat `studio_core` v2.2.0 `DirectorBlueprint` JSON dict with:
        - `epistemic_status` (`CONFIRMED`/`RUMOR`/`INFERENCE` on `six_insider`; `DOCUMENTED_FACT` on `power_in_question`),
        - 11-component `component_type` & spoken `trigger_terms` on every beat,
        - Native `sponsor_disclosure_card` + `-4.0 dB` extra music ducking + `+/-45s` exclusion metadata.
        """
        resolved_channel = infer_blueprint_channel_id(blueprint, explicit_channel_id=channel_id)
        ordered_chs = sorted(blueprint.chapters, key=lambda x: x.chapter_index)
        out_chapters: List[Dict[str, Any]] = []

        for ch_pos, ch in enumerate(ordered_chs):
            is_last_ch = ch_pos == (len(ordered_chs) - 1)
            nar_text = " ".join(ch.spoken_narration_paragraphs).strip()
            ch_ep = resolve_epistemic_status(
                f"{ch.chapter_title} {nar_text}",
                channel_id=resolved_channel,
                explicit_status=getattr(ch, "epistemic_status", ""),
            )
            setattr(ch, "epistemic_status", ch_ep)

            beats_in = list(ch.visual_beats or [])
            beat_durs = [max(2.0, float(b.est_duration_sec)) for b in beats_in] or [4.5]
            nar_slices = slice_narration_across_beats(nar_text, beat_durs)

            is_sp = bool(ch.is_sponsor_slot)
            duck_db = -4.0 if is_sp else float(getattr(ch, "extra_music_ducking_db", 0.0) or 0.0)
            excl_sec = 45.0 if is_sp else 0.0
            setattr(ch, "extra_music_ducking_db", duck_db)
            setattr(ch, "midroll_exclusion_buffer_sec", excl_sec)

            out_beats: List[Dict[str, Any]] = []
            for b_idx, beat in enumerate(beats_in):
                is_final_ep_beat = is_last_ch and (b_idx == len(beats_in) - 1) and (len(ordered_chs) > 1 or len(beats_in) > 1)
                raw_copy: Dict[str, Any] = dict(beat.v3_copy or {})
                beat_ep = resolve_epistemic_status(
                    f"{beat.broll_description} {json.dumps(raw_copy, ensure_ascii=False)} {nar_slices[b_idx]}",
                    channel_id=resolved_channel,
                    explicit_status=str(getattr(beat, "epistemic_status", "") or raw_copy.get("epistemic_status", "")),
                )
                comp_type = resolve_11_component_type(
                    getattr(beat, "component_type", "") or beat.v3_template,
                    channel_id=resolved_channel,
                    is_sponsor_slot=is_sp,
                    beat_index=beat.beat_index,
                    is_final_episode_beat=is_final_ep_beat,
                    has_copy=bool(raw_copy),
                    broll_description=beat.broll_description,
                )

                existing_triggers = list(getattr(beat, "trigger_terms", None) or [])
                hints: List[str] = []
                if is_sp and ch.sponsor_brand:
                    hints.append(ch.sponsor_brand)
                hints.extend(str(v) for v in raw_copy.values() if isinstance(v, str))
                triggers = existing_triggers or extract_beat_trigger_terms(
                    nar_slices[b_idx] if b_idx < len(nar_slices) else nar_text,
                    fallback_text=nar_text,
                    preferred_hints=hints,
                )

                enriched_copy: Dict[str, Any] = dict(raw_copy)
                enriched_copy.setdefault("epistemic_status", beat_ep)
                if is_sp and comp_type == "sponsor_disclosure_card":
                    clean_cta = (ch.sponsor_offer_url or str(enriched_copy.get("offer_url", ""))).replace("https://", "").replace("http://", "")
                    promo_c = str(
                        enriched_copy.get("promo_code")
                        or (blueprint.sponsor_slot.promo_code if blueprint.sponsor_slot else "PIQ")
                    )
                    enriched_copy.setdefault("sponsor_name", ch.sponsor_brand or "Sponsored Partner")
                    enriched_copy.setdefault(
                        "offer_headline",
                        str(enriched_copy.get("headline") or (blueprint.sponsor_slot.offer_headline if blueprint.sponsor_slot else ch.chapter_title)),
                    )
                    enriched_copy.setdefault("cta_url", clean_cta)
                    enriched_copy.setdefault("promo_code", promo_c)
                    enriched_copy.setdefault("disclosure_badge", "SPONSORED PARTNER")
                    enriched_copy["extra_music_ducking_db"] = "-4.0"
                    enriched_copy["ducking_ramp_ms"] = "80"
                    enriched_copy["midroll_exclusion_buffer_sec"] = "45.0"

                beat.v3_copy = {k: str(v) if not isinstance(v, str) else v for k, v in enriched_copy.items()}
                setattr(beat, "component_type", comp_type)
                setattr(beat, "epistemic_status", beat_ep)
                setattr(beat, "trigger_terms", triggers)

                beat_dict = asdict(beat)
                beat_dict["component_type"] = comp_type
                beat_dict["epistemic_status"] = beat_ep
                beat_dict["trigger_terms"] = triggers
                beat_dict["payload"] = dict(beat.v3_copy)
                if is_sp:
                    beat_dict["extra_music_ducking_db"] = -4.0
                out_beats.append(beat_dict)

            ch_dict = {
                "chapter_index": ch.chapter_index,
                "act_number": ch.act_number,
                "chapter_title": ch.chapter_title,
                "epistemic_status": ch_ep,
                "spoken_narration_paragraphs": list(ch.spoken_narration_paragraphs),
                "cited_fact_ids": list(ch.cited_fact_ids),
                "visual_beats": out_beats,
                "soundbite_splices": [asdict(s) for s in ch.soundbite_splices],
                "midroll_hinge_after_chapter": ch.midroll_hinge_after_chapter,
                "midroll_open_loop_question": ch.midroll_open_loop_question,
                "organic_cta_included": ch.organic_cta_included,
                "is_sponsor_slot": is_sp,
                "sponsor_brand": ch.sponsor_brand,
                "sponsor_offer_url": ch.sponsor_offer_url,
                "extra_music_ducking_db": duck_db,
                "midroll_exclusion_buffer_sec": excl_sec,
            }
            out_chapters.append(ch_dict)

        sp_dict = None
        if blueprint.sponsor_slot is not None:
            sp_dict = asdict(blueprint.sponsor_slot)
            sp_dict["component_type"] = "sponsor_disclosure_card"
            sp_dict["extra_music_ducking_db"] = -4.0
            sp_dict["ducking_ramp_ms"] = 80
            sp_dict["midroll_exclusion_buffer_sec"] = 45.0

        return {
            "schema_version": "2.2.0",
            "channel_id": resolved_channel,
            "episode_slug": blueprint.episode_slug,
            "working_titles": list(blueprint.working_titles),
            "high_cpm_thesis": blueprint.high_cpm_thesis,
            "target_runtime_minutes": blueprint.target_runtime_minutes,
            "chapters": out_chapters,
            "sponsor_slot": sp_dict,
            "next_investigation_tease": blueprint.next_investigation_tease,
        }

    @classmethod
    def compile_to_docx(
        cls,
        blueprint: DirectorBlueprint,
        out_docx: Path,
        sidecar_blueprint_json: Path | None = None,
        channel_id: Optional[str] = None,
    ) -> dict:
        out_docx.parent.mkdir(parents=True, exist_ok=True)
        enriched = cls.serialize_blueprint_v2(blueprint, channel_id=channel_id)
        resolved_channel = enriched["channel_id"]

        doc = Document()
        for section in doc.sections:
            section.top_margin = Inches(0.85)
            section.bottom_margin = Inches(0.85)
            section.left_margin = Inches(0.95)
            section.right_margin = Inches(0.95)

        normal_style = doc.styles["Normal"]
        normal_style.font.name = "Georgia"
        normal_style.font.size = Pt(11)
        normal_style.font.color.rgb = RGBColor(0x17, 0x17, 0x17)

        banner_prefix = "6IXINSIDER" if resolved_channel == "six_insider" else "POWER IN QUESTION"
        hdr = doc.add_paragraph()
        r_hdr = hdr.add_run(f"{banner_prefix} // PRODUCTION SCREENPLAY: {blueprint.episode_slug.upper()}")
        r_hdr.bold = True
        r_hdr.font.size = Pt(14)
        r_hdr.font.color.rgb = RGBColor(0xB8, 0x4A, 0x27)

        sub = doc.add_paragraph()
        r_sub = sub.add_run(
            f"Channel: {resolved_channel} | High-CPM Thesis: {blueprint.high_cpm_thesis} | "
            f"Target Runtime: {blueprint.target_runtime_minutes:.1f} min"
        )
        r_sub.italic = True
        r_sub.font.size = Pt(10.5)

        for ch_dict in enriched["chapters"]:
            clean_title = re.sub(r"^(chapter|scene)\s*\d+\s*[:/\-–]\s*", "", ch_dict["chapter_title"], flags=re.I).strip()
            p_ch = doc.add_paragraph()
            r_ch = p_ch.add_run(f"Chapter {ch_dict['chapter_index']:02d}: {clean_title}")
            r_ch.bold = True
            r_ch.font.size = Pt(13)
            r_ch.font.color.rgb = RGBColor(0x17, 0x17, 0x17)

            for para_txt in ch_dict["spoken_narration_paragraphs"]:
                p_nar = doc.add_paragraph(para_txt.strip())
                p_nar.paragraph_format.space_after = Pt(6)

            p_boundary = doc.add_paragraph()
            r_bnd = p_boundary.add_run("PICTURE / B-ROLL:")
            r_bnd.bold = True
            r_bnd.font.size = Pt(10.5)
            r_bnd.font.color.rgb = RGBColor(0xD9, 0x9B, 0x38)

            if ch_dict["is_sponsor_slot"]:
                p_sp = doc.add_paragraph(
                    f"[SPONSOR_SLOT] [SPONSOR_DUCKING=-4.0dB | RAMP=80ms | MIDROLL_EXCLUSION=+/-45.0s | "
                    f"COMPONENT=sponsor_disclosure_card | EPISTEMIC={ch_dict['epistemic_status']}] "
                    f"brand={ch_dict['sponsor_brand']} | url={ch_dict['sponsor_offer_url']}"
                )
                p_sp.runs[0].font.size = Pt(10)

            if ch_dict["midroll_hinge_after_chapter"]:
                p_mr = doc.add_paragraph(
                    f"[MIDROLL_HINGE] End-of-chapter YouTube Mid-Roll Ad Slot | Open Loop: {ch_dict['midroll_open_loop_question']}"
                )
                p_mr.runs[0].font.size = Pt(10)

            for sb in ch_dict["soundbite_splices"]:
                p_sb = doc.add_paragraph(
                    f"[ARCHIVAL_SOUNDBITE] id={sb['bite_id']} | after_sentence={sb['after_sentence_index']} | "
                    f"speaker={sb['speaker_label']} | url={sb['source_url']} | window={sb['start_sec']:.2f}s-{sb['end_sec']:.2f}s | "
                    f"stamp={sb['v3_stamp']} | quote=\"{sb['verbatim_quote']}\""
                )
                p_sb.runs[0].font.size = Pt(10)

            for beat in ch_dict["visual_beats"]:
                src_tag = (
                    f" | src={beat['source_video_url']} ({beat['source_in_sec']:.1f}s-{beat['source_out_sec']:.1f}s)"
                    if beat.get("source_video_url")
                    else ""
                )
                v3_json = json.dumps(beat.get("v3_copy") or {}, ensure_ascii=False)
                trig_json = json.dumps(beat.get("trigger_terms") or [], ensure_ascii=False)
                p_bt = doc.add_paragraph(
                    f"[BEAT {beat['beat_index']:02d} | {beat['est_duration_sec']:.1f}s | V3={beat['v3_template']} | "
                    f"COMPONENT={beat['component_type']} | EPISTEMIC={beat['epistemic_status']} | TRIGGERS={trig_json}] "
                    f"{beat['broll_description']}{src_tag} | V3_COPY={v3_json}"
                )
                p_bt.runs[0].font.size = Pt(10)

        doc.save(str(out_docx))

        if sidecar_blueprint_json is not None:
            sidecar_blueprint_json.parent.mkdir(parents=True, exist_ok=True)
            sidecar_blueprint_json.write_text(json.dumps(enriched, indent=2, ensure_ascii=False), encoding="utf-8")

        parsed = verify_docx_with_piq_parser(out_docx)
        assert len(parsed) == len(blueprint.chapters), (
            f"Chapter count mismatch in parser check ({len(parsed)} != {len(blueprint.chapters)})"
        )

        return {
            "docx_path": str(out_docx.resolve()),
            "channel_id": resolved_channel,
            "chapters_verified": len(parsed),
            "total_spoken_words": sum(c["word_count"] for c in parsed),
            "epistemic_tiers_emitted": sorted({c["epistemic_status"] for c in enriched["chapters"]}),
            "components_emitted": sorted(
                {b["component_type"] for c in enriched["chapters"] for b in c["visual_beats"]}
            ),
        }


def _install_v2_blueprint_serde() -> None:
    """
    Ensures `DirectorBlueprint.save` and `DirectorBlueprint.load` transparently preserve
    v2.2.0 multi-beat `epistemic_status`, `component_type`, `trigger_terms`, and `-4.0 dB`
    sponsor ducking metadata without breaking `BeatVisualDirective(**b)` deserialization.
    """
    if getattr(DirectorBlueprint, "_v2_serde_installed", False):
        return

    beat_fields = set(BeatVisualDirective.__dataclass_fields__.keys())
    splice_fields = set(SoundbiteSplice.__dataclass_fields__.keys())
    sponsor_fields = set(SponsorSlotSpec.__dataclass_fields__.keys())

    def _save_v2(self: DirectorBlueprint, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = DirectorDocxCompiler.serialize_blueprint_v2(
            self, channel_id=getattr(self, "channel_id", None)
        )
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    @classmethod  # type: ignore[misc]
    def _load_v2(cls_bp, path: Path) -> DirectorBlueprint:
        raw = json.loads(path.read_text(encoding="utf-8"))
        chapters: List[ChapterBlueprint] = []
        for ch in raw.get("chapters", []):
            beats: List[BeatVisualDirective] = []
            for b in ch.get("visual_beats", []):
                clean_b = {k: v for k, v in b.items() if k in beat_fields}
                b_obj = BeatVisualDirective(**clean_b)
                if "component_type" in b:
                    setattr(b_obj, "component_type", b["component_type"])
                if "epistemic_status" in b:
                    setattr(b_obj, "epistemic_status", b["epistemic_status"])
                if "trigger_terms" in b:
                    setattr(b_obj, "trigger_terms", list(b["trigger_terms"] or []))
                beats.append(b_obj)
            splices = [
                SoundbiteSplice(**{k: v for k, v in s.items() if k in splice_fields})
                for s in ch.get("soundbite_splices", [])
            ]
            ch_obj = ChapterBlueprint(
                chapter_index=int(ch["chapter_index"]),
                act_number=int(ch.get("act_number", 1)),
                chapter_title=ch["chapter_title"],
                spoken_narration_paragraphs=list(ch["spoken_narration_paragraphs"]),
                cited_fact_ids=list(ch.get("cited_fact_ids", [])),
                visual_beats=beats,
                soundbite_splices=splices,
                midroll_hinge_after_chapter=bool(ch.get("midroll_hinge_after_chapter", False)),
                midroll_open_loop_question=ch.get("midroll_open_loop_question", ""),
                organic_cta_included=bool(ch.get("organic_cta_included", False)),
                is_sponsor_slot=bool(ch.get("is_sponsor_slot", False)),
                sponsor_brand=str(ch.get("sponsor_brand", "")),
                sponsor_offer_url=str(ch.get("sponsor_offer_url", "")),
            )
            if "epistemic_status" in ch:
                setattr(ch_obj, "epistemic_status", str(ch["epistemic_status"]))
            if "extra_music_ducking_db" in ch:
                setattr(ch_obj, "extra_music_ducking_db", float(ch["extra_music_ducking_db"]))
            chapters.append(ch_obj)

        sp_raw = raw.get("sponsor_slot")
        sp_obj = (
            SponsorSlotSpec(**{k: v for k, v in sp_raw.items() if k in sponsor_fields})
            if isinstance(sp_raw, dict)
            else None
        )
        bp_obj = cls_bp(
            episode_slug=raw["episode_slug"],
            working_titles=list(raw.get("working_titles", [])),
            high_cpm_thesis=raw.get("high_cpm_thesis", ""),
            target_runtime_minutes=float(raw.get("target_runtime_minutes", 18.5)),
            chapters=chapters,
            sponsor_slot=sp_obj,
            next_investigation_tease=str(raw.get("next_investigation_tease", "")),
        )
        if raw.get("channel_id"):
            setattr(bp_obj, "channel_id", str(raw["channel_id"]))
        return bp_obj

    DirectorBlueprint.save = _save_v2  # type: ignore[method-assign]
    DirectorBlueprint.load = _load_v2  # type: ignore[method-assign]
    setattr(DirectorBlueprint, "_v2_serde_installed", True)


_install_v2_blueprint_serde()
