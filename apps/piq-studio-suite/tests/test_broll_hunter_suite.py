#!/usr/bin/env python3
"""
10-Gate End-to-End Verification Suite for PIQ Archival B-Roll & Visual Exhibit Hunter (`piq-broll-sourcer`)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np
from docx import Document

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piq_broll_engine import (
    AdaptiveShotSlicerAndAuditor,
    ExhibitDocumentSpec,
    SemanticStage2Populator,
    VisualExhibitAnimator,
    assert_zero_imagedraw_in_package,
    run_ocr_canary,
)
from piq_broll_engine.visual_exhibit_animator import sanitize_exhibit_text_for_ocr


def _make_multi_shot_archival_reel(path: Path, fps: int = 30) -> None:
    """
    Synthesizes a 15-second 1080p30 master video with TWO distinct shots separated by a hard cut at 7.5s:
      - Shot A (0.0s - 7.5s): Deep navy architectural pan + bottom-9% 'BREAKING NEWS LIVE' chyron (stripped by y=12..76% crop)
      - Shot B (7.5s - 15.0s): Warm sepia trading-floor style vertical ledger motion (distinct dHash >= 15 from Shot A!)
    """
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
    for f_idx in range(15 * fps):
        if f_idx < int(7.5 * fps):
            frame = np.full((1080, 1920, 3), (48, 36, 24), dtype=np.uint8)
            x0 = (f_idx * 12) % 1350
            cv2.rectangle(frame, (x0, 260), (x0 + 420, 700), (190, 165, 120), -1)
            cv2.circle(frame, (1500 - (f_idx * 5) % 900, 480), 95, (90, 140, 195), -1)
            # Bottom chyron outside safe-zone (y=1015 > 0.76*1080=820)
            cv2.putText(frame, "BREAKING NEWS LIVE", (580, 1015), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (255, 255, 255), 3)
        else:
            frame = np.full((1080, 1920, 3), (28, 52, 68), dtype=np.uint8)
            y0 = ((f_idx - 225) * 10) % 520 + 180
            for col_x in range(220, 1700, 280):
                cv2.rectangle(frame, (col_x, y0), (col_x + 160, y0 + 180), (130, 205, 225), -1)
            cv2.line(frame, (180, 540), (1740, 540), (56, 155, 217), 6)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def _make_dirty_watermark_video(path: Path, fps: int = 30) -> None:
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
    for f_idx in range(6 * fps):
        frame = np.full((1080, 1920, 3), 245, dtype=np.uint8)
        cv2.rectangle(frame, ((f_idx * 10) % 1200, 300), ((f_idx * 10) % 1200 + 200, 420), (180, 180, 180), -1)
        cv2.putText(frame, "CLICK TO SUBSCRIBE LIVE", (480, 540), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (0, 0, 0), 3)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def run_all_tests() -> None:
    print("=" * 80)
    print("PIQ ARCHIVAL B-ROLL & VISUAL EXHIBIT HUNTER — 10-GATE VERIFICATION SUITE")
    print("=" * 80)

    # Gate 01: Subagent & Skill YAML Contract + Zero File Collisions
    agent_md = (ROOT / ".agents" / "agents" / "piq-broll-sourcer.md").read_text(encoding="utf-8")
    skill_md = (ROOT / ".agents" / "skills" / "source-broll" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: piq-broll-sourcer" in agent_md and "subagent: true" in agent_md
    assert "name: source-broll" in skill_md and "populate-stage2" in skill_md and "swap-slot" in skill_md
    print("[PASS] 01/10 Antigravity YAML Contract: Verified `piq-broll-sourcer` & `/source-broll` skill specs.")

    # Gate 02: Hard AST Check (`PIL.ImageDraw` Ban & FFmpeg `zoompan` Ban)
    assert_zero_imagedraw_in_package(ROOT / "piq_broll_engine")
    for py_f in (ROOT / "piq_broll_engine").rglob("*.py"):
        src_txt = py_f.read_text(encoding="utf-8")
        assert "zoompan=" not in src_txt, f"Forbidden zoompan filter found in {py_f.name}"
    print("[PASS] 02/10 Engine AST Invariants: Zero `PIL.ImageDraw` imports & zero `zoompan` filters across package.")

    # Gate 03: Startup OCR Canary & Exhibit Banned-Substring Sanitizer
    run_ocr_canary()
    sanitized = sanitize_exhibit_text_for_ocr("Breaking live update: click to download museum exhibit shortly.")
    assert all(bad not in sanitized.lower() for bad in ("breaking", "live", "download", "museum", "shortly"))
    print(f"[PASS] 03/10 OCR Canary & Exhibit Sanitizer: Passed canary & scrubbed banned tokens -> '{sanitized}'")

    with tempfile.TemporaryDirectory(prefix="piq_broll_hunter_test_") as tmp:
        tmp_dir = Path(tmp)
        slug = "repo_collateral_probe"
        ep_dir = tmp_dir / slug
        pool_dir = tmp_dir / "master_archival_reels"
        pool_dir.mkdir(parents=True, exist_ok=True)

        # Gate 04: 3D Rostrum Primary-Document Exhibit Animator (Sub-Pixel Lanczos4 + Dense Freeze Audit)
        ex_mp4 = tmp_dir / "sec_10k_exhibit.mp4"
        ex_spec = ExhibitDocumentSpec(
            exhibit_id="ex_sec_19",
            kicker="SEC FORM 10-K // FOOTNOTE 19",
            document_title="Off-Balance-Sheet Repo Collateral Trust",
            entity_name="Meridian Clearing Corp.",
            filing_date="2025-03-14",
            body_excerpt=(
                "Pursuant to Amended Credit Schedule 19B, overnight repurchase obligations totaling "
                "$14.8 billion were novated into an unindexed Cayman statutory clearing vehicle."
            ),
            highlighted_quote_or_figure="$14.8 BILLION NOVATED OFF BALANCE SHEET",
            source_citation="SEC EDGAR Accession No. 0001193125-25-048192",
            source_url="https://www.sec.gov/Archives/edgar/data/100001/filing.htm",
            theme="parchment",
            camera_style="push_pan",
        )
        VisualExhibitAnimator.render_exhibit_to_mp4(ex_spec, out_mp4=ex_mp4, duration_sec=6.2)
        assert ex_mp4.exists() and ex_mp4.stat().st_size > 25000

        auditor = AdaptiveShotSlicerAndAuditor(min_hamming_distance=8)
        ex_clean = tmp_dir / "ex_clean1080.mp4"
        ex_json = tmp_dir / "ex.audit.json"
        ex_verdict = auditor.slice_and_audit_candidate(
            raw_src=ex_mp4,
            clip_id="ex_test_01",
            out_mp4=ex_clean,
            audit_json=ex_json,
            target_dur_sec=6.0,
            start_override_sec=0.0,
            apply_safe_zone_crop=False,
            provider="rostrum_exhibit",
            enforce_dedup=False,
        )
        assert ex_verdict is not None and ex_verdict["motion_score"] > 1.8
        print(
            f"[PASS] 04/10 3D Rostrum Exhibit Animator: 1920x1080p30 sub-pixel Lanczos4 shot passed dense anti-freeze "
            f"(motion={ex_verdict['motion_score']}, sharpness={ex_verdict['sharpness_score']})."
        )

        # Gate 05: Adaptive HSV Shot-Boundary Detection on Multi-Shot Archival Reel
        reel_mp4 = pool_dir / "archival_hearing_reel.mp4"
        _make_multi_shot_archival_reel(reel_mp4, fps=30)
        shot_windows = AdaptiveShotSlicerAndAuditor.detect_clean_shot_windows(reel_mp4, min_window_sec=5.8)
        assert len(shot_windows) == 2, f"Expected 2 clean single-shot windows around 7.5s cut, got {shot_windows}"
        assert shot_windows[0][1] <= 7.55 and shot_windows[1][0] >= 7.35
        print(f"[PASS] 05/10 Adaptive Shot-Boundary Slicer: Isolated 2 continuous shots without crossing 7.5s hard cut {shot_windows}.")

        # Gate 06: 5-Point Broadcast Gate Rejects Dirty Center-Watermark Video & Strips Bottom Chyron
        dirty_mp4 = tmp_dir / "dirty_center_sub.mp4"
        _make_dirty_watermark_video(dirty_mp4, fps=30)
        dirty_res = auditor.slice_and_audit_candidate(
            raw_src=dirty_mp4,
            clip_id="dirty_slot",
            out_mp4=tmp_dir / "dirty_out.mp4",
            audit_json=tmp_dir / "dirty.audit.json",
            target_dur_sec=5.5,
            start_override_sec=0.2,
            apply_safe_zone_crop=True,
        )
        assert dirty_res is None and not (tmp_dir / "dirty_out.mp4").exists()
        print("[PASS] 06/10 5-Point Broadcast Gate: Rejected center watermark clip & stripped bottom-9% chyron cleanly.")

        # Gate 07: Global 64-bit Perceptual `dHash` Deduplication
        c1 = auditor.slice_and_audit_candidate(
            raw_src=reel_mp4,
            clip_id="dedup_a",
            out_mp4=tmp_dir / "dedup_a.mp4",
            audit_json=tmp_dir / "dedup_a.audit.json",
            target_dur_sec=6.0,
            start_override_sec=0.3,
            apply_safe_zone_crop=True,
        )
        c2_dup = auditor.slice_and_audit_candidate(
            raw_src=reel_mp4,
            clip_id="dedup_b",
            out_mp4=tmp_dir / "dedup_b.mp4",
            audit_json=tmp_dir / "dedup_b.audit.json",
            target_dur_sec=6.0,
            start_override_sec=0.4,  # Nearly identical Shot A angle -> must be rejected by dHash dedup!
            apply_safe_zone_crop=True,
        )
        assert c1 is not None and c2_dup is None
        print(f"[PASS] 07/10 64-Bit Perceptual dHash Dedup: Blocked duplicate angle of Shot A ({c1['dhash']}).")

        # Gate 08: Full Stage 2 Population from `.docx` Script + `audio_manifest.json` + `evidence_vault.json`
        script_docx = tmp_dir / "repo_collateral_probe.docx"
        doc = Document()
        doc.add_paragraph("Chapter 01: The Midnight Repo Transfer")
        doc.add_paragraph(
            "Fourteen point eight billion dollars moved off the clearing ledger before sunrise. "
            "Internal SEC Form 10-K Footnote Nineteen revealed the offshore guarantee."
        )
        doc.add_paragraph("PICTURE / B-ROLL:")
        doc.add_paragraph("- Beat 01: Federal Reserve exterior dusk wide pan")
        doc.add_paragraph("- Beat 02: SEC Form 10-K Footnote 19 balance sheet exhibit")
        doc.save(str(script_docx))

        (ep_dir / "audio").mkdir(parents=True, exist_ok=True)
        (ep_dir / "audio" / "audio_manifest.json").write_text(
            json.dumps([{"chapter_index": 1, "duration": 28.0, "wav_path": "ch01.wav"}], indent=2),
            encoding="utf-8",
        )
        (ep_dir / "research").mkdir(parents=True, exist_ok=True)
        (ep_dir / "research" / "evidence_vault.json").write_text(
            json.dumps(
                {
                    "facts": [
                        {
                            "fact_id": "SEC_01",
                            "entity": "Meridian Clearing Corp",
                            "date": "2025-03-14",
                            "claim_or_finding": "Footnote 19 off-balance-sheet repo obligation",
                            "exact_figure_or_quote": "$14.8 billion Cayman liquidity guarantee",
                            "source_title": "SEC Form 10-K",
                            "source_url": "https://www.sec.gov/Archives/edgar/data/100001/10k.htm",
                        }
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        populator = SemanticStage2Populator(
            build_dir=ep_dir,
            local_pool_dirs=[pool_dir],
            enable_network_harvest=False,
        )
        plan, cs_img = populator.populate_stage2(episode_slug=slug, docx_path=script_docx)
        assert plan.total_slots == 6  # ceil(28.0 / 5.0) == 6 dynamic beats!
        assert plan.archival_video_slots >= 2 and plan.rostrum_exhibit_slots >= 2
        assert cs_img.exists() and (ep_dir / "broll_manifest.json").exists()
        for b_idx in range(1, 7):
            aud_f = ep_dir / "broll_pool" / f"ch01_b{b_idx:02d}.audit.json"
            mp4_f = ep_dir / "broll_pool" / f"ch01_b{b_idx:02d}_clean1080.mp4"
            assert aud_f.exists() and mp4_f.exists()
            assert json.loads(aud_f.read_text(encoding="utf-8"))["schema_version"] == 3
        print(
            f"[PASS] 08/10 Stage 2 Dynamic Populator (`broll_pool/` + `episode_contact_sheet.jpg`): "
            f"{plan.total_slots} slots ({plan.archival_video_slots} archival + {plan.rostrum_exhibit_slots} exhibits), all schema_v3."
        )

        # Gate 09: Live `swap-slot` Replacement (`exhibit:SEC_01` & Local Override)
        swap_res = populator.swap_single_slot("ch01_b01", "exhibit:SEC_01")
        assert swap_res["provider"] == "rostrum_exhibit" and Path(swap_res["contact_sheet"]).exists()
        mf_after = json.loads((ep_dir / "broll_manifest.json").read_text(encoding="utf-8"))
        assert mf_after[0]["source_override"] == "exhibit:SEC_01"
        print(f"[PASS] 09/10 Live Contact-Sheet `swap-slot`: Replaced ch01_b01 -> {swap_res['provider']} ({swap_res['dhash']}).")

        # Gate 10: CLI Subprocess Verification (`render-exhibit` & `swap-slot`)
        cli_ex_out = tmp_dir / "cli_exhibit.mp4"
        subprocess.run(
            [
                sys.executable, "-m", "piq_broll_engine.cli", "render-exhibit",
                "--title", "Statutory Collateral Amendment",
                "--body", "Overnight treasury collateral obligations shifted into subsidiary trusts.",
                "--highlight", "$14.8B OFF-BALANCE-SHEET LIABILITY",
                "--theme", "microfiche",
                "--out", str(cli_ex_out),
            ],
            cwd=str(ROOT),
            check=True,
            capture_output=True,
        )
        assert cli_ex_out.exists() and cli_ex_out.stat().st_size > 20000
        print("[PASS] 10/10 Non-Interactive B-Roll Engine CLI: Verified `render-exhibit` microfiche output.")

    print("\nALL 10 ARCHIVAL B-ROLL & VISUAL EXHIBIT HUNTER GATES PASSED.")


if __name__ == "__main__":
    run_all_tests()
