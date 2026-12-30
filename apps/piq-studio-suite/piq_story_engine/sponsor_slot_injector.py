"""
High-CPM Native Sponsor Integration Auto-Slotter (`piq_story_engine/sponsor_slot_injector.py`, `studio_core` v2.2.0)

Upgrades (`studio_core` v2.2.0):
1. Generates a channel-aware 60–90 second (`155–230` spoken words at ~155 WPM) native sponsor read
   chapter bridged organically into `Power In Question` or `6ixInsider` episodes.
2. Emits multi-beat `DirectorBlueprint` directives using the 11-component `sponsor_disclosure_card`
   (`sponsor_name`, `offer_headline`, `cta_url`, `promo_code`), per-beat spoken `trigger_terms`,
   channel `epistemic_status` (`DOCUMENTED_FACT` for `power_in_question`, `CONFIRMED` for `six_insider`),
   `-4.0 dB` extra music ducking (`80ms` cosine ramp), and `+/- 45.0s` YouTube mid-roll exclusion.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from docx import Document
from docx.shared import Pt, RGBColor

from .director_docx_compiler import (
    DirectorDocxCompiler,
    extract_beat_trigger_terms,
    infer_blueprint_channel_id,
    resolve_epistemic_status,
    slice_narration_across_beats,
    verify_docx_with_piq_parser,
)
from .schemas import BeatVisualDirective, ChapterBlueprint, DirectorBlueprint, SponsorSlotSpec


class SponsorSlotAutoSlotter:
    WORDS_PER_SECOND = 155.0 / 60.0  # ~2.58 words/sec
    EXTRA_MUSIC_DUCKING_DB = -4.0
    DUCKING_RAMP_MS = 80
    MIDROLL_EXCLUSION_BUFFER_SEC = 45.0

    @classmethod
    def compose_native_sponsor_narration(
        cls,
        spec: SponsorSlotSpec,
        investigation_context: str = "institutional filings and public disclosures",
        channel_id: str = "power_in_question",
    ) -> List[str]:
        """
        Drafts a 60–90s (~160–225 words) channel-aligned sponsor read free of brackets or raw URLs
        in the spoken dialogue so Fish Audio TTS delivers it seamlessly.
        """
        clamped_sec = max(60.0, min(90.0, float(spec.target_duration_sec)))
        target_words = int(round(clamped_sec * cls.WORDS_PER_SECOND))
        spoken_url = (
            spec.offer_url.replace("https://", "")
            .replace("http://", "")
            .replace("/", " slash ")
            .replace(".", " dot ")
        )
        show_name = "6ixInsider" if channel_id == "six_insider" else "Power in Question"

        if channel_id == "six_insider":
            p1 = (
                f"Breaking down frame-by-frame evidence across {investigation_context} highlights a challenge every "
                f"serious analyst and player runs into constantly: separating verified capture data from recycled "
                f"speculation. That exact commitment to clarity is why this breakdown is supported by {spec.brand_name}."
            )
        else:
            p1 = (
                f"Following the trail across {investigation_context} exposes a structural problem every independent "
                f"researcher and investor confronts daily: the gap between what headlines repeat and what primary "
                f"records actually show. That exact blind spot is why this investigation is supported by {spec.brand_name}."
            )

        points = spec.key_talking_points or [
            f"{spec.brand_name} equips analysts, executives, and everyday readers with transparent data verification across primary sources before market narratives harden",
            "Instead of relying on a single filtered feed, you can compare institutional coverage, audit ownership incentives, and stress-test assumptions in real time",
            f"Whether you are reviewing quarterly balance-sheet risk, tracking regulatory enforcement, or protecting your own digital research footprint, {spec.brand_name} turns fragmented noise into verifiable clarity",
        ]
        p2 = " ".join(pt.rstrip(".") + "." for pt in points)
        p3 = (
            f"Right now, viewers of {show_name} receive {spec.offer_headline} when you visit {spoken_url} "
            f"and enter code {spec.promo_code} at checkout. Tap the direct link in the description below to support "
            f"evidence-driven analysis, and let us return directly to the record."
        )

        paras = [p1, p2, p3]
        cur_words = sum(len(p.split()) for p in paras)
        if cur_words < max(155, target_words - 18):
            bridge_extra = (
                f"In complex inquiries, seeing which details get omitted early makes all the difference, "
                f"and {spec.brand_name} builds that verification habit directly into your daily workflow without slowing you down."
            )
            paras.insert(2, bridge_extra)
        return paras

    @classmethod
    def build_sponsor_chapter_blueprint(
        cls,
        spec: SponsorSlotSpec,
        chapter_index: int,
        cited_fact_ids: Optional[List[str]] = None,
        investigation_context: str = "corporate governance and regulatory filings",
        channel_id: str = "power_in_question",
        epistemic_status: str = "",
    ) -> ChapterBlueprint:
        clamped_sec = max(60.0, min(90.0, float(spec.target_duration_sec)))
        paras = cls.compose_native_sponsor_narration(
            spec,
            investigation_context=investigation_context,
            channel_id=channel_id,
        )
        full_nar = " ".join(paras)
        ep_status = resolve_epistemic_status(full_nar, channel_id=channel_id, explicit_status=epistemic_status)
        clean_cta = spec.offer_url.replace("https://", "").replace("http://", "")

        v3_payload = {
            "disclosure_badge": "SPONSORED PARTNER",
            "sponsor_name": spec.brand_name,
            "offer_headline": spec.offer_headline,
            "headline": spec.offer_headline,
            "cta_url": clean_cta,
            "offer_url": clean_cta,
            "promo_code": spec.promo_code,
            "promo_label": f"CODE: {spec.promo_code}",
            "subtext": f"Use code {spec.promo_code} — disclosed partner briefing",
            "epistemic_status": ep_status,
            "extra_music_ducking_db": f"{cls.EXTRA_MUSIC_DUCKING_DB:.1f}",
            "ducking_ramp_ms": str(cls.DUCKING_RAMP_MS),
            "midroll_exclusion_buffer_sec": f"{cls.MIDROLL_EXCLUSION_BUFFER_SEC:.1f}",
        }

        num_beats = max(12, int(round(clamped_sec / 5.0)))
        beat_dur = round(clamped_sec / float(num_beats), 2)
        beat_durs = [beat_dur] * num_beats
        nar_slices = slice_narration_across_beats(full_nar, beat_durs)

        beats: List[BeatVisualDirective] = []
        for b_i in range(num_beats):
            is_card_beat = b_i in (0, num_beats - 1)
            comp_name = "sponsor_disclosure_card" if is_card_beat else "clean_broll_breather"
            triggers = extract_beat_trigger_terms(
                nar_slices[b_i],
                fallback_text=full_nar,
                preferred_hints=[spec.brand_name, spec.promo_code, spec.offer_headline],
            )
            beat_copy = dict(v3_payload) if is_card_beat else {
                "epistemic_status": ep_status,
                "sponsor_name": spec.brand_name,
                "extra_music_ducking_db": f"{cls.EXTRA_MUSIC_DUCKING_DB:.1f}",
            }
            beat_obj = BeatVisualDirective(
                beat_index=b_i + 1,
                est_duration_sec=beat_dur,
                broll_description=f"[SPONSOR_SLOT] Clean institutional research desk & data terminal visuals for {spec.brand_name}",
                v3_template=comp_name,
                v3_copy=beat_copy,
            )
            setattr(beat_obj, "component_type", "sponsor_disclosure_card" if is_card_beat else "lower_third_source_badge")
            setattr(beat_obj, "epistemic_status", ep_status)
            setattr(beat_obj, "trigger_terms", triggers)
            beats.append(beat_obj)

        ch_obj = ChapterBlueprint(
            chapter_index=chapter_index,
            act_number=2,
            chapter_title=f"Partner Briefing: {spec.brand_name}",
            spoken_narration_paragraphs=paras,
            cited_fact_ids=list(cited_fact_ids or []),
            visual_beats=beats,
            midroll_hinge_after_chapter=False,
            is_sponsor_slot=True,
            sponsor_brand=spec.brand_name,
            sponsor_offer_url=spec.offer_url,
        )
        setattr(ch_obj, "epistemic_status", ep_status)
        setattr(ch_obj, "extra_music_ducking_db", cls.EXTRA_MUSIC_DUCKING_DB)
        setattr(ch_obj, "midroll_exclusion_buffer_sec", cls.MIDROLL_EXCLUSION_BUFFER_SEC)
        return ch_obj

    @classmethod
    def inject_into_blueprint(
        cls,
        blueprint: DirectorBlueprint,
        spec: SponsorSlotSpec,
        channel_id: Optional[str] = None,
    ) -> DirectorBlueprint:
        resolved_channel = infer_blueprint_channel_id(blueprint, explicit_channel_id=channel_id)
        setattr(blueprint, "channel_id", resolved_channel)

        clean_chs = [c for c in blueprint.chapters if not c.is_sponsor_slot]
        insert_pos = max(1, min(len(clean_chs), int(spec.insert_after_chapter)))
        inherited_facts = clean_chs[0].cited_fact_ids[:1] if clean_chs and clean_chs[0].cited_fact_ids else []

        sp_ch = cls.build_sponsor_chapter_blueprint(
            spec=spec,
            chapter_index=insert_pos + 1,
            cited_fact_ids=inherited_facts,
            investigation_context=blueprint.high_cpm_thesis or blueprint.episode_slug.replace("_", " "),
            channel_id=resolved_channel,
        )
        updated = clean_chs[:insert_pos] + [sp_ch] + clean_chs[insert_pos:]
        for new_idx, ch in enumerate(updated, start=1):
            ch.chapter_index = new_idx

        # Enforce +/- 45.0s YouTube mid-roll exclusion around the baked-in sponsor slot
        words_per_sec = cls.WORDS_PER_SECOND
        cum_s = 0.0
        timings: List[tuple[ChapterBlueprint, float, float]] = []
        for ch in updated:
            wc = sum(len(p.split()) for p in ch.spoken_narration_paragraphs)
            dur = max(3.0, wc / words_per_sec)
            timings.append((ch, cum_s, cum_s + dur))
            cum_s += dur

        sp_start, sp_end = next((s0, s1) for ch, s0, s1 in timings if ch.is_sponsor_slot)
        excl_start = sp_start - cls.MIDROLL_EXCLUSION_BUFFER_SEC
        excl_end = sp_end + cls.MIDROLL_EXCLUSION_BUFFER_SEC
        for ch, _, ch_end in timings:
            if ch.midroll_hinge_after_chapter and (excl_start <= ch_end <= excl_end):
                ch.midroll_hinge_after_chapter = False

        blueprint.chapters = updated
        blueprint.sponsor_slot = spec
        return blueprint

    @classmethod
    def inject_into_docx_script(
        cls,
        docx_path: Path,
        spec: SponsorSlotSpec,
        out_docx: Optional[Path] = None,
        build_dir: Optional[Path] = None,
        channel_id: str = "power_in_question",
    ) -> Dict:
        """
        Injects a 60–90s multi-beat `sponsor_disclosure_card` chapter into an existing `.docx` script
        (and updates `director_blueprint.json` if present), verifying 0% stage-cue leakage.
        """
        target_out = out_docx or docx_path
        if build_dir and (build_dir / "director_blueprint.json").exists():
            bp = DirectorBlueprint.load(build_dir / "director_blueprint.json")
            cls.inject_into_blueprint(bp, spec, channel_id=channel_id)
            res = DirectorDocxCompiler.compile_to_docx(
                bp,
                out_docx=target_out,
                sidecar_blueprint_json=build_dir / "director_blueprint.json",
                channel_id=getattr(bp, "channel_id", channel_id),
            )
            return {
                **res,
                "sponsor_brand": spec.brand_name,
                "sponsor_component": "sponsor_disclosure_card",
                "extra_music_ducking_db": cls.EXTRA_MUSIC_DUCKING_DB,
                "midroll_exclusion_buffer_sec": cls.MIDROLL_EXCLUSION_BUFFER_SEC,
                "target_duration_sec": spec.target_duration_sec,
                "sponsor_spoken_words": sum(
                    len(p.split())
                    for c in bp.chapters
                    if c.is_sponsor_slot
                    for p in c.spoken_narration_paragraphs
                ),
            }

        existing_parsed = verify_docx_with_piq_parser(docx_path)
        clean_existing = [
            c for c in existing_parsed
            if "partner briefing:" not in c["title"].lower() and "[sponsor_slot]" not in c["broll_notes"].lower()
        ]
        insert_pos = max(1, min(len(clean_existing), int(spec.insert_after_chapter)))
        sp_ch = cls.build_sponsor_chapter_blueprint(
            spec=spec,
            chapter_index=insert_pos + 1,
            channel_id=channel_id,
        )
        ep_status = getattr(sp_ch, "epistemic_status", "DOCUMENTED_FACT")

        doc = Document()
        banner = "6IXINSIDER" if channel_id == "six_insider" else "POWER IN QUESTION"
        hdr = doc.add_paragraph()
        r_hdr = hdr.add_run(f"{banner} // PRODUCTION SCREENPLAY ({docx_path.stem.upper()})")
        r_hdr.bold = True
        r_hdr.font.size = Pt(13)
        r_hdr.font.color.rgb = RGBColor(0xB8, 0x4A, 0x27)

        combined: List[Dict] = []
        for c in clean_existing[:insert_pos]:
            combined.append(
                {
                    "title": c["title"],
                    "paras": [c["narration"]],
                    "broll": [c["broll_notes"]] if c["broll_notes"] else ["Archival B-roll sequence."],
                }
            )

        sp_broll_lines = [
            f"[SPONSOR_SLOT] [SPONSOR_DUCKING={cls.EXTRA_MUSIC_DUCKING_DB:.1f}dB | RAMP={cls.DUCKING_RAMP_MS}ms | "
            f"MIDROLL_EXCLUSION=+/-{cls.MIDROLL_EXCLUSION_BUFFER_SEC:.1f}s | COMPONENT=sponsor_disclosure_card | EPISTEMIC={ep_status}]"
        ]
        for beat in sp_ch.visual_beats:
            v3_json = json.dumps(beat.v3_copy, ensure_ascii=False)
            trig_json = json.dumps(getattr(beat, "trigger_terms", []), ensure_ascii=False)
            comp_t = getattr(beat, "component_type", beat.v3_template)
            sp_broll_lines.append(
                f"[SPONSOR_SLOT] [BEAT {beat.beat_index:02d} | {beat.est_duration_sec:.1f}s | "
                f"V3={beat.v3_template} | COMPONENT={comp_t} | EPISTEMIC={ep_status} | TRIGGERS={trig_json}] V3_COPY={v3_json}"
            )

        combined.append(
            {
                "title": sp_ch.chapter_title,
                "paras": sp_ch.spoken_narration_paragraphs,
                "broll": sp_broll_lines,
            }
        )
        for c in clean_existing[insert_pos:]:
            combined.append(
                {
                    "title": c["title"],
                    "paras": [c["narration"]],
                    "broll": [c["broll_notes"]] if c["broll_notes"] else ["Archival B-roll sequence."],
                }
            )

        for new_idx, item in enumerate(combined, start=1):
            clean_t = re.sub(r"^(chapter|scene)\s*\d+\s*[:/\-–]\s*", "", item["title"], flags=re.I).strip()
            p_ch = doc.add_paragraph()
            r_ch = p_ch.add_run(f"Chapter {new_idx:02d}: {clean_t}")
            r_ch.bold = True
            for p_txt in item["paras"]:
                doc.add_paragraph(p_txt)
            p_bnd = doc.add_paragraph()
            p_bnd.add_run("PICTURE / B-ROLL:").bold = True
            for b_txt in item["broll"]:
                doc.add_paragraph(b_txt)

        target_out.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(target_out))
        verified = verify_docx_with_piq_parser(target_out)
        if build_dir:
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "sponsor_slot_spec.json").write_text(
                json.dumps(
                    {
                        "brand_name": spec.brand_name,
                        "offer_headline": spec.offer_headline,
                        "offer_url": spec.offer_url,
                        "cta_url": spec.offer_url.replace("https://", "").replace("http://", ""),
                        "promo_code": spec.promo_code,
                        "target_duration_sec": spec.target_duration_sec,
                        "chapter_index": insert_pos + 1,
                        "channel_id": channel_id,
                        "epistemic_status": ep_status,
                        "component_type": "sponsor_disclosure_card",
                        "extra_music_ducking_db": cls.EXTRA_MUSIC_DUCKING_DB,
                        "ducking_ramp_ms": cls.DUCKING_RAMP_MS,
                        "midroll_exclusion_buffer_sec": cls.MIDROLL_EXCLUSION_BUFFER_SEC,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        return {
            "docx_path": str(target_out.resolve()),
            "chapters_verified": len(verified),
            "sponsor_chapter_index": insert_pos + 1,
            "sponsor_brand": spec.brand_name,
            "sponsor_component": "sponsor_disclosure_card",
            "epistemic_status": ep_status,
            "extra_music_ducking_db": cls.EXTRA_MUSIC_DUCKING_DB,
            "midroll_exclusion_buffer_sec": cls.MIDROLL_EXCLUSION_BUFFER_SEC,
            "sponsor_spoken_words": sum(len(p.split()) for p in sp_ch.spoken_narration_paragraphs),
        }
