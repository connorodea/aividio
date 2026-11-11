#!/usr/bin/env python3
"""
10-Gate End-to-End Verification Suite for PIQ High-CPM Packaging Director (`piq-packaging-director`)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piq_packaging_engine import (
    AdaptiveThumbnailCompositor,
    DesktopReleaseBundler,
    HighCPMMetadataEngineer,
    assert_zero_imagedraw_in_packaging,
)
from piq_packaging_engine.desktop_release_bundler import sanitize_desktop_folder_name


def _write_sample_episode_clip(path: Path) -> None:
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
        fr = np.full((1080, 1920, 3), (34, 46, 62), dtype=np.uint8)
        # Sharp architectural pillars on right side for high Laplacian & contrast score
        for px in range(980, 1820, 140):
            cv2.rectangle(fr, (px, 160), (px + 72, 920), (195, 210, 225), -1)
        cv2.circle(fr, (1380 + (i % 20), 420), 110, (56, 155, 217), 5)
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def run_all_tests() -> None:
    print("=" * 80)
    print("PIQ HIGH-CPM PACKAGING DIRECTOR & DESKTOP BUNDLER — 10-GATE SUITE")
    print("=" * 80)

    # Gate 01: Antigravity Subagent & Skill YAML Verification
    ag_md = (ROOT / ".agents" / "agents" / "piq-packaging-director.md").read_text(encoding="utf-8")
    sk_md = (ROOT / ".agents" / "skills" / "package" / "SKILL.md").read_text(encoding="utf-8")
    assert "name: piq-packaging-director" in ag_md and "subagent: true" in ag_md
    assert "name: package" in sk_md and "bundle-release" in sk_md
    print("[PASS] 01/10 Antigravity YAML Contract: Verified `piq-packaging-director` & `/package` skill.")

    # Gate 02: Hard AST Check (`PIL.ImageDraw` Ban)
    assert_zero_imagedraw_in_packaging(ROOT / "piq_packaging_engine")
    print("[PASS] 02/10 Engine AST Invariants: Zero `PIL.ImageDraw` imports across `piq_packaging_engine`.")

    with tempfile.TemporaryDirectory(prefix="piq_pkg_test_") as tmp:
        tmp_dir = Path(tmp)
        slug = "cayman_repo_footnote"
        ep_dir = tmp_dir / "build_assets" / slug
        desk_dir = tmp_dir / "Desktop"

        # Seed episode clip so Tier 2 Hero-Frame Extractor proves clip fallback when offline!
        _write_sample_episode_clip(ep_dir / "broll_pool" / "ch01_b01_clean1080.mp4")
        master_mp4 = ep_dir / f"{slug}_Master_1080p.mp4"
        _write_sample_episode_clip(master_mp4)
        (ep_dir / "PowerInQuestion_Full_Episode_YouTube_CC.srt").write_text(
            "1\n00:00:00,000 --> 00:00:04,200\nFourteen point eight billion dollars vanished overnight.\n",
            encoding="utf-8",
        )

        # Seed `audio_manifest.json`, `director_blueprint.json`, and `evidence_vault.json`
        (ep_dir / "audio").mkdir(parents=True, exist_ok=True)
        (ep_dir / "audio" / "audio_manifest.json").write_text(
            json.dumps(
                [
                    {"chapter_index": 1, "duration": 112.4, "title": "Chapter 01: The Midnight Wire"},
                    {"chapter_index": 2, "duration": 168.0, "title": "Chapter 02: Footnote 19 Explained"},
                    {"chapter_index": 3, "duration": 205.6, "title": "Chapter 03: Who Signed the Waiver"},
                    {"chapter_index": 4, "duration": 194.0, "title": "Chapter 04: The Pension Fallout"},
                ],
                indent=2,
            ),
            encoding="utf-8",
        )
        (ep_dir / "research").mkdir(parents=True, exist_ok=True)
        (ep_dir / "research" / "evidence_vault.json").write_text(
            json.dumps(
                {
                    "investigation_topic": "Meridian Clearing Corp Cayman Repo Footnote",
                    "high_cpm_thesis_angle": "How $14.8 billion in overnight repo liabilities moved off public 10-K balance sheets.",
                    "facts": [
                        {
                            "fact_id": "SEC_01",
                            "entity": "Meridian Clearing Corp",
                            "source_title": "SEC Form 10-K Footnote 19",
                            "exact_figure_or_quote": "$14.8 billion liquidity facility",
                            "source_url": "https://www.sec.gov/Archives/edgar/data/100001/10k.htm",
                        }
                    ],
                    "contradictions": [
                        {
                            "pair_id": "CONTRA_01",
                            "public_speaker": "CFO Arthur Vance",
                            "public_claim": "Zero offshore repo debt",
                            "documented_reality": "$14.8B Cayman guarantee",
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Gate 03: Tier 2 Episode Clip Hero-Frame Extraction When Offline
        comp = AdaptiveThumbnailCompositor(ep_dir, enable_network=False)
        plates = comp.acquire_adaptive_hero_plates("Meridian Clearing Corp", count=3)
        assert plates[0][1] == "episode_clip_hero_frame" and plates[0][0].shape == (1080, 1920, 3)
        print("[PASS] 03/10 Tier 2 Adaptive Clip Fallback: Extracted 1920x1080 hero frame directly from episode clip.")

        # Gate 04: Full Desktop Master Release Bundle Execution
        bundler = DesktopReleaseBundler(build_dir=ep_dir, desktop_root=desk_dir, enable_network=False)
        manifest = bundler.bundle_episode_to_desktop(episode_slug=slug, master_mp4_override=master_mp4)
        rel_dir = Path(manifest.desktop_release_dir)
        assert rel_dir.exists() and rel_dir.parent == desk_dir
        assert sanitize_desktop_folder_name("The $14.8B: Test/Title?") == "The $14.8B - Test - Title -"
        print(f"[PASS] 04/10 Desktop Folder Naming & Creation: `{rel_dir.name}` created on Desktop.")

        # Gate 05: All 3 A/B/C Thumbnails Strictly `1920x1080` & `< 1.95 MB` + Timestamp Corner Clear
        assert len(manifest.variants) == 3
        for v in manifest.variants:
            tp = rel_dir / "thumbnails" / v.thumbnail_filename
            img = cv2.imread(str(tp))
            assert img is not None and img.shape == (1080, 1920, 3)
            assert 15_000 < v.thumbnail_bytes <= 1_950_000
            assert v.bottom_right_timestamp_clear is True
            assert v.mobile_contrast_score >= 12.0
        print(
            f"[PASS] 05/10 A/B/C 1080p (<2MB) Thumbnails & Mobile Squint Gate: "
            f"Sizes={[v.thumbnail_bytes for v in manifest.variants]} bytes."
        )

        # Gate 06: Dark + Light YouTube Feed Preview Sheet (`packaging_preview_sheet.jpg`)
        prev_img = cv2.imread(manifest.preview_sheet_path)
        assert prev_img is not None and prev_img.shape[1] > 1200 and prev_img.shape[0] > 700
        print(f"[PASS] 06/10 Dark/Light YouTube Feed Preview Sheet: Verified {prev_img.shape[1]}x{prev_img.shape[0]} mockup.")

        # Gate 07: Exact `00:00` Ascending YouTube Video Chapters Calculation
        desc_txt = (rel_dir / "metadata" / "youtube_description_and_chapters.txt").read_text(encoding="utf-8")
        assert "00:00 The Midnight Wire" in desc_txt
        assert "01:52 Footnote 19 Explained" in desc_txt  # round(112.4) = 112s = 01:52
        assert "04:40 Who Signed the Waiver" in desc_txt  # round(280.4) = 280s = 04:40
        print("[PASS] 07/10 Cumulative `00:00` Curiosity Chapters: Exact timestamps verified from `audio_manifest.json`.")

        # Gate 08: High-CPM Auction Keywords, Green-Icon Safety & Pinned Primary-Sources Comment
        pinned_txt = (rel_dir / "metadata" / "pinned_primary_sources_comment.txt").read_text(encoding="utf-8")
        assert "https://www.sec.gov/Archives/edgar/data/100001/10k.htm" in pinned_txt
        assert manifest.audit.passed and manifest.audit.green_icon_safe and manifest.audit.high_cpm_keyword_hits >= 4
        print(
            f"[PASS] 08/10 High-CPM Metadata & Pinned Sources Comment: "
            f"Diversity={manifest.audit.title_diversity_score}, CPM hits={manifest.audit.high_cpm_keyword_hits}."
        )

        # Gate 09: Master MP4, Standalone `.srt`, and `short/` Subfolder Consolidated in Desktop Folder
        assert (rel_dir / f"{rel_dir.name} - Master 1080p.mp4").exists()
        assert (rel_dir / f"{rel_dir.name} - YouTube CC.srt").exists()
        assert (rel_dir / "short").is_dir()
        print("[PASS] 09/10 Complete Desktop Bundle Integrity: Master MP4, CC `.srt`, `thumbnails/`, `metadata/`, & `short/` ready.")

        # Gate 10: Non-Interactive CLI Execution (`bundle-release`)
        cli_run = subprocess.run(
            [
                sys.executable, "-m", "piq_packaging_engine.cli", "bundle-release",
                "--slug", slug,
                "--build-root", str(tmp_dir / "build_assets"),
                "--desktop-dir", str(desk_dir),
                "--offline",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Complete Episode Release Packaged to Desktop" in cli_run.stdout
        print("[PASS] 10/10 Non-Interactive Packaging CLI: Verified `bundle-release` end-to-end.")

    print("\nALL 10 HIGH-CPM PACKAGING DIRECTOR & DESKTOP BUNDLER GATES PASSED.")


if __name__ == "__main__":
    run_all_tests()
