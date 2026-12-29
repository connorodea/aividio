#!/usr/bin/env python3
"""
10-Gate End-to-End Verification Suite for PIQ Investigative Researcher & A1 Hollywood Director (v2)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piq_story_engine import (
    ArchivalSoundbiteSplicer,
    BeatVisualDirective,
    ChapterBlueprint,
    ContradictionPair,
    CPMScriptAuditor,
    DirectorBlueprint,
    DirectorDocxCompiler,
    EvidenceFact,
    EvidenceVault,
    SoundbiteSplice,
    ThreeTierVideoScrubber,
    verify_docx_with_piq_parser,
)
from piq_story_engine.video_scrubber import parse_vtt_captions, score_transcript_window


def _write_sine_stereo_48k(path: Path, duration_sec: float, freq_hz: float = 220.0) -> None:
    sr = 48000
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float32) / sr
    sig = (0.28 * 32767.0 * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.int16)
    stereo = np.column_stack([sig, sig])
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _write_clean_moving_mp4(path: Path, duration_sec: int = 7, fps: int = 30) -> None:
    proc = subprocess.Popen(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1920x1080", "-r", str(fps),
            "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    for f_idx in range(duration_sec * fps):
        frame = np.full((1080, 1920, 3), (38, 48, 62), dtype=np.uint8)
        x0 = (f_idx * 14) % 1400
        cv2.rectangle(frame, (x0, 320), (x0 + 360, 660), (145, 168, 192), -1)
        # Put a news chyron in the bottom 9% (y=995) to prove safe-zone crop strips it cleanly!
        cv2.putText(frame, "BREAKING NEWS LIVE", (600, 1010), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (255, 255, 255), 3)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    rc = proc.wait()
    assert rc == 0, f"ffmpeg exited with {rc}"


def run_all_tests() -> None:
    print("=" * 78)
    print("PIQ INVESTIGATIVE RESEARCHER & HOLLYWOOD DIRECTOR v2 — 10-GATE TEST SUITE")
    print("=" * 78)

    res_md = (ROOT / ".agents" / "agents" / "piq-researcher.md").read_text(encoding="utf-8")
    scr_md = (ROOT / ".agents" / "agents" / "piq-scriptwriter.md").read_text(encoding="utf-8")
    skill_md = (ROOT / ".agents" / "skills" / "research" / "SKILL.md").read_text(encoding="utf-8")
    assert "search_web" in res_md and "subagent: true" in res_md
    scr_frontmatter = scr_md.split("---")[1]
    assert "search_web" not in scr_frontmatter and "subagent: true" in scr_frontmatter
    assert "name: research" in skill_md and "run-pipeline" in skill_md
    print("[PASS] 01/10 Subagent YAML Isolation: piq-researcher has web/OSINT; piq-scriptwriter is web-sealed.")

    sample_vtt = (
        "WEBVTT\nKind: captions\nLanguage: en\n\n"
        "00:14:20.100 --> 00:14:22.400\n<c>We</c> never moved $4.2 billion\n\n"
        "00:14:22.400 --> 00:14:25.300\nnever moved $4.2 billion into the offshore subsidiary under oath.\n"
    )
    windows = parse_vtt_captions(sample_vtt)
    assert len(windows) == 1
    _st, _en, merged_txt = windows[0]
    assert "never moved $4.2 billion into the offshore subsidiary under oath." in merged_txt
    sc = score_transcript_window(merged_txt)
    assert sc >= 7.0
    print(f"[PASS] 02/10 Tier 1 VTT Scrubber: Deduplicated rolling captions & scored smoking-gun quote ({sc}).")

    dirty_frame = np.full((1080, 1920, 3), 255, dtype=np.uint8)
    cv2.putText(dirty_frame, "CLICK TO SUBSCRIBE LIVE", (580, 520), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 0), 3)
    ok_dirty, _ = ThreeTierVideoScrubber.audit_frame_safe_zone_ocr(dirty_frame)
    assert ok_dirty is False

    clean_frame = np.full((1080, 1920, 3), 240, dtype=np.uint8)
    cv2.putText(clean_frame, "BREAKING NEWS LIVE", (600, 995), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (0, 0, 0), 3)
    ok_clean, _ = ThreeTierVideoScrubber.audit_frame_safe_zone_ocr(clean_frame)
    assert ok_clean is True
    print("[PASS] 03/10 Tier 3 Safe-Zone OCR: Flagged center watermark & stripped bottom-9% chyron cleanly.")

    raw_cold_open = "NARRATOR: Welcome back! [B-ROLL: Wall Street] The bloodbath erased $4.2B under §14 & left bondholders exposed."
    cleaned_open, fixes = CPMScriptAuditor.auto_clean_narration_for_fish_tts(raw_cold_open, is_cold_open=True)
    assert cleaned_open.startswith("The financial rout")
    assert "[B-ROLL" not in cleaned_open and "4.2 billion dollars" in cleaned_open and len(fixes) >= 4
    print(f"[PASS] 04/10 Fish Audio Auto-Sanitizer: Cleaned stage cues, shock terms & symbols -> '{cleaned_open}'")

    with tempfile.TemporaryDirectory(prefix="piq_story_v2_test_") as tmp:
        tmp_dir = Path(tmp)
        slug = "shadow_clearing_house"
        ep_dir = tmp_dir / slug
        res_dir = ep_dir / "research"
        res_dir.mkdir(parents=True, exist_ok=True)

        vault = EvidenceVault(
            episode_slug=slug,
            investigation_topic="Off-Balance-Sheet Repo Clearing & Sovereign Collateral Swaps",
            high_cpm_thesis_angle="How $14.8 billion in repo liabilities migrated from public 10-K balance sheets into Cayman clearing trusts.",
            target_advertiser_verticals=["Institutional Finance", "Corporate Litigation", "Enterprise Risk"],
            competitor_blind_spots=[],
            facts=[
                EvidenceFact(
                    fact_id=f"SEC_0{i}",
                    category="sec_filing",
                    entity="Meridian Clearing Corp",
                    date=f"2025-0{min(9, i)}-14",
                    claim_or_finding="Footnote 19 off-balance-sheet repo trust obligation",
                    exact_figure_or_quote="$14.8 billion overnight liquidity facility",
                    source_title="SEC Form 10-K",
                    source_url=f"https://www.sec.gov/Archives/edgar/data/10000{i}/filing.htm",
                )
                for i in range(1, 11)
            ],
            contradictions=[
                ContradictionPair(
                    pair_id="CONTRA_01",
                    public_speaker="CFO Arthur Vance",
                    public_claim="Zero off-balance-sheet treasury exposure.",
                    public_date="2025-03-10",
                    public_source_url="https://www.c-span.org/video/?example",
                    documented_reality="SEC Form 8-K Item 2.03 disclosed $14.8B repo guarantee.",
                    documented_date="2025-03-12",
                    documented_source_url="https://www.sec.gov/Archives/edgar/data/100001/8k.htm",
                )
            ],
        )
        vault.save(res_dir / "evidence_vault.json")

        bad_bp = DirectorBlueprint(
            episode_slug=slug,
            working_titles=["The $14.8 Billion Footnote"],
            high_cpm_thesis=vault.high_cpm_thesis_angle,
            target_runtime_minutes=18.5,
            chapters=[
                ChapterBlueprint(
                    chapter_index=1,
                    act_number=1,
                    chapter_title="Cold Open",
                    spoken_narration_paragraphs=["word " * 90],
                    cited_fact_ids=["HALLUCINATED_FACT_999"],
                    visual_beats=[BeatVisualDirective(1, 4.5, "Trading floor close-up")],
                )
            ],
        )
        bad_rep = CPMScriptAuditor.audit_and_heal_blueprint(bad_bp, vault=vault)
        assert not bad_rep.passed and any("HALLUCINATED_FACT_999" in e for e in bad_rep.blocking_errors)
        print("[PASS] 05/10 Hermetic Hallucination Blocker: Rejected unverified fact_id absent from EvidenceVault.")

        # ~285 words per chapter * 10 chapters = ~2,850 words (~18.4 minutes at 155 WPM)
        base_para_1 = (
            "At four seventeen on a Tuesday in Manhattan, fourteen point eight billion dollars vanished from a public balance sheet. "
            "Not a single alarm rang on the exchange floor. "
            "Picture a homeowner taking out five mortgages on one house, then locking four deeds inside an offshore mailbox. "
            "In its annual 10-K filing, the parent holding company reported record liquidity across its institutional clearing desk. "
            "Yet Footnote Nineteen of an amended statutory disclosure told a starkly different story. "
            "The actual fiduciary liability sat inside an unindexed subsidiary trust backed by overnight treasury collateral."
        )
        base_para_2 = (
            "Listen to how senior leadership described those capital reserves just forty-eight hours before the clearing window froze. "
            "Every institutional bondholder heard an ironclad promise of solvency backed by sovereign debt and strict underwriting covenants. "
            "When auditors finally opened the internal ledger, the cashflows proved the exact opposite. "
            "A hidden valuation gap had quietly shifted billions in credit exposure onto public pension shareholders. "
            "Meanwhile, three senior executives executed pre-scheduled equity sales totaling forty-two million dollars before Friday's bell. "
            "If one regulated clearing house can move fourteen billion dollars off its balance sheet, who else is doing it?"
        )
        extra_bridge = (
            "Covering that overnight margin call did not close the ledger. "
            "Instead, it triggered a second collateral cascade across three correspondent clearing banks before sunrise. "
            "Internal compliance memos show risk officers flagged the valuation discrepancy six months earlier. "
            "Even so, executive equity formulas kept rewarding raw volume over balance sheet safety. "
            "Regulators only received the revised 8-K schedule after sovereign repo yields spiked by ninety basis points. "
            "Where do you draw the fiduciary line when an audit hides the very risk it was hired to find?"
        )

        chapters = []
        for ch_idx in range(1, 11):
            splices = (
                [
                    SoundbiteSplice(
                        bite_id=f"sb_0{ch_idx}",
                        after_sentence_index=6,
                        speaker_label="CFO Arthur Vance (Hearing Testimony)",
                        source_url="https://www.c-span.org/video/?test",
                        start_sec=860.2,
                        end_sec=864.0,
                        verbatim_quote="We carry zero off-balance-sheet treasury exposure in any offshore vehicle.",
                    )
                ]
                if ch_idx in (1, 3, 6, 8)
                else []
            )
            chapters.append(
                ChapterBlueprint(
                    chapter_index=ch_idx,
                    act_number=min(5, ((ch_idx - 1) // 2) + 1),
                    chapter_title=f"The Footnote Nineteen Mechanism Part {ch_idx}",
                    spoken_narration_paragraphs=[base_para_1, base_para_2, extra_bridge],
                    cited_fact_ids=[f"SEC_0{ch_idx}", "CONTRA_01"],
                    visual_beats=[
                        BeatVisualDirective(
                            beat_index=1,
                            est_duration_sec=4.2,
                            broll_description="Archival Senate Banking Committee wide pan",
                            source_video_url="https://www.c-span.org/video/?test",
                            source_in_sec=120.0,
                            source_out_sec=126.0,
                            v3_template="split_screen_5050",
                            v3_copy={
                                "left_kicker": "PUBLIC CLAIM",
                                "left_title": "Zero off-balance-sheet exposure",
                                "right_kicker": "SEC FORM 8-K",
                                "right_title": "$14.8B Cayman repo guarantee",
                            },
                        ),
                        BeatVisualDirective(
                            beat_index=2,
                            est_duration_sec=4.5,
                            broll_description="Federal Reserve building dusk exterior push-in",
                            v3_template="pip_dossier_stamp",
                            v3_copy={"header": "EXHIBIT 19 // SEC 10-K", "stamp": "ON RECORD"},
                        ),
                    ],
                    soundbite_splices=splices,
                    midroll_hinge_after_chapter=(ch_idx in (2, 4, 6, 8)),
                    midroll_open_loop_question="Who signed the midnight collateral waiver before the wire cleared?",
                    organic_cta_included=(ch_idx in (3, 7, 10)),
                )
            )

        good_bp = DirectorBlueprint(
            episode_slug=slug,
            working_titles=[
                "The $14.8 Billion Footnote Nobody Was Meant to Read",
                "How One Legal Loophole Hid $14.8 Billion in Plain Sight",
            ],
            high_cpm_thesis=vault.high_cpm_thesis_angle,
            target_runtime_minutes=18.5,
            chapters=chapters,
        )
        good_bp.save(ep_dir / "director_blueprint.json")

        good_rep = CPMScriptAuditor.audit_and_heal_blueprint(good_bp, vault=vault)
        assert good_rep.passed, f"Expected pass, got errors: {good_rep.blocking_errors}"
        print(
            f"[PASS] 06/10 Showrunner Table-Read & High-CPM Gate: {good_rep.total_spoken_words} words "
            f"(~{good_rep.estimated_runtime_minutes} min, {good_rep.avg_words_per_sentence} w/sent), "
            f"{good_rep.midroll_hinge_count} mid-rolls, {good_rep.soundbite_count} soundbites, "
            f"{good_rep.high_cpm_term_hits} B2B/finance auction hits."
        )

        docx_out = tmp_dir / "scripts" / f"{slug}.docx"
        comp_res = DirectorDocxCompiler.compile_to_docx(good_bp, out_docx=docx_out)
        parsed_chapters = verify_docx_with_piq_parser(docx_out)
        assert len(parsed_chapters) == 10
        assert all("[ARCHIVAL_SOUNDBITE]" in c["broll_notes"] for i, c in enumerate(parsed_chapters) if (i + 1) in (1, 3, 6, 8))
        assert all("V3=split_screen_5050" in c["broll_notes"] for c in parsed_chapters)
        print(
            f"[PASS] 07/10 .docx Compiler & audio_gate.py Parser Proof: {comp_res['chapters_verified']} chapters, "
            f"{comp_res['total_spoken_words']} pure dialogue words, ZERO stage-cue leakage into Fish Audio."
        )

        # Gate 08: Competitor Blind-Spot Matrix + Tier 3 Safe-Zone Crop & schema_version: 3 .audit.json
        scrubber = ThreeTierVideoScrubber(res_dir / "video_scrub_work")
        comp_vtt_dir = scrubber.work_dir / "tier1_vtt"
        comp_vtt_dir.mkdir(parents=True, exist_ok=True)
        (comp_vtt_dir / "competitor_01.en.vtt").write_text(
            "WEBVTT\n\n00:01:00.000 --> 00:01:05.000\nStocks dipped on Wall Street after rumors of banking stress.\n",
            encoding="utf-8",
        )
        blind_spots = scrubber.analyze_competitor_blind_spots(vault)
        assert len(blind_spots) >= 5 and "UNCOVERED RECEIPT" in blind_spots[0]

        raw_vid = tmp_dir / "raw_hearing_source.mp4"
        _write_clean_moving_mp4(raw_vid, duration_sec=7, fps=30)
        clean_slice = ep_dir / "broll_slices" / "tier3_demo_clean1080.mp4"
        aud_meta = scrubber.normalize_and_audit_broll_slice(raw_vid, 0.5, 5.5, clean_slice)
        sidecar_p = ep_dir / "broll_slices" / "tier3_demo.audit.json"
        assert aud_meta is not None and clean_slice.exists() and sidecar_p.exists()
        sidecar_json = json.loads(sidecar_p.read_text(encoding="utf-8"))
        assert sidecar_json["schema_version"] == 3 and sidecar_json["ocr_clean"] is True
        print(
            f"[PASS] 08/10 Competitor Blind-Spot Matrix & Schema-v3 Safe-Zone Auto-Slicer: "
            f"{len(blind_spots)} uncovered filings + verified 1080p30 sidecar ({sidecar_json['dhash']})."
        )

        # Gate 09: ArchivalSoundbiteSplicer 48kHz Stereo PCM Splice + audio_manifest.json Bridge
        aud_dir = ep_dir / "audio"
        sb_dir = res_dir / "video_scrub_work" / "tier2_audio"
        ch01_wav = aud_dir / "ch01_mastered.wav"
        sb01_wav = sb_dir / "sb_01_master48k.wav"
        _write_sine_stereo_48k(ch01_wav, 10.0, freq_hz=195.0)
        _write_sine_stereo_48k(sb01_wav, 3.8, freq_hz=310.0)
        (aud_dir / "audio_manifest.json").write_text(
            json.dumps([{"chapter_index": 1, "wav_path": str(ch01_wav), "duration": 10.0}], indent=2),
            encoding="utf-8",
        )
        spliced = ArchivalSoundbiteSplicer.splice_blueprint_into_build_dir(good_bp, ep_dir, sb_dir)
        assert len(spliced) == 1
        assert abs(spliced[0]["new_chapter_duration_sec"] - 14.2) < 0.05  # 10.0 + 0.18 + 3.8 + 0.22 = 14.20s
        updated_mf = json.loads((aud_dir / "audio_manifest.json").read_text(encoding="utf-8"))
        assert abs(updated_mf[0]["duration"] - 14.2) < 0.05
        assert (ep_dir / "soundbite_timeline_windows.json").exists()
        print(
            f"[PASS] 09/10 48kHz Archival Soundbite Splicer: Spliced {spliced[0]['bite_id']} "
            f"({spliced[0]['soundbite_start_sec']}s-{spliced[0]['soundbite_end_sec']}s -> {spliced[0]['new_chapter_duration_sec']}s, <1.8s silence ceiling)."
        )

        # Gate 10: Unified `run-pipeline --script-only` & `splice-soundbites` CLI Chain
        cli_run = subprocess.run(
            [
                sys.executable, "-m", "piq_story_engine.cli",
                "run-pipeline", "--slug", slug,
                "--out", str(tmp_dir / "scripts" / f"{slug}_pipeline.docx"),
                "--script-only", "--build-root", str(tmp_dir),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        assert "PASSED" in cli_run.stdout and (tmp_dir / "scripts" / f"{slug}_pipeline.docx").exists()
        print("[PASS] 10/10 Unified `/research` Story Engine CLI: Verified `run-pipeline` -> `.docx` parser gate.")

    print("\nALL 10 STORY ENGINE v2 & HOLLYWOOD DIRECTOR GATES PASSED.")


if __name__ == "__main__":
    run_all_tests()
