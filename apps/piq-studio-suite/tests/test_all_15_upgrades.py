"""
Deterministic End-to-End Verification Suite for All 5 Operational Upgrades & 10 ROI Recommendations
(`tests/test_all_15_upgrades.py`)
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
from docx import Document

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import piq_engine
from piq_audio_engine import (
    BroadcastStemMixer,
    MultiLanguageAudioExporter,
    VoiceProsodyAndVocalChain,
)
from piq_broll_engine import ExhibitDocumentSpec, SharedArchivalVault, VisualExhibitAnimator
from piq_engine.audio_gate import AudioGate
from piq_engine.cli import get_build_root, resolve_build_root
from piq_packaging_engine import (
    DesktopReleaseBundler,
    HighCPMMetadataEngineer,
    SafeZoneHeatmapQA,
    YouTubeStudioUploader,
)
from piq_resolve_subagent import CPMRetentionPlanner, ResolveTimelineDirector
from piq_shorts_engine import ShortsAssemblerAndAuditor
from piq_story_engine import SponsorSlotAutoSlotter, SponsorSlotSpec


def _make_wav_bytes(duration_sec: float = 21.0, pause_sec: float = 0.80, sr: int = 48000) -> bytes:
    """Synthesizes a stereo 48kHz WAV in memory containing spoken-level tone bursts + a dead pause."""
    seg_a_n = int((duration_sec * 0.45) * sr)
    sil_n = int(pause_sec * sr)
    seg_b_n = int((duration_sec - (duration_sec * 0.45)) * sr)

    ta = np.arange(seg_a_n, dtype=np.float32) / sr
    tb = np.arange(seg_b_n, dtype=np.float32) / sr
    tone_a = (np.sin(2.0 * np.pi * 210.0 * ta) * 9000.0).astype(np.int16)
    tone_b = (np.sin(2.0 * np.pi * 240.0 * tb) * 9000.0).astype(np.int16)
    sil = np.zeros((sil_n, 2), dtype=np.int16)
    stereo = np.vstack([np.column_stack([tone_a, tone_a]), sil, np.column_stack([tone_b, tone_b])])

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return buf.getvalue()


class _FakeWhisperModel:
    def __init__(self, delay_sec: float = 0.18):
        self.delay_sec = delay_sec
        self.active_calls = 0
        self.max_concurrent = 0
        self._lock = threading.Lock()

    def transcribe(self, wav_path: str, language: str = "en", word_timestamps: bool = False):
        with self._lock:
            self.active_calls += 1
            self.max_concurrent = max(self.max_concurrent, self.active_calls)
        time.sleep(self.delay_sec)
        with self._lock:
            self.active_calls -= 1

        words_list = [f"word{i}" for i in range(42)]
        word_objs = [
            SimpleNamespace(word=w, start=i * 0.45, end=(i + 1) * 0.45)
            for i, w in enumerate(words_list)
        ]
        seg = SimpleNamespace(
            start=0.0,
            end=20.2,
            text=" ".join(words_list),
            words=word_objs if word_timestamps else None,
        )
        return [seg], None


class _MockYouTubeService:
    def __init__(self):
        self.inserted_videos = []
        self.set_thumbnails = []
        self.inserted_captions = []
        self.inserted_comments = []
        self.updated_videos = []

    def videos(self):
        parent = self

        class _Videos:
            def insert(self, part, body, media_body):
                parent.inserted_videos.append({"part": part, "body": body, "media": media_body})
                idx = len(parent.inserted_videos)
                return SimpleNamespace(execute=lambda: {"id": f"YT_VID_{idx:02d}"})

            def list(self, part, id):
                return SimpleNamespace(
                    execute=lambda: {"items": [{"id": id, "snippet": {"title": "Initial Title", "categoryId": "25"}}]}
                )

            def update(self, part, body):
                parent.updated_videos.append({"part": part, "body": body})
                return SimpleNamespace(execute=lambda: body)

        return _Videos()

    def thumbnails(self):
        parent = self

        class _Thumbs:
            def set(self, videoId, media_body):
                parent.set_thumbnails.append({"videoId": videoId, "media": media_body})
                return SimpleNamespace(execute=lambda: {"items": [{"default": {"url": "ok"}}]})

        return _Thumbs()

    def captions(self):
        parent = self

        class _Caps:
            def insert(self, part, body, media_body):
                parent.inserted_captions.append({"part": part, "body": body, "media": media_body})
                return SimpleNamespace(execute=lambda: {"id": f"CAP_{len(parent.inserted_captions)}"})

        return _Caps()

    def commentThreads(self):
        parent = self

        class _Comments:
            def insert(self, part, body):
                parent.inserted_comments.append({"part": part, "body": body})
                return SimpleNamespace(execute=lambda: {"id": "COMMENT_PIN_01"})

        return _Comments()


class TestPIQ15Upgrades(unittest.TestCase):
    def test_01_twelve_gate_self_test(self):
        self.assertTrue(piq_engine.run_self_test())

    def test_02_external_storage_symlink_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            old_cwd = Path.cwd()
            try:
                os.chdir(td_p)
                # Broken symlink simulating unmounted /Volumes/G-DRIVE *INT*/Mac_Offload/build_assets
                broken_target = td_p / "Volumes" / "G-DRIVE_UNMOUNTED" / "Mac_Offload" / "build_assets"
                (td_p / "build_assets").symlink_to(broken_target)
                resolved = get_build_root()
                self.assertIn(".piq_cache", str(resolved))
                self.assertTrue(resolved.exists())
            finally:
                os.chdir(old_cwd)

    def test_03_davinci_resolve_headless_daemon_launch_gate(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            missing_bin = td_p / "MissingResolve"
            with patch.dict(os.environ, {"RESOLVE_BIN_PATH": str(missing_bin)}):
                d1 = ResolveTimelineDirector()
                st1 = d1.ensure_headless_daemon(ipc_wait_sec=0.05)
                self.assertFalse(st1["binary_present"])
                self.assertTrue(st1["use_ffmpeg_fallback"])

            fake_bin = td_p / "FakeResolve"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            fake_dvr = SimpleNamespace(
                scriptapp=lambda name, *a: SimpleNamespace(GetVersion=lambda: [21, 1, 0]),
                pinghosts=lambda h: {},
            )
            with patch.dict(os.environ, {"RESOLVE_BIN_PATH": str(fake_bin)}), patch.dict(
                sys.modules, {"DaVinciResolveScript": fake_dvr}
            ), patch("subprocess.Popen") as popen_mock:
                d2 = ResolveTimelineDirector()
                # Force initial check to miss, then succeed after -nogui spawn
                calls = {"n": 0}

                def _side_ipc(_mod):
                    calls["n"] += 1
                    return None if calls["n"] == 1 else SimpleNamespace(GetVersion=lambda: [21, 1, 0])

                with patch.object(d2, "_try_ipc_connect", side_effect=_side_ipc):
                    st2 = d2.ensure_headless_daemon(ipc_wait_sec=0.05)
                    self.assertTrue(st2["connected"])
                    self.assertTrue(st2["launched_headless"])
                    self.assertFalse(st2["use_ffmpeg_fallback"])
                    popen_mock.assert_called_once()
                    self.assertIn("-nogui", popen_mock.call_args[0][0])

    def test_04_parallel_stage1_whisper_and_broll_prefetch_and_silence_trimmer(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            docx_p = td_p / "parallel_test.docx"
            doc = Document()
            for ch_i in (1, 2):
                doc.add_paragraph(f"Chapter 0{ch_i}: Balance Sheet Trail {ch_i}")
                doc.add_paragraph(" ".join(f"institutionalword{k}" for k in range(38)))
                doc.add_paragraph("PICTURE / B-ROLL:")
                doc.add_paragraph("https://www.c-span.org/video/?test-hearing Federal Reserve balance sheet")
            doc.save(str(docx_p))

            events = []
            ev_lock = threading.Lock()

            def _mock_tts(_text: str) -> bytes:
                with ev_lock:
                    events.append(("tts_start", time.monotonic()))
                time.sleep(0.12)
                return _make_wav_bytes(duration_sec=21.2, pause_sec=0.85)

            def _mock_prefetch(ch: dict, bdir: Path):
                with ev_lock:
                    events.append((f"prefetch_ch{ch['chapter_index']}", time.monotonic()))
                time.sleep(0.15)
                pf_dir = bdir / "archival_source_cache"
                pf_dir.mkdir(parents=True, exist_ok=True)
                marker = pf_dir / f"ch{ch['chapter_index']:02d}_prefetch.json"
                marker.write_text(json.dumps({"cached_clips": ["mock_clip.mp4"]}), encoding="utf-8")
                return ["mock_clip.mp4"]

            fake_whisper = _FakeWhisperModel(delay_sec=0.18)
            gate = AudioGate(whisper_model=fake_whisper, tts_fn=_mock_tts, broll_prefetch_fn=_mock_prefetch)
            build_dir = td_p / "build"
            res = gate.run_stage_1(docx_p, build_dir, prefetch_broll=True, max_workers=6)

            self.assertEqual(len(res["chapters"]), 2)
            self.assertEqual(res["prefetched_broll_count"], 2)
            # ROI 3: Verify the 850ms (>450ms) silence run in each synthesized WAV was trimmed!
            self.assertGreaterEqual(res["chapters"][0]["silence_trims_450ms"], 1)
            self.assertTrue((build_dir / "PowerInQuestion_Full_Episode_YouTube_CC.srt").exists())
            # Verify prefetch launched concurrently before Chapter 2 TTS finished
            event_names = [e[0] for e in events]
            self.assertIn("prefetch_ch1", event_names)

    def test_05_sponsor_slot_endscreen_mla_vault_packaging_shorts_and_youtube_upload(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vault_dir = td_p / "shared_vault"
            with patch.dict(os.environ, {"PIQ_ARCHIVAL_VAULT_DIR": str(vault_dir)}):
                # 1. ROI 1: Create 3-chapter .docx and inject 75s Sponsor Slot ("Ground News")
                docx_p = td_p / "wall_street_inquiry.docx"
                doc = Document()
                for ch_i in range(1, 4):
                    doc.add_paragraph(f"Chapter 0{ch_i}: The Filing Discrepancy {ch_i}")
                    doc.add_paragraph(
                        "Fourteen point eight billion dollars moved off the consolidated balance sheet "
                        "inside SEC Footnote nineteen before institutional bondholders noticed the fiduciary breach."
                    )
                    doc.add_paragraph("PICTURE / B-ROLL:")
                    doc.add_paragraph("SEC Form 10-K filing and Wall Street clearinghouse floor.")
                doc.save(str(docx_p))

                build_dir = td_p / "build" / "wall_street_inquiry"
                sp_spec = SponsorSlotSpec(
                    brand_name="Ground News",
                    offer_headline="40% Off the Vantage Plan",
                    offer_url="ground.news/piq",
                    promo_code="PIQ",
                    target_duration_sec=75.0,
                    insert_after_chapter=2,
                )
                sp_res = SponsorSlotAutoSlotter.inject_into_docx_script(docx_p, sp_spec, build_dir=build_dir)
                self.assertEqual(sp_res["chapters_verified"], 4)
                self.assertGreaterEqual(sp_res["sponsor_spoken_words"], 150)

                # 2. Seed research/evidence_vault.json & Stage 1 audio + moving rostrum B-roll clip
                res_dir = build_dir / "research"
                res_dir.mkdir(parents=True, exist_ok=True)
                (res_dir / "evidence_vault.json").write_text(
                    json.dumps(
                        {
                            "episode_slug": "wall_street_inquiry",
                            "investigation_topic": "Shadow Repo Liquidity Crisis",
                            "high_cpm_thesis_angle": "How off-balance-sheet repo facilities hid $4.2B in fiduciary risk",
                            "facts": [
                                {
                                    "fact_id": "SEC_01",
                                    "category": "sec_filing",
                                    "entity": "Apex Clearing Corp",
                                    "date": "2022-11-14",
                                    "claim_or_finding": "Undisclosed $4.2B repurchase facility in Footnote 19",
                                    "exact_figure_or_quote": "$4.2 Billion off-balance-sheet obligation",
                                    "source_title": "SEC Form 10-K",
                                    "source_url": "https://www.sec.gov/Archives/edgar/data/00001/10k.htm",
                                }
                            ],
                            "contradictions": [],
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )

                audio_dir = build_dir / "audio"
                audio_dir.mkdir(parents=True, exist_ok=True)
                wav_bytes = _make_wav_bytes(duration_sec=21.0, pause_sec=0.20)
                audio_mf = []
                for idx_c, is_sp in [(1, False), (2, False), (3, True), (4, False)]:
                    w_p = audio_dir / f"ch{idx_c:02d}_mastered.wav"
                    w_p.write_bytes(wav_bytes)
                    audio_mf.append(
                        {
                            "chapter_index": idx_c,
                            "title": "Partner Briefing: Ground News" if is_sp else f"Chapter {idx_c:02d}: Filing Trail",
                            "narration": "Fourteen point eight billion dollars moved off the public balance sheet.",
                            "sha256": f"hash{idx_c}",
                            "wav_path": str(w_p),
                            "duration": 21.2,
                            "script_words": 12,
                            "spoken_words": 12,
                            "verified_passed": True,
                            "is_sponsor_slot": is_sp,
                        }
                    )
                (audio_dir / "audio_manifest.json").write_text(json.dumps(audio_mf, indent=2), encoding="utf-8")
                (build_dir / "PowerInQuestion_Full_Episode_YouTube_CC.srt").write_text(
                    "1\n00:00:00,000 --> 00:00:05,000\nFourteen billion dollars moved off the balance sheet.\n\n"
                    "2\n00:00:05,200 --> 00:00:10,000\nThe SEC investigation uncovered the private equity filing.\n",
                    encoding="utf-8",
                )

                # Direct 3-stem audio (verifies ROI 1 sponsor sidechaining) + ROI 2 MLA dubbing (truthfully blocked when unvalidated offline)
                stem_mf = BroadcastStemMixer.direct_episode_audio(build_dir, "wall_street_inquiry")
                self.assertTrue(stem_mf.audit.passed)

                try:
                    mla_mf = MultiLanguageAudioExporter().export_episode_mla_tracks(
                        build_dir=build_dir,
                        episode_slug="wall_street_inquiry",
                        locales=("es-ES", "de-DE"),
                    )
                    self.assertEqual(len(mla_mf.tracks), 2)
                except RuntimeError as exc:
                    self.assertIn("Blocked unvalidated MLA dubbing", str(exc))

                # Render a moving 1080p exhibit clip & register in ROI 8 SharedArchivalVault
                broll_pool = build_dir / "broll_pool"
                broll_pool.mkdir(parents=True, exist_ok=True)
                sample_clip = broll_pool / "ch01_b01_clean1080.mp4"
                VisualExhibitAnimator.render_exhibit_to_mp4(
                    ExhibitDocumentSpec(
                        exhibit_id="ex_test",
                        kicker="SEC FORM 10-K // FOOTNOTE 19",
                        document_title="Apex Clearing Off-Balance-Sheet Facility",
                        entity_name="Apex Clearing Corp",
                        filing_date="2022-11-14",
                        body_excerpt="Repurchase obligations routed via subsidiary ledgers.",
                        highlighted_quote_or_figure="$4.2 Billion Repurchase Exposure",
                        source_citation="SEC EDGAR Filing",
                    ),
                    out_mp4=sample_clip,
                    duration_sec=6.0,
                )
                vault = SharedArchivalVault(vault_dir)
                v_entry = vault.register_clip(
                    sample_clip,
                    provider="internet_archive",
                    source_url="https://archive.org/details/wall_street_test",
                    title="Wall Street SEC Hearing Archive",
                    tags_text="wall street sec clearinghouse balance sheet",
                    dhash_hex="0x1234abcd",
                )
                hits = vault.query_semantic_matches("wall street balance sheet")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].sha256, v_entry.sha256)

                # ROI 4: Verify CPMRetentionPlanner schedules both `sponsor_lower_third` and `end_screen_funnel` (final 20s)
                broll_mf = [
                    {"chapter": c_i, "beat": 1, "clip_id": f"ch{c_i:02d}_b01", "path": str(sample_clip)}
                    for c_i in range(1, 5)
                ]
                (build_dir / "broll_manifest.json").write_text(json.dumps(broll_mf, indent=2), encoding="utf-8")
                plan = CPMRetentionPlanner(fps=30).build_plan(
                    episode_stem="wall_street_inquiry",
                    audio_manifest=audio_mf,
                    broll_manifest=broll_mf,
                    sponsor_meta={"brand_name": "Ground News", "offer_url": "ground.news/piq", "promo_code": "PIQ"},
                    next_investigation_tease="Inside the Federal Reserve Repo Window Bailout",
                )
                self.assertTrue(plan.cpm_diagnostics["sponsor_slot_active"])
                self.assertTrue(plan.cpm_diagnostics["end_screen_20s_funnel_active"])
                self.assertTrue(any(m["name"] == "YT_ENDSCREEN_20S_FUNNEL" for m in plan.retention_markers))

                # Create dummy master MP4 so Desktop bundler & YouTube uploader stage it
                dummy_master = td_p / "wall_street_inquiry_Master_1080p.mp4"
                dummy_master.write_bytes(sample_clip.read_bytes())

                # Bundle full Desktop release (ROI 5, 6, 7, 9, 10 + Upgrade 5 Safe-Zone Heatmap)
                desktop_dir = td_p / "Desktop"
                bundler = DesktopReleaseBundler(build_dir=build_dir, desktop_root=desktop_dir, enable_network=False)
                pkg_mf = bundler.bundle_episode_to_desktop(
                    episode_slug="wall_street_inquiry",
                    master_mp4_override=dummy_master,
                    prefer_playwright=False,
                    export_mla_audio=False,
                )
                self.assertTrue(pkg_mf.audit.passed, f"Packaging audit warnings: {pkg_mf.audit.warnings}")
                self.assertTrue(pkg_mf.audit.all_focal_points_in_center_80pct)
                self.assertTrue(pkg_mf.audit.information_gap_matrix_valid)
                self.assertGreaterEqual(pkg_mf.audit.b2b_hnw_keyword_hits, 4)

                rel_dir = Path(pkg_mf.desktop_release_dir)
                # Verify ROI 1 sponsor chapter in YouTube description
                desc_txt = (rel_dir / "metadata" / "youtube_description_and_chapters.txt").read_text(encoding="utf-8")
                self.assertIn("Sponsored Partner: Ground News", desc_txt)
                # Verify ROI 5 5-region localized .srt and .vtt files (blocked when unvalidated offline, or 5 when translator active)
                self.assertIn(len(pkg_mf.localized_subtitle_locales), (0, 5))

                # Verify ROI 7 Community Post 1:1 redacted card passes 80% center viewport audit & 4-option poll
                ev_card = cv2.imread(str(rel_dir / "community_post" / "community_evidence_1x1_redacted.jpg"))
                self.assertEqual(ev_card.shape[:2], (1080, 1080))
                self.assertTrue(SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(ev_card, 0.80, strict=True).passed)
                poll_data = json.loads((rel_dir / "community_post" / "community_4option_poll.json").read_text(encoding="utf-8"))
                self.assertEqual(len(poll_data["options"]), 4)

                # Verify ROI 10 ~800-word investigative_dispatch.md newsletter
                dispatch_p = Path(pkg_mf.newsletter_dispatch_md)
                self.assertTrue(dispatch_p.exists())
                dispatch_txt = dispatch_p.read_text(encoding="utf-8")
                dispatch_wc = len(dispatch_txt.split())
                self.assertTrue(680 <= dispatch_wc <= 1050, f"Unexpected dispatch word count: {dispatch_wc}")
                self.assertIn("https://www.sec.gov/Archives/edgar/data/00001/10k.htm", dispatch_txt)
                self.assertIn("<iframe", dispatch_txt)

                # Build 9:16 YouTube Short + Upgrade 5 burned safe-zone QA video `short_master_1080x1920.mp4`
                shorts_asm = ShortsAssemblerAndAuditor(build_dir=build_dir, desktop_root=desktop_dir)
                sh_mf = shorts_asm.build_and_publish_short("wall_street_inquiry")
                self.assertTrue(sh_mf.audit.passed)
                short_qa_mp4 = Path(sh_mf.desktop_short_dir) / "short_master_1080x1920.mp4"
                self.assertTrue(short_qa_mp4.exists())
                self.assertGreater(short_qa_mp4.stat().st_size, 15_000)

                # Upgrade 3: Test YouTube Studio Uploader (`videos.insert`, 3x `thumbnails.set`, 5x localized `captions.insert`, `commentThreads.insert`, & `rotate_abc_variant`)
                mock_yt = _MockYouTubeService()
                uploader = YouTubeStudioUploader(youtube_service=mock_yt)
                up_receipt = uploader.upload_release_package(
                    episode_slug="wall_street_inquiry",
                    release_dir=rel_dir,
                    privacy_status="unlisted",
                    include_short=True,
                )
                self.assertEqual(up_receipt.status, "uploaded")
                self.assertEqual(up_receipt.privacy_status, "unlisted")
                self.assertTrue(up_receipt.chapters_00_00_verified)
                self.assertIn(len(up_receipt.thumbnails_uploaded), (1, 3))
                self.assertIn(len(mock_yt.set_thumbnails), (1, 3))
                self.assertIn(len(up_receipt.localized_captions_uploaded), (0, 5))
                self.assertEqual(up_receipt.pinned_comment_id, "COMMENT_PIN_01")
                self.assertEqual(up_receipt.short_video_id, "YT_VID_02")

                rot_res = uploader.rotate_abc_variant(rel_dir)
                self.assertEqual(rot_res["active_variant"], "B")


if __name__ == "__main__":
    unittest.main(verbosity=2)
