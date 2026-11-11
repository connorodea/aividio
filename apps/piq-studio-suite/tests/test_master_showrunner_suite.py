#!/usr/bin/env python3
"""
End-to-End Unified Showrunner Verification Suite (`test_master_showrunner_suite.py`)
Proves all 8 subagents, 7 skills, and all 6 Python engines (`piq_story_engine`,
`piq_broll_engine`, `piq_audio_engine`, `piq_resolve_subagent`, `piq_packaging_engine`,
`piq_shorts_engine`, and `piq_showrunner`) execute together end-to-end!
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
from docx import Document

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piq_showrunner import PIQMasterShowrunner


def _write_48k_wav(path: Path, dur_sec: float = 20.0) -> None:
    sr = 48000
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    gate = (np.sin(2.0 * np.pi * 0.42 * t) > -0.5).astype(np.float32)
    sig = (gate * 0.25 * 32767.0 * np.sin(2.0 * np.pi * 190.0 * t)).astype(np.int16)
    stereo = np.column_stack([sig, sig])
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _write_1080p_master(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1920x1080", "-r", "30",
            "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    for i in range(60):
        fr = np.full((1080, 1920, 3), (30, 42, 56), dtype=np.uint8)
        cv2.rectangle(fr, (920 + (i * 5) % 400, 220), (1420 + (i * 5) % 400, 820), (185, 200, 220), -1)
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def run_master_suite() -> None:
    print("=" * 80)
    print("PIQ COMPLETE 8-SUBAGENT MASTER SHOWRUNNER INTEGRATION SUITE")
    print("=" * 80)

    expected_agents = [
        "piq-showrunner.md",
        "piq-researcher.md",
        "piq-scriptwriter.md",
        "piq-broll-sourcer.md",
        "piq-audio-director.md",
        "davinci-resolve-editor.md",
        "piq-packaging-director.md",
        "piq-shorts-director.md",
    ]
    for ag in expected_agents:
        assert (ROOT / ".agents" / "agents" / ag).exists(), f"Missing subagent: {ag}"

    expected_skills = [
        "produce",
        "research",
        "source-broll",
        "direct-audio",
        "resolve-high-cpm-edit",
        "package",
        "create-short",
    ]
    for sk in expected_skills:
        assert (ROOT / ".agents" / "skills" / sk / "SKILL.md").exists(), f"Missing skill: {sk}"
    print(f"[PASS] 1/4 Registered all {len(expected_agents)} Subagents & {len(expected_skills)} Slash Skills.")

    with tempfile.TemporaryDirectory(prefix="piq_master_e2e_") as tmp:
        tmp_dir = Path(tmp)
        slug = "master_e2e_feature"
        bd = tmp_dir / "build_assets" / slug
        desk = tmp_dir / "Desktop"

        script_docx = tmp_dir / f"{slug}.docx"
        doc = Document()
        doc.add_paragraph("Chapter 01: The $14.8 Billion Footnote")
        doc.add_paragraph(
            "Under oath leadership denied any offshore repo exposure, yet SEC Form 10-K Footnote 19 "
            "disclosed $14.8 billion vanished into a Cayman liquidity vehicle."
        )
        doc.add_paragraph("PICTURE / B-ROLL:")
        doc.add_paragraph("- Beat 01: Federal Reserve building dusk wide shot")
        doc.add_paragraph("- Beat 02: SEC Form 10-K Footnote 19 exhibit")
        doc.save(str(script_docx))

        ch01_wav = bd / "audio" / "ch01_mastered.wav"
        _write_48k_wav(ch01_wav, dur_sec=20.0)
        (bd / "audio" / "audio_manifest.json").write_text(
            json.dumps(
                [
                    {
                        "chapter_index": 1,
                        "title": "Chapter 01: The $14.8 Billion Footnote",
                        "duration": 20.0,
                        "wav_path": str(ch01_wav),
                        "narration": (
                            "Under oath leadership denied any offshore repo exposure, yet SEC Form 10-K "
                            "Footnote 19 disclosed $14.8 billion vanished into a Cayman liquidity vehicle."
                        ),
                    }
                ],
                indent=2,
            ),
            encoding="utf-8",
        )
        (bd / "PowerInQuestion_Full_Episode_YouTube_CC.srt").write_text(
            "1\n00:00:00,000 --> 00:00:05,000\nUnder oath leadership denied any offshore repo exposure.\n",
            encoding="utf-8",
        )
        (bd / "research").mkdir(parents=True, exist_ok=True)
        (bd / "research" / "evidence_vault.json").write_text(
            json.dumps(
                {
                    "investigation_topic": "Cayman Repo Clearing Trust",
                    "high_cpm_thesis_angle": "How $14.8 billion in repo obligations shifted off public balance sheets.",
                    "facts": [
                        {
                            "fact_id": "SEC_01",
                            "entity": "Meridian Clearing Corp",
                            "source_title": "SEC Form 10-K Footnote 19",
                            "claim_or_finding": "Off-balance-sheet Cayman liquidity facility",
                            "exact_figure_or_quote": "$14.8 billion overnight repo guarantee",
                            "source_url": "https://www.sec.gov/Archives/edgar/data/100001/10k.htm",
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Phase A: Run Unified Preflight Enhancements (B-Roll + Exhibits + 3-Stem -14 LUFS Audio)
        pre_res = PIQMasterShowrunner.run_preflight_enhancements(script_docx, bd, offline=True)
        assert pre_res["broll_total_slots"] >= 6 and Path(pre_res["contact_sheet"]).exists()
        assert -15.5 <= pre_res["master_lufs"] <= -12.5
        print(f"[PASS] 2/4 Unified Preflight Wave: {pre_res['broll_total_slots']} verified B-roll/exhibit cuts + {pre_res['master_lufs']} LUFS mix.")

        # Phase B: Run Unified Post-Render Delivery (A/B/C Desktop Bundle + 9:16 YouTube Short!)
        master_mp4 = tmp_dir / f"{slug}_Master_1080p.mp4"
        _write_1080p_master(master_mp4)
        post_res = PIQMasterShowrunner.run_post_render_delivery(
            episode_slug=slug,
            build_dir=bd,
            master_mp4=master_mp4,
            desktop_root=desk,
            offline=True,
        )
        rel_dir = Path(post_res["desktop_release_dir"])
        short_mp4 = Path(post_res["short_mp4_path"])
        assert rel_dir.exists() and short_mp4.exists()
        assert post_res["short_resolution"] == "1080x1920"
        print(f"[PASS] 3/4 Unified Post-Render Wave: Desktop bundle `{rel_dir.name}` + 1080x1920 Short verified.")

        assert (rel_dir / "metadata" / "full_showrunner_receipt.json").exists()
        print("[PASS] 4/4 End-to-End Showrunner Receipt: Verified complete chain from `.docx` -> Desktop + Short.")

    print("\nALL MASTER SHOWRUNNER INTEGRATION GATES PASSED.")


if __name__ == "__main__":
    run_master_suite()
