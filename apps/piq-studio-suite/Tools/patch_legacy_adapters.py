#!/usr/bin/env python3
"""Applies surgical compatibility & safety fixes to legacy piq_* modules."""
from __future__ import annotations

from pathlib import Path

import sys
REPO = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()


def patch_file(rel: str, old: str, new: str) -> None:
    p = REPO / rel
    if not p.exists():
        print("Skipped (not present):", rel)
        return
    txt = p.read_text(encoding="utf-8")
    if old not in txt:
        if new in txt:
            print("Already patched:", rel)
            return
        raise RuntimeError(f"Expected target block not found in {rel}")
    p.write_text(txt.replace(old, new, 1), encoding="utf-8")
    print("Patched:", rel)


def main() -> None:
    # 1. Unify .docx parser in piq_engine/audio_gate.py
    patch_file(
        "piq_engine/audio_gate.py",
        """def parse_docx_chapters(docx_path: Path) -> list[dict]:
    \"\"\"Strictly extracts narration from docx, halting at PICTURE / B-ROLL / VISUAL headers.\"\"\"""",
        """def parse_docx_chapters(docx_path: Path) -> list[dict]:
    \"\"\"Unified wrapper delegating to studio_core.schemas.parse_docx_unified.\"\"\"
    from studio_core.schemas import parse_docx_unified
    return parse_docx_unified(docx_path)


def _legacy_parse_docx_chapters_unused(docx_path: Path) -> list[dict]:""",
    )

    # 2. Unify .docx parser in piq_story_engine/director_docx_compiler.py
    patch_file(
        "piq_story_engine/director_docx_compiler.py",
        """def verify_docx_with_piq_parser(docx_path: Path) -> List[dict]:
    \"\"\"
    Exact replica of `piq_engine/audio_gate.py`'s `parse_docx_chapters()` used as a blocking
    post-compile verification gate to prove zero visual/soundbite leakage into Fish Audio.
    \"\"\"""",
        """def verify_docx_with_piq_parser(docx_path: Path) -> List[dict]:
    \"\"\"Delegates to unified studio_core parser + enforces stage-cue leakage assertions.\"\"\"
    from studio_core.schemas import parse_docx_unified
    parsed = parse_docx_unified(docx_path)
    for c in parsed:
        full_text = c["narration"]
        for forbidden in ("[B-ROLL", "[SOUNDBITE", "[ARCHIVAL_SOUNDBITE", "[V3_", "[MIDROLL_HINGE", "http://", "https://"):
            if forbidden.lower() in full_text.lower():
                raise RuntimeError(f"CRITICAL LEAKAGE in CH {c['chapter_index']}: '{forbidden}' leaked into narration!")
    return parsed


def _legacy_verify_docx_unused(docx_path: Path) -> List[dict]:""",
    )

    # 3. Unify .docx parser in piq_broll_engine/semantic_slot_matcher.py
    patch_file(
        "piq_broll_engine/semantic_slot_matcher.py",
        """def _parse_docx_for_broll(docx_path: Path) -> List[Dict]:""",
        """def _parse_docx_for_broll(docx_path: Path) -> List[Dict]:
    from studio_core.schemas import parse_docx_unified
    return [
        {
            "chapter_index": c["chapter_index"],
            "title": c["title"],
            "narration": c["narration_lines"],
            "broll_lines": c["broll_lines"],
        }
        for c in parse_docx_unified(docx_path)
    ]


def _legacy_parse_docx_for_broll_unused(docx_path: Path) -> List[Dict]:""",
    )

    # 4. Fix piq_engine/renderer.py: remove cross-episode Ch01 hijack, fix +0.50s drift, add dep-hash check on ch_out
    patch_file(
        "piq_engine/renderer.py",
        """            slice_dur = cut_dur + 0.50""",
        """            slice_dur = cut_dur""",
    )
    patch_file(
        "piq_engine/renderer.py",
        """                if ch_idx == 1 and ch01_approved.exists():
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(ch01_approved),
                            "-vf", "setsar=1/1,setdar=16/9,fps=30,format=yuv420p",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14",
                            "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
                            str(ch01_final),
                        ],
                        check=True,
                    )
                    print(f"  ✅ Ch 01 locked from approved Scene 01 master: {ch01_final.name}")
                    return ch_idx, ch01_final

                audio_info = audio_by_chapter[ch_idx]
                clips = broll_by_chapter.get(ch_idx, [])
                ch_out = self.render_dir / f"ch{ch_idx:02d}_final.mp4"
                if ch_out.exists() and ch_out.stat().st_size > 1000:
                    print(f"  ⚡ CH {ch_idx:02d} already rendered, reusing: {ch_out.name}")
                    return ch_idx, ch_out""",
        """                audio_info = audio_by_chapter[ch_idx]
                clips = broll_by_chapter.get(ch_idx, [])
                from studio_core.schemas import sha256_json
                dep_sig = sha256_json({
                    "episode": self.build_dir.name,
                    "ch_idx": ch_idx,
                    "audio_sha": audio_info.get("sha256"),
                    "audio_dur": audio_info.get("duration"),
                    "clips": [c.get("dhash") or c.get("path") for c in clips],
                    "is_last": is_last,
                    "sponsor": sp_meta,
                    "tease": next_tease,
                })
                ch_out = self.render_dir / f"ch{ch_idx:02d}_final.mp4"
                dep_file = self.render_dir / f"ch{ch_idx:02d}_final.dep"
                if ch_out.exists() and ch_out.stat().st_size > 1000 and dep_file.exists() and dep_file.read_text(encoding="utf-8").strip() == dep_sig:
                    print(f"  ⚡ CH {ch_idx:02d} dependency hash verified, reusing: {ch_out.name}")
                    return ch_idx, ch_out""",
    )
    patch_file(
        "piq_engine/renderer.py",
        """                ch_out = self.render_chapter_sequence(
                    ch_idx,
                    audio_info,
                    clips,
                    is_final_chapter=is_last,
                    sponsor_meta=sp_meta,
                    next_tease=next_tease,
                )
                return ch_idx, ch_out""",
        """                ch_out = self.render_chapter_sequence(
                    ch_idx,
                    audio_info,
                    clips,
                    is_final_chapter=is_last,
                    sponsor_meta=sp_meta,
                    next_tease=next_tease,
                )
                dep_file.write_text(dep_sig, encoding="utf-8")
                return ch_idx, ch_out""",
    )

    # 5. Remove political/documentary topic words from BANNED_STRINGS & stop mutating exhibit quotes
    for broll_rel in ("piq_engine/broll_auditor.py", "piq_broll_engine/shot_slicer_and_auditor.py"):
        patch_file(
            broll_rel,
            '''    "will begin", "shortly", "click to", "download", "subscribe",
    "live", "breaking", "happening now", "not been verified", "usa today",
    "text trump", "88022", "45470", "ponzi", "axon", "pump house",
    "foggy bottom", "watergate", "museum"''',
            '''    "stream will begin", "click to download", "not been verified"''',
        )
    patch_file(
        "piq_broll_engine/visual_exhibit_animator.py",
        """def sanitize_exhibit_text_for_ocr(text: str) -> str:
    \"\"\"Replaces any substring that could falsely trigger `broll_auditor.py` BANNED_STRINGS.\"\"\"""",
        """def sanitize_exhibit_text_for_ocr(text: str) -> str:
    \"\"\"Preserves verbatim evidentiary text without altering quote meaning.\"\"\"
    return text or ""


def _legacy_sanitize_unused(text: str) -> str:""",
    )

    # 6. Block fake glossary subtitle localization & fake pitch-shifted MLA dubbing when unvalidated
    patch_file(
        "piq_packaging_engine/subtitle_localizer.py",
        """        # Deterministic offline institutional lexicon fallback
        glossary = OFFLINE_SUBTITLE_GLOSSARY.get(locale, {})
        fallback_cues: List[str] = []
        for t in texts:
            out = t
            for eng, loc_w in glossary.items():
                out = re.sub(rf"\\b{re.escape(eng)}\\b", loc_w, out, flags=re.I)
            if locale == "ja-JP" and out == t:
                out = f"【日本語字幕】{out}"
            fallback_cues.append(out)
        return fallback_cues""",
        """        raise RuntimeError(
            f"Blocked unvalidated subtitle localization for {locale}: configure GEMINI_API_KEY or validated translator_fn; "
            "glossary word-substitution is disabled."
        )""",
    )
    patch_file(
        "piq_audio_engine/multilang_dubber.py",
        """        # Offline fallback: clone the exact voice envelope/formant warmth from reference_wav so stem assembly is testable offline""",
        """        raise RuntimeError(
            f"Blocked unvalidated MLA dubbing for {locale}: configure FISH_API_KEY + validated translation; "
            "pitch-shifting English audio as a foreign dub is disabled."
        )
        # Legacy unreachable block retained below for diff clarity""",
    )

    # 7. Separate YouTube upload / single thumbnail / Studio Test & Compare in youtube_uploader.py
    patch_file(
        "piq_packaging_engine/youtube_uploader.py",
        """        uploaded_thumbs: List[str] = []
        for tp in reversed(thumb_paths):
            yt.thumbnails().set(
                videoId=video_id,
                media_body=self._make_media_upload(tp, mimetype="image/jpeg", resumable=False),
            ).execute()
            uploaded_thumbs.append(tp.name)
        uploaded_thumbs.reverse()""",
        """        # Only set the primary thumbnail via Data API v3; sequential overwrites do NOT enroll A/B/C experiments!
        yt.thumbnails().set(
            videoId=video_id,
            media_body=self._make_media_upload(thumb_paths[0], mimetype="image/jpeg", resumable=False),
        ).execute()
        uploaded_thumbs: List[str] = [thumb_paths[0].name]""",
    )
    patch_file(
        "piq_packaging_engine/youtube_uploader.py",
        """        return "api_uploaded_all_3_with_abc_rotation_manifest\"""",
        """        return "primary_thumbnail_set_only__native_ab_requires_youtube_studio_ui\"""",
    )


if __name__ == "__main__":
    main()
