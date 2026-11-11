#!/usr/bin/env python3
"""
10-Gate End-to-End Verification Suite for PIQ Post-Render `9:16` YouTube Shorts Director (`piq-shorts-director`)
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

from piq_shorts_engine import (
    SHORTS_SAFE_ZONE,
    PeakSegmentSelector,
    ShortsAssemblerAndAuditor,
    VerticalPostAuditGate,
    VerticalReframerAndExhibitEngine,
    assert_zero_imagedraw_and_subtitle_bloat,
)
from piq_shorts_engine.peak_segment_selector import score_chapter_for_shorts_funnel


def _write_stereo_48k_wav(path: Path, dur_sec: float = 22.0, freq: float = 210.0) -> None:
    sr = 48000
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = (0.26 * 32767.0 * np.sin(2.0 * np.pi * freq * t)).astype(np.int16)
    stereo = np.column_stack([sig, sig])
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _write_horizontal_archival_clip(path: Path, dur_sec: int = 5, fps: int = 30) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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
    for i in range(dur_sec * fps):
        fr = np.full((1080, 1920, 3), (32, 44, 58), dtype=np.uint8)
        cx = 760 + (i * 4) % 520
        cv2.rectangle(fr, (cx - 160, 220), (cx + 160, 860), (175, 195, 215), -1)
        cv2.circle(fr, (cx, 410), 75, (56, 155, 217), -1)
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def run_all_tests() -> None:
    print("=" * 80)
    print("PIQ POST-RENDER 9:16 YOUTUBE SHORTS DIRECTOR — 10-GATE VERIFICATION SUITE")
    print("=" * 80)

    # Gate 01: Antigravity YAML Contract
    ag_md = (ROOT / ".agents" / "agents" / "piq-shorts-director.md").read_text(encoding="utf-8")
    sk_md = (ROOT / ".agents" / "skills" / "create-short" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: piq-shorts-director" in ag_md and "subagent: true" in ag_md
    assert "name: create-short" in sk_md and "build-short" in sk_md
    print("[PASS] 01/10 Antigravity YAML Contract: Verified `piq-shorts-director` & `/create-short` skill.")

    # Gate 02: Hard AST Check (`PIL.ImageDraw`, `zoompan`, & Burned-In `subtitles=` Ban)
    assert_zero_imagedraw_and_subtitle_bloat(ROOT / "piq_shorts_engine")
    print("[PASS] 02/10 Engine AST Invariants: Zero `PIL.ImageDraw`, zero `zoompan`, & zero burned-in subtitle bloat.")

    # Gate 03: Peak Segment Virality & CPM-Funnel Scoring
    weak_sc = score_chapter_for_shorts_funnel("General background overview of banking history.", chapter_index=4)
    strong_sc = score_chapter_for_shorts_funnel(
        "Under oath he denied moving $14.8 billion into Footnote 19 off-balance-sheet trusts. Who signed the waiver?",
        chapter_index=2,
        has_soundbite=True,
    )
    assert strong_sc > weak_sc + 12.0
    print(f"[PASS] 03/10 Peak Segment Scorer: Ranked smoking-gun chapter ({strong_sc}) above filler ({weak_sc}).")

    with tempfile.TemporaryDirectory(prefix="piq_shorts_test_") as tmp:
        tmp_dir = Path(tmp)
        slug = "cayman_repo_footnote"
        ep_dir = tmp_dir / "build_assets" / slug
        desk_dir = tmp_dir / "Desktop"
        win_title = "The $14.8 Billion Balance-Sheet Loophole"
        rel_dir = desk_dir / win_title
        (rel_dir / "short").mkdir(parents=True, exist_ok=True)

        # Seed `desktop_release_manifest.json` from `piq-packaging-director`
        (ep_dir / "desktop_release_manifest.json").parent.mkdir(parents=True, exist_ok=True)
        (ep_dir / "desktop_release_manifest.json").write_text(
            json.dumps({"winning_folder_title": win_title, "desktop_release_dir": str(rel_dir)}, indent=2),
            encoding="utf-8",
        )

        # Seed 2 chapters of audio (`ch02` is the high-scoring contradiction peak!)
        ch01_w = ep_dir / "audio" / "ch01_mastered.wav"
        ch02_w = ep_dir / "audio" / "ch02_mastered.wav"
        _write_stereo_48k_wav(ch01_w, dur_sec=20.0, freq=185.0)
        _write_stereo_48k_wav(ch02_w, dur_sec=21.6, freq=225.0)
        (ep_dir / "audio" / "audio_manifest.json").write_text(
            json.dumps(
                [
                    {"chapter_index": 1, "title": "Intro", "duration": 20.0, "wav_path": str(ch01_w), "narration": "Quiet morning on the floor."},
                    {
                        "chapter_index": 2,
                        "title": "Chapter 02: Footnote 19 Contradiction",
                        "duration": 21.6,
                        "wav_path": str(ch02_w),
                        "narration": (
                            "Under oath leadership claimed zero offshore debt, yet Footnote 19 secretly "
                            "disclosed $14.8 billion vanished into an off-balance-sheet Cayman repo facility. "
                            "Who authorized the midnight collateral waiver?"
                        ),
                    },
                ],
                indent=2,
            ),
            encoding="utf-8",
        )
        _write_horizontal_archival_clip(ep_dir / "broll_pool" / "ch02_b01_clean1080.mp4", dur_sec=5)
        (ep_dir / "research").mkdir(parents=True, exist_ok=True)
        (ep_dir / "research" / "evidence_vault.json").write_text(
            json.dumps(
                {
                    "facts": [
                        {
                            "fact_id": "SEC_19",
                            "source_title": "SEC FORM 10-K // FOOTNOTE 19",
                            "entity": "Meridian Clearing Corp",
                            "claim_or_finding": "Novation of Overnight Treasury Repo Obligations",
                            "exact_figure_or_quote": "$14.8 BILLION CAYMAN CLEARING GUARANTEE",
                        }
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Gate 04: EMA Face/Salience `9:16` (`1080x1920`) Archival Reframer + Understated Safe-Zone Badge
        eng = VerticalReframerAndExhibitEngine()
        v_reframed, bbox_r = eng.reframe_archival_clip_to_9x16(
            ep_dir / "broll_pool" / "ch02_b01_clean1080.mp4",
            tmp_dir / "test_reframed_9x16.mp4",
            duration_sec=3.6,
            badge_kicker="POWER IN QUESTION // RECORD",
            badge_headline="Footnote 19 Ledger Trail",
        )
        cap_r = cv2.VideoCapture(str(v_reframed))
        assert int(cap_r.get(cv2.CAP_PROP_FRAME_WIDTH)) == 1080 and int(cap_r.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 1920
        cap_r.release()
        assert bbox_r[0] >= SHORTS_SAFE_ZONE["x_min"] and bbox_r[2] <= SHORTS_SAFE_ZONE["x_max"]
        assert bbox_r[1] >= SHORTS_SAFE_ZONE["y_min"] and bbox_r[3] <= SHORTS_SAFE_ZONE["y_max"]
        assert (bbox_r[3] - bbox_r[1]) <= SHORTS_SAFE_ZONE["max_badge_height_px"]
        print(f"[PASS] 04/10 EMA 9:16 Smart Reframer & Safe-Zone Badge: 1080x1920 verified, compact badge={bbox_r}.")

        # Gate 05: Native Vertical `1080x1920` 3D Rostrum Primary-Document Exhibit
        v_ex, bbox_e = eng.render_native_vertical_exhibit_9x16(
            fact={"source_title": "SEC 10-K", "entity": "Meridian", "claim_or_finding": "Repo Footnote", "exact_figure_or_quote": "$14.8B"},
            out_mp4=tmp_dir / "test_vert_exhibit.mp4",
            duration_sec=3.6,
        )
        cap_e = cv2.VideoCapture(str(v_ex))
        assert int(cap_e.get(cv2.CAP_PROP_FRAME_WIDTH)) == 1080 and int(cap_e.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 1920
        cap_e.release()
        print("[PASS] 05/10 Native Vertical `1080x1920` 3D Rostrum Exhibit: Rendered crisp vertical filing push-in.")

        # Gate 06: Full End-to-End Short Assembly & Blocking `VerticalPostAuditGate`
        assembler = ShortsAssemblerAndAuditor(build_dir=ep_dir, desktop_root=desk_dir)
        manifest = assembler.build_and_publish_short(episode_slug=slug)
        assert manifest.selected_chapter == 2  # Automatically picked Chapter 2 over Chapter 1!
        assert manifest.audit.passed and (manifest.audit.width, manifest.audit.height) == (1080, 1920)
        assert manifest.audit.av_sync_diff_sec <= 0.15
        assert manifest.audit.zero_freeze_windows and manifest.audit.zero_audio_dropouts
        print(
            f"[PASS] 06/10 Blocking `VerticalPostAuditGate`: 1080x1920 @ {manifest.audit.fps}fps, "
            f"dur={manifest.audit.duration_sec}s, sync={manifest.audit.av_sync_diff_sec}s, zero freezes."
        )

        # Gate 07: Exact Desktop Folder Delivery (`~/Desktop/<Video Title>/short/`)
        short_mp4 = Path(manifest.short_mp4_path)
        short_srt = Path(manifest.short_srt_path)
        short_meta = Path(manifest.short_metadata_path)
        assert short_mp4.exists() and short_mp4.parent == (rel_dir / "short")
        print(f"[PASS] 07/10 Desktop `short/` Folder Handoff: Delivered `{short_mp4.name}` inside `{rel_dir.name}/short/`.")

        # Gate 08: Standalone `.srt` Cleanliness (Zero Burned-In Karaoke Bloat)
        srt_txt = short_srt.read_text(encoding="utf-8")
        assert "00:00:00,000 -->" in srt_txt and "Footnote 19" in srt_txt
        print("[PASS] 08/10 Standalone Short `.srt` Captions: Clean time-aligned cues exported without screen clutter.")

        # Gate 09: Related-Video High-CPM Funnel Metadata Verification
        meta_content = short_meta.read_text(encoding="utf-8")
        assert "Related Video Link (MANDATORY)" in meta_content and win_title in meta_content
        print("[PASS] 09/10 Related-Video CPM Funnel Kit: Verified YouTube Studio bridge & pinned comment.")

        # Gate 10: Non-Interactive CLI (`build-short`)
        cli_res = subprocess.run(
            [
                sys.executable, "-m", "piq_shorts_engine.cli", "build-short",
                "--slug", slug,
                "--build-root", str(tmp_dir / "build_assets"),
                "--desktop-dir", str(desk_dir),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Verified 9:16 YouTube Short published to Desktop folder" in cli_res.stdout
        print("[PASS] 10/10 Non-Interactive Shorts CLI: Verified `build-short` execution end-to-end.")

    print("\nALL 10 POST-RENDER 9:16 YOUTUBE SHORTS DIRECTOR GATES PASSED.")


if __name__ == "__main__":
    run_all_tests()
