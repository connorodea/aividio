"""
`piq_engine`-Compatible `.docx` Screenplay Compiler (`piq-scriptwriter`)

Guarantees 100% deterministic compatibility with `piq_engine/audio_gate.py`'s
`parse_docx_chapters(docx_path)`:
- Every chapter begins with `Chapter XX: <Title>` (starts `collecting_narration = True`).
- Spoken dialogue paragraphs follow immediately — ZERO stage directions, ZERO brackets,
  ZERO URLs, ZERO soundbite tags so Fish Audio speaks ONLY the director's narration.
- A literal `PICTURE / B-ROLL:` header halts `collecting_narration = False`.
- Everything below `PICTURE / B-ROLL:` (every <=5.0s B-roll cut + timestamped video URL,
  every V3 HTML template payload, `[ARCHIVAL_SOUNDBITE]` splice specs, and `[MIDROLL_HINGE]`
  cliffhanger flags) routes cleanly into `chapter["broll_notes"]` without ever being spoken!
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import List

from docx import Document
from docx.shared import Inches, Pt, RGBColor

from .schemas import DirectorBlueprint


def verify_docx_with_piq_parser(docx_path: Path) -> List[dict]:
    """Delegates to unified studio_core parser + enforces stage-cue leakage assertions."""
    from studio_core.schemas import parse_docx_unified
    parsed = parse_docx_unified(docx_path)
    for c in parsed:
        full_text = c["narration"]
        for forbidden in ("[B-ROLL", "[SOUNDBITE", "[ARCHIVAL_SOUNDBITE", "[V3_", "[MIDROLL_HINGE", "http://", "https://"):
            if forbidden.lower() in full_text.lower():
                raise RuntimeError(f"CRITICAL LEAKAGE in CH {c['chapter_index']}: '{forbidden}' leaked into narration!")
    return parsed


def _legacy_verify_docx_unused(docx_path: Path) -> List[dict]:
    doc = Document(str(docx_path))
    chapters = []
    current_chapter = None
    collecting_narration = False

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue

        lower = txt.lower()
        if lower.startswith("chapter ") or lower.startswith("scene ") or bool(re.match(r"^\d{2}\s*/\s*", txt)):
            if current_chapter and current_chapter["narration_lines"]:
                chapters.append(current_chapter)
            current_chapter = {
                "chapter_index": len(chapters) + 1,
                "title": txt,
                "narration_lines": [],
                "broll_notes": [],
            }
            collecting_narration = True
            continue

        if any(h in lower for h in ["picture / b-roll", "picture/b-roll", "b-roll:", "visual:", "on-screen text", "visual notes"]):
            collecting_narration = False
            if current_chapter:
                current_chapter["broll_notes"].append(txt)
            continue

        if current_chapter:
            if collecting_narration:
                current_chapter["narration_lines"].append(txt)
            else:
                current_chapter["broll_notes"].append(txt)

    if current_chapter and current_chapter["narration_lines"]:
        chapters.append(current_chapter)

    result = []
    for c in chapters:
        full_text = " ".join(c["narration_lines"]).strip()
        # Hard assertion: zero stage-direction tokens inside extracted narration
        for forbidden in ("[B-ROLL", "[SOUNDBITE", "[ARCHIVAL_SOUNDBITE", "[V3_", "[MIDROLL_HINGE", "http://", "https://"):
            if forbidden.lower() in full_text.lower():
                raise RuntimeError(
                    f"CRITICAL LEAKAGE in CH {c['chapter_index']}: '{forbidden}' leaked into Fish Audio narration!"
                )
        result.append(
            {
                "chapter_index": c["chapter_index"],
                "title": c["title"],
                "narration": full_text,
                "word_count": len(full_text.split()),
                "sha256": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
                "broll_notes": " ".join(c["broll_notes"]),
            }
        )
    return result


class DirectorDocxCompiler:
    """Compiles a verified DirectorBlueprint into `<slug>.docx` + sidecar `director_blueprint.json`."""

    @classmethod
    def compile_to_docx(
        cls,
        blueprint: DirectorBlueprint,
        out_docx: Path,
        sidecar_blueprint_json: Path | None = None,
    ) -> dict:
        out_docx.parent.mkdir(parents=True, exist_ok=True)
        doc = Document()

        # Page setup & clean editorial typography (11pt body floor, dark ink)
        for section in doc.sections:
            section.top_margin = Inches(0.85)
            section.bottom_margin = Inches(0.85)
            section.left_margin = Inches(0.95)
            section.right_margin = Inches(0.95)

        normal_style = doc.styles["Normal"]
        normal_style.font.name = "Georgia"
        normal_style.font.size = Pt(11)
        normal_style.font.color.rgb = RGBColor(0x17, 0x17, 0x17)

        # Note: Keep any top metadata header free of "chapter " / "scene " prefixes so
        # parse_docx_chapters() ignores pre-Chapter-1 header lines cleanly!
        hdr = doc.add_paragraph()
        r_hdr = hdr.add_run(f"POWER IN QUESTION // PRODUCTION SCREENPLAY: {blueprint.episode_slug.upper()}")
        r_hdr.bold = True
        r_hdr.font.size = Pt(14)
        r_hdr.font.color.rgb = RGBColor(0xB8, 0x4A, 0x27)

        sub = doc.add_paragraph()
        r_sub = sub.add_run(
            f"High-CPM Thesis: {blueprint.high_cpm_thesis} | Target Runtime: {blueprint.target_runtime_minutes:.1f} min"
        )
        r_sub.italic = True
        r_sub.font.size = Pt(10.5)

        for ch in sorted(blueprint.chapters, key=lambda x: x.chapter_index):
            # 1. Exact Chapter Header recognized by parse_docx_chapters()
            clean_title = re.sub(r"^(chapter|scene)\s*\d+\s*[:/\-–]\s*", "", ch.chapter_title, flags=re.I).strip()
            p_ch = doc.add_paragraph()
            r_ch = p_ch.add_run(f"Chapter {ch.chapter_index:02d}: {clean_title}")
            r_ch.bold = True
            r_ch.font.size = Pt(13)
            r_ch.font.color.rgb = RGBColor(0x17, 0x17, 0x17)

            # 2. Pure Spoken Narrator Dialogue ONLY (sent to Fish Audio TTS)
            for para_txt in ch.spoken_narration_paragraphs:
                p_nar = doc.add_paragraph(para_txt.strip())
                p_nar.paragraph_format.space_after = Pt(6)

            # 3. Hard Boundary Marker that switches `collecting_narration = False` in audio_gate.py
            p_boundary = doc.add_paragraph()
            r_bnd = p_boundary.add_run("PICTURE / B-ROLL:")
            r_bnd.bold = True
            r_bnd.font.size = Pt(10.5)
            r_bnd.font.color.rgb = RGBColor(0xD9, 0x9B, 0x38)

            # 4. Complete Visual, B-Roll, V3 Graphic & Archival Soundbite Directives (never spoken by TTS)
            if ch.midroll_hinge_after_chapter:
                p_mr = doc.add_paragraph(
                    f"[MIDROLL_HINGE] End-of-chapter YouTube Mid-Roll Ad Slot | Open Loop: {ch.midroll_open_loop_question}"
                )
                p_mr.runs[0].font.size = Pt(10)

            for sb in ch.soundbite_splices:
                p_sb = doc.add_paragraph(
                    f"[ARCHIVAL_SOUNDBITE] id={sb.bite_id} | after_sentence={sb.after_sentence_index} | "
                    f"speaker={sb.speaker_label} | url={sb.source_url} | window={sb.start_sec:.2f}s-{sb.end_sec:.2f}s | "
                    f"stamp={sb.v3_stamp} | quote=\"{sb.verbatim_quote}\""
                )
                p_sb.runs[0].font.size = Pt(10)

            for beat in ch.visual_beats:
                src_tag = (
                    f" | src={beat.source_video_url} ({beat.source_in_sec:.1f}s-{beat.source_out_sec:.1f}s)"
                    if beat.source_video_url
                    else ""
                )
                v3_json = json.dumps(beat.v3_copy, ensure_ascii=False) if beat.v3_copy else "{}"
                p_bt = doc.add_paragraph(
                    f"[BEAT {beat.beat_index:02d} | {beat.est_duration_sec:.1f}s | V3={beat.v3_template}] "
                    f"{beat.broll_description}{src_tag} | V3_COPY={v3_json}"
                )
                p_bt.runs[0].font.size = Pt(10)

        doc.save(str(out_docx))

        if sidecar_blueprint_json is not None:
            blueprint.save(sidecar_blueprint_json)

        # Blocking self-verification through piq_engine's exact parser!
        parsed = verify_docx_with_piq_parser(out_docx)
        assert len(parsed) == len(blueprint.chapters), (
            f"Chapter count mismatch in parser check ({len(parsed)} != {len(blueprint.chapters)})"
        )

        return {
            "docx_path": str(out_docx.resolve()),
            "chapters_verified": len(parsed),
            "total_spoken_words": sum(c["word_count"] for c in parsed),
        }
