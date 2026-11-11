"""
High-CPM Sponsor Integration Auto-Slotter (`piq_story_engine/sponsor_slot_injector.py`)

Implements ROI 1 (High-CPM Sponsor Integration Auto-Slotting — $35-$65 CPM Direct Monetization):
1. Generates an investigative-toned, 60–90 second (`155–230` spoken words at ~155 WPM) native
   sponsor read chapter bridged organically into the episode's analytical narrative.
2. Injects the `sponsor_read` chapter into either a `DirectorBlueprint` (`director_blueprint.json`)
   or directly into an existing `.docx` script (`PICTURE / B-ROLL:` compliant, zero spoken stage cues),
   tagging `V3=sponsor_lower_third` and `[SPONSOR_SLOT]` so:
   - `BroadcastStemMixer` applies dedicated `-9.5 dB` vocal-clarity sidechain ducking,
   - `Renderer` & `OverlayChoreographer` composite `sponsor_lower_third.html` in ProRes 4444, and
   - `HighCPMMetadataEngineer` auto-generates the YouTube `00:00` sponsor chapter timestamp!
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional

from docx import Document
from docx.shared import Pt, RGBColor

from .director_docx_compiler import DirectorDocxCompiler, verify_docx_with_piq_parser
from .schemas import BeatVisualDirective, ChapterBlueprint, DirectorBlueprint, SponsorSlotSpec


class SponsorSlotAutoSlotter:
    WORDS_PER_SECOND = 155.0 / 60.0  # ~2.58 words/sec

    @classmethod
    def compose_native_sponsor_narration(
        cls,
        spec: SponsorSlotSpec,
        investigation_context: str = "institutional filings and public disclosures",
    ) -> List[str]:
        """
        Drafts a 60–90s (~160–225 words) investigative-style sponsor read free of brackets or URLs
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

        p1 = (
            f"Following the trail across {investigation_context} exposes a structural problem every independent "
            f"researcher and investor confronts daily: the gap between what headlines repeat and what primary "
            f"records actually show. That exact blind spot is why this investigation is supported by {spec.brand_name}."
        )
        points = spec.key_talking_points or [
            f"{spec.brand_name} equips analysts, executives, and everyday readers with transparent data verification across primary sources before market narratives harden",
            f"Instead of relying on a single filtered feed, you can compare institutional coverage, audit ownership incentives, and stress-test assumptions in real time",
            f"Whether you are reviewing quarterly balance-sheet risk, tracking regulatory enforcement, or protecting your own digital research footprint, {spec.brand_name} turns fragmented noise into verifiable clarity",
        ]
        p2 = " ".join(pt.rstrip(".") + "." for pt in points)
        p3 = (
            f"Right now, viewers of Power in Question receive {spec.offer_headline} when you visit {spoken_url} "
            f"and enter code {spec.promo_code} at checkout. Tap the direct link in the description below to support "
            f"long-form primary-source journalism, and let us return directly to the filing record."
        )

        paras = [p1, p2, p3]
        cur_words = sum(len(p.split()) for p in paras)
        if cur_words < max(155, target_words - 18):
            bridge_extra = (
                f"In high-stakes financial inquiries, seeing which details get omitted early makes all the difference, "
                f"and {spec.brand_name} builds that discipline directly into your daily workflow without slowing you down."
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
    ) -> ChapterBlueprint:
        clamped_sec = max(60.0, min(90.0, float(spec.target_duration_sec)))
        paras = cls.compose_native_sponsor_narration(spec, investigation_context=investigation_context)
        v3_payload = {
            "disclosure_badge": "SPONSORED PARTNER",
            "sponsor_name": spec.brand_name.upper(),
            "headline": spec.offer_headline,
            "subtext": f"Use code {spec.promo_code} — supports primary-source investigations",
            "promo_label": f"CODE: {spec.promo_code}",
            "offer_url": spec.offer_url.replace("https://", "").replace("http://", ""),
        }
        num_beats = max(12, int(round(clamped_sec / 5.0)))
        beat_dur = round(clamped_sec / float(num_beats), 2)
        beats = [
            BeatVisualDirective(
                beat_index=b_i + 1,
                est_duration_sec=beat_dur,
                broll_description=f"[SPONSOR_SLOT] Clean institutional research desk & data terminal visuals for {spec.brand_name}",
                v3_template="sponsor_lower_third",
                v3_copy=v3_payload,
            )
            for b_i in range(num_beats)
        ]
        return ChapterBlueprint(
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

    @classmethod
    def inject_into_blueprint(cls, blueprint: DirectorBlueprint, spec: SponsorSlotSpec) -> DirectorBlueprint:
        # Remove any prior sponsor slot so re-running is idempotent
        clean_chs = [c for c in blueprint.chapters if not c.is_sponsor_slot]
        insert_pos = max(1, min(len(clean_chs), int(spec.insert_after_chapter)))
        inherited_facts = clean_chs[0].cited_fact_ids[:1] if clean_chs and clean_chs[0].cited_fact_ids else []

        sp_ch = cls.build_sponsor_chapter_blueprint(
            spec=spec,
            chapter_index=insert_pos + 1,
            cited_fact_ids=inherited_facts,
            investigation_context=blueprint.high_cpm_thesis or blueprint.episode_slug.replace("_", " "),
        )
        updated = clean_chs[:insert_pos] + [sp_ch] + clean_chs[insert_pos:]
        for new_idx, ch in enumerate(updated, start=1):
            ch.chapter_index = new_idx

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
    ) -> Dict:
        """
        Injects a 60–90s `sponsor_read` chapter directly into an existing `.docx` script
        (and updates `director_blueprint.json` if present), verifying 0% stage-cue leakage via
        `verify_docx_with_piq_parser()`.
        """
        target_out = out_docx or docx_path
        if build_dir and (build_dir / "director_blueprint.json").exists():
            bp = DirectorBlueprint.load(build_dir / "director_blueprint.json")
            cls.inject_into_blueprint(bp, spec)
            res = DirectorDocxCompiler.compile_to_docx(
                bp,
                out_docx=target_out,
                sidecar_blueprint_json=build_dir / "director_blueprint.json",
            )
            return {**res, "sponsor_brand": spec.brand_name, "target_duration_sec": spec.target_duration_sec}

        # Standalone .docx script path (no blueprint JSON yet)
        existing_parsed = verify_docx_with_piq_parser(docx_path)
        clean_existing = [
            c for c in existing_parsed
            if "partner briefing:" not in c["title"].lower() and "[sponsor_slot]" not in c["broll_notes"].lower()
        ]
        insert_pos = max(1, min(len(clean_existing), int(spec.insert_after_chapter)))
        sp_ch = cls.build_sponsor_chapter_blueprint(spec=spec, chapter_index=insert_pos + 1)

        doc = Document()
        hdr = doc.add_paragraph()
        r_hdr = hdr.add_run(f"POWER IN QUESTION // PRODUCTION SCREENPLAY ({docx_path.stem.upper()})")
        r_hdr.bold = True
        r_hdr.font.size = Pt(13)
        r_hdr.font.color.rgb = RGBColor(0xB8, 0x4A, 0x27)

        combined: List[Dict] = []
        for c in clean_existing[:insert_pos]:
            combined.append({"title": c["title"], "paras": [c["narration"]], "broll": [c["broll_notes"]] if c["broll_notes"] else ["Archival B-roll sequence."]})
        v3_json = json.dumps(sp_ch.visual_beats[0].v3_copy, ensure_ascii=False)
        combined.append(
            {
                "title": sp_ch.chapter_title,
                "paras": sp_ch.spoken_narration_paragraphs,
                "broll": [f"[SPONSOR_SLOT] [BEAT 01 | {spec.target_duration_sec:.1f}s | V3=sponsor_lower_third] V3_COPY={v3_json}"],
            }
        )
        for c in clean_existing[insert_pos:]:
            combined.append({"title": c["title"], "paras": [c["narration"]], "broll": [c["broll_notes"]] if c["broll_notes"] else ["Archival B-roll sequence."]})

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
                        "promo_code": spec.promo_code,
                        "target_duration_sec": spec.target_duration_sec,
                        "chapter_index": insert_pos + 1,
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
            "sponsor_spoken_words": sum(len(p.split()) for p in sp_ch.spoken_narration_paragraphs),
        }
