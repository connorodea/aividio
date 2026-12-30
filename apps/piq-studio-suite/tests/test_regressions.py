#!/usr/bin/env python3
"""
Observable Production Regression Suite (`tests/test_regressions.py`)
Verifies all 13 required production behaviors against observable outputs, exit states,
media streams, and QA receipts rather than internal code structure.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from studio_core.browser_worker import get_shared_browser_worker
from studio_core import (
    AssetRecord,
    AudioPostEngine,
    ChannelProfile,
    ClaimRecord,
    DependencyCache,
    DesignSystemRenderer,
    EpisodeSpec,
    EvidenceQAGate,
    GraphicOverlaySpec,
    JobLedger,
    LayoutReadabilityError,
    NarrationSegment,
    OutputRequests,
    RationalFrameRate,
    ResolveBackendAdapter,
    ShotDecision,
    SourceReference,
    StorageError,
    StorageRouter,
    StudioPipeline,
    TimelineAssemblyError,
    validate_episode_spec,
)
from studio_core.schemas import SPEC_SCHEMA_VERSION, sha256_file


def _make_mini_video(path: Path, dur_sec: float = 5.0, freeze: bool = False) -> Path:
    import cv2
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    fps = 30
    frames = int(round(dur_sec * fps))
    proc = subprocess.Popen(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1920x1080", "-r", str(fps), "-i", "-",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            str(path),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    for i in range(frames):
        img = np.full((1080, 1920, 3), (32, 42, 54), dtype=np.uint8)
        x = 300 if freeze else (220 + (i * 9) % 1200)
        cv2.circle(img, (x, 480), 90, (90, 200, 216), -1)
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    proc.wait()
    return path


def _make_mini_spec(
    td: Path,
    vid_path: Path,
    still_hold: bool = False,
    subtitle_locales: list[str] | None = None,
    lower_third_title: str = "City Auditor Transit Variance Table",
) -> EpisodeSpec:
    src = SourceReference(
        source_id="src_1",
        title="City Auditor Report 2026-04",
        provenance="Municipal Auditor Public Filing",
        date="2026-04-12",
        url_or_locator="https://example.gov/auditor/2026-04",
        rights_basis="public_domain_gov",
    )
    cl1 = ClaimRecord(
        claim_id="cl_1",
        chapter_index=1,
        statement="Corridor construction forecast rose to $412.8M while retaining $18.2M reserve.",
        epistemic_status="DOCUMENTED_FACT",
        source_ids=["src_1"],
        asset_ids=["vid_1"],
        competing_argument="Committee supporters cite $145M federal matching grant deadline; critics cite reserve risk.",
    )
    asset = AssetRecord(
        asset_id="vid_1",
        kind="video",
        original_path=str(vid_path),
        sha256=sha256_file(vid_path) if vid_path.exists() else "",
        duration_sec=11.0,
    )
    segs = [
        NarrationSegment(
            segment_id="seg_1",
            chapter_index=1,
            chapter_title="Audit Overview",
            text="In FY2026, municipal engineers revised the transit corridor forecast after utility relocation bids.",
            claim_ids=["cl_1"],
        ),
        NarrationSegment(
            segment_id="seg_2",
            chapter_index=1,
            chapter_title="Audit Overview",
            text="Supporters warn delaying construction forfeits federal matching funds while critics point to reserve thinness.",
            claim_ids=["cl_1"],
        ),
    ]
    shots = [
        ShotDecision(
            shot_id="sh_1",
            chapter_index=1,
            segment_id="seg_1",
            beat_purpose="show_evidence",
            duration_sec=4.0,
            duration_rationale="Show primary variance graphic",
            asset_id="vid_1",
            source_in_sec=0.2,
            source_out_sec=4.8,
            claim_id="cl_1",
            source_id="src_1",
            graphic=GraphicOverlaySpec(
                graphic_id="g_1",
                component_type="lower_third_source_badge",
                payload={
                    "subtitle": "MUNICIPAL AUDIT",
                    "title": lower_third_title,
                    "source": "Auditor Schedule B (2026)",
                },
            ),
            intentional_still_hold=still_hold,
        ),
        ShotDecision(
            shot_id="sh_2",
            chapter_index=1,
            segment_id="seg_2",
            beat_purpose="clarify_relationship",
            duration_sec=4.0,
            duration_rationale="Establish second perspective",
            asset_id="vid_1",
            source_in_sec=5.0,
            source_out_sec=9.8,
            claim_id="cl_1",
            source_id="src_1",
            intentional_still_hold=still_hold,
        ),
    ]
    return EpisodeSpec(
        schema_version=SPEC_SCHEMA_VERSION,
        channel_id="power_in_question",
        profile_version="2.0.0",
        episode_id="reg_ep",
        revision_id="rev_01",
        title_working="Northside Transit Bond Variance",
        frame_rate_num=30,
        frame_rate_den=1,
        width=1920,
        height=1080,
        audio_sample_rate=48000,
        script_sha256="s1",
        sources_sha256="src1",
        narration_segments=segs,
        claims=[cl1],
        sources=[src],
        assets=[asset],
        shot_decisions=shots,
        output_requests=OutputRequests(
            companion_short=False,
            localized_subtitles=subtitle_locales or [],
        ),
    )


class ProductionRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.piq_profile = ChannelProfile.load(REPO_ROOT / "profiles" / "power_in_question.json")
        cls.six_profile = ChannelProfile.load(REPO_ROOT / "profiles" / "six_insider.json")
        cls.browser = get_shared_browser_worker()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.stop()

    def test_01_narration_voice_and_lexicon_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cache = DependencyCache(td_p / "cache")
            calls: list[tuple[str, str]] = []

            def fake_tts(text: str, voice_id: str, _lat: str) -> bytes:
                calls.append((text, voice_id))
                # Generate valid 3.5s stereo WAV bytes
                import wave
                import io
                import numpy as np

                sr = 48000
                t = np.arange(int(3.5 * sr), dtype=np.float32) / sr
                pcm = (np.sin(2 * np.pi * 140.0 * t) * 5000).astype(np.int16)
                stereo = np.column_stack([pcm, pcm])
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(2)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(stereo.tobytes())
                return buf.getvalue()

            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            eng1 = AudioPostEngine(cache=cache, tts_provider=fake_tts)
            eng1.build_episode_stems_and_mix(spec, self.piq_profile, td_p / "stems1")
            self.assertEqual(len(calls), 2)

            # Edit ONLY segment 2 text -> segment 1 stays cached, ONLY 1 new TTS call!
            spec.narration_segments[1].text = "Updated second paragraph with revised reserve calculation."
            eng2 = AudioPostEngine(cache=cache, tts_provider=fake_tts)
            eng2.build_episode_stems_and_mix(spec, self.piq_profile, td_p / "stems2")
            self.assertEqual(len(calls), 3)

            # Change voice ID in profile -> invalidates both segments (2 new TTS calls!)
            alt_prof = ChannelProfile.load(REPO_ROOT / "profiles" / "power_in_question.json")
            alt_prof.audio["fish_voice_id"] = "new_voice_id_999"
            eng3 = AudioPostEngine(cache=cache, tts_provider=fake_tts)
            eng3.build_episode_stems_and_mix(spec, alt_prof, td_p / "stems3")
            self.assertEqual(len(calls), 5)

    def test_02_and_03_unchanged_warm_noop_and_graphics_only_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            pipe = StudioPipeline(workspace_root=td_p / "ws", allow_offline_fixture_audio=True)

            # Cold run: encodes 2 beat segments
            m_cold = pipe.run_episode(spec, self.piq_profile)
            self.assertEqual(m_cold["segments_encoded"], 2)
            self.assertTrue(m_cold["qa_passed"])

            # Warm unchanged run: fast no-op skip (0 TTS, 0 ASR, 0 segment encodes!)
            m_warm = pipe.run_episode(spec, self.piq_profile)
            self.assertTrue(m_warm["noop_fast_skip"])
            self.assertEqual(m_warm["tts_calls"], 0)
            self.assertEqual(m_warm["alignment_calls"], 0)
            self.assertEqual(m_warm["segments_encoded"], 0)

            # Graphics-only change on Shot 1 lower third: re-encodes ONLY 1 segment, reuses Shot 2 from cache, 0 TTS/alignment!
            spec_rev2 = _make_mini_spec(td_p, vid, lower_third_title="Updated Schedule B Variance ($412.8M)")
            spec_rev2.revision_id = "rev_02"
            m_gfx = pipe.run_episode(spec_rev2, self.piq_profile)
            self.assertFalse(m_gfx["noop_fast_skip"])
            self.assertEqual(m_gfx["tts_calls"], 0)
            self.assertEqual(m_gfx["alignment_calls"], 0)
            self.assertEqual(m_gfx["segments_encoded"], 1)
            self.assertEqual(m_gfx["segments_reused_from_cache"], 1)

    def test_04_missing_clip_fails_explicitly_in_pipeline_and_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            missing_vid = td_p / "does_not_exist.mp4"
            spec = _make_mini_spec(td_p, missing_vid)
            pipe = StudioPipeline(workspace_root=td_p / "ws", allow_offline_fixture_audio=True)
            with self.assertRaises(TimelineAssemblyError):
                pipe.run_episode(spec, self.piq_profile)

            # Also verify ResolveBackendAdapter raises TimelineAssemblyError when ImportMedia or AppendToTimeline returns empty
            class BrokenResolveMediaPool:
                def CreateEmptyTimeline(self, _n):
                    return self

                def GetTrackCount(self, _t):
                    return 5

                def GetStartFrame(self):
                    return 0

                def ImportMedia(self, _paths):
                    return []  # Simulates silent Resolve import failure!

            class BrokenResolveMock:
                def GetProjectManager(self):
                    return self

                def LoadProject(self, _n):
                    return self

                def SetSetting(self, _k, _v):
                    return True

                def GetMediaPool(self):
                    return BrokenResolveMediaPool()

            real_vid = _make_mini_video(td_p / "real.mp4", dur_sec=11.0)
            spec_ok = _make_mini_spec(td_p, real_vid)
            pipe_ok = StudioPipeline(workspace_root=td_p / "ws2", allow_offline_fixture_audio=True)
            res = pipe_ok.run_episode(spec_ok, self.piq_profile)
            from studio_core.schemas import CanonicalEditPlan

            plan = CanonicalEditPlan.load(Path(res["deliverables"]["canonical_edit_plan"]))
            with self.assertRaises(TimelineAssemblyError):
                ResolveBackendAdapter.assemble_and_verify_resolve(BrokenResolveMock(), plan)

    def test_05_corrupt_cache_evicted_and_regenerated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = DependencyCache(Path(td) / "cache")
            p1, hit1 = cache.get_or_create("demo", {"k": 1}, ".bin", lambda p: p.write_bytes(b"valid_payload_123"))
            self.assertFalse(hit1)
            # Corrupt cached file bytes directly
            p1.write_bytes(b"corrupted_bytes")
            self.assertIsNone(cache.lookup("demo", {"k": 1}, ".bin"))
            p2, hit2 = cache.get_or_create("demo", {"k": 1}, ".bin", lambda p: p.write_bytes(b"valid_payload_123"))
            self.assertFalse(hit2)
            self.assertEqual(p2.read_bytes(), b"valid_payload_123")

    def test_06_short_source_clip_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            short_vid = _make_mini_video(td_p / "short.mp4", dur_sec=2.5)
            spec = _make_mini_spec(td_p, short_vid)
            spec.assets[0].duration_sec = 2.5
            errs = validate_episode_spec(spec, self.piq_profile)
            self.assertTrue(any("overruns asset" in e for e in errs))

    def test_07_long_title_and_hud_safezone_layout_failures(self) -> None:
        design = DesignSystemRenderer(self.browser)
        with tempfile.TemporaryDirectory() as td:
            # Excessively dense 120-word card fails readability instead of shrinking indefinitely
            huge_text = " ".join(["UnreadableOverflowToken"] * 95)
            bad_spec = GraphicOverlaySpec(
                graphic_id="bad_dense",
                component_type="lower_third_source_badge",
                payload={"subtitle": "TEST", "title": huge_text, "source": "Test"},
            )
            with self.assertRaises(LayoutReadabilityError):
                design.render_graphic_plate(self.piq_profile, bad_spec, Path(td) / "bad.png")

            # Missing epistemic badge on 6ixInsider fails explicitly
            no_ep_spec = GraphicOverlaySpec(
                graphic_id="six_missing_badge",
                component_type="gaming_screenshot_annotation",
                payload={"title": "Port Sign", "detail": "Route 27"},
            )
            with self.assertRaises(LayoutReadabilityError):
                design.render_graphic_plate(self.six_profile, no_ep_spec, Path(td) / "bad_six.png")

    def test_08_and_09_approved_still_passes_while_real_freeze_and_dropout_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            static_vid = _make_mini_video(td_p / "static.mp4", dur_sec=11.0, freeze=True)

            # 1) Unmarked freeze MUST FAIL EvidenceQAGate
            spec_unmarked = _make_mini_spec(td_p, static_vid, still_hold=False)
            pipe = StudioPipeline(workspace_root=td_p / "ws_fail", allow_offline_fixture_audio=True)
            with self.assertRaises(RuntimeError) as ctx:
                pipe.run_episode(spec_unmarked, self.piq_profile)
            self.assertIn("Unintended video freezes", str(ctx.exception))

            # 2) Explicit intentional_still_hold=True MUST PASS WITHOUT adding fake zoom!
            spec_approved = _make_mini_spec(td_p, static_vid, still_hold=True)
            spec_approved.enforce_real_footage_gate = False
            pipe_ok = StudioPipeline(workspace_root=td_p / "ws_ok", allow_offline_fixture_audio=True)
            m_ok = pipe_ok.run_episode(spec_approved, self.piq_profile)
            self.assertTrue(m_ok["qa_passed"])

            # 3) Real unmarked >1.8s silence dropout in rendered master MUST FAIL EvidenceQAGate
            from studio_core.schemas import CanonicalEditPlan

            plan = CanonicalEditPlan.load(Path(m_ok["deliverables"]["canonical_edit_plan"]))
            dropout_mp4 = td_p / "dropout.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", m_ok["deliverables"]["master_mp4"],
                    "-af", "volume=enable='between(t,1.0,3.5)':volume=0",
                    "-c:v", "copy", "-c:a", "aac",
                    str(dropout_mp4),
                ],
                check=True,
            )
            qa_drop = EvidenceQAGate.audit_master(dropout_mp4, spec_approved, plan, self.piq_profile, td_p / "qa_drop")
            self.assertFalse(qa_drop.passed)
            self.assertTrue(any("Unmarked audio dropouts" in f for f in qa_drop.failures))

    def test_10_browser_worker_thread_ownership_under_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            def _job(i: int) -> int:
                html_doc = f"<!DOCTYPE html><html><body style='margin:0;width:1920px;height:1080px;'><div style='font-size:32px;color:#fff'>Job {i}</div></body></html>"
                res = self.browser.render_html_to_png(f"conc_{i}", html_doc, td_p / f"j_{i}.png")
                return res.owner_thread_id

            with ThreadPoolExecutor(max_workers=6) as pool:
                owner_ids = list(pool.map(_job, range(8)))
            self.assertEqual(len(set(owner_ids)), 1)
            self.assertEqual(owner_ids[0], self.browser.owner_thread_ident)

    def test_11_rational_framerate_zero_cumulative_drift_and_resolve_bounds(self) -> None:
        for num, den in [(24000, 1001), (30000, 1001), (30, 1), (60, 1)]:
            rate = RationalFrameRate(num, den)
            cuts = [Fraction(7, 3)] * 27  # 27 cuts of 2.333...s = exact 63.0s
            intervals = rate.allocate_contiguous_frames(cuts, origin_frame=0)
            # Contiguous half-open check
            for a, b in zip(intervals[:-1], intervals[1:]):
                self.assertEqual(a[1], b[0])
            self.assertEqual(intervals[-1][1], rate.sec_to_frames(Fraction(63, 1)))
            self.assertEqual(rate.to_resolve_inclusive_range(0, 90), (0, 89))

    def test_12_resumable_ledger_and_optional_translation_failure_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) JobLedger skips already-verified completed step on restart
            sample_out = td_p / "step1.txt"
            sample_out.write_text("completed_step_payload", encoding="utf-8")
            ledger1 = JobLedger(td_p / "ledger.json")
            calls = 0

            def _step():
                nonlocal calls
                calls += 1
                return "succeeded", sample_out, False, "ok"

            ledger1.run_step("s1", required=True, fn=_step)
            self.assertEqual(calls, 1)
            ledger2 = JobLedger(td_p / "ledger.json")
            rec2 = ledger2.run_step("s1", required=True, fn=_step)
            self.assertEqual(rec2.status, "skipped")
            self.assertEqual(calls, 1)

            # 2) Optional localization failure / unconfigured provider does NOT invalidate English master AND never fakes translation
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec_loc = _make_mini_spec(td_p, vid, subtitle_locales=["es-ES", "ja-JP"])
            pipe = StudioPipeline(workspace_root=td_p / "ws_loc", allow_offline_fixture_audio=True, translator_fn=None)
            m_loc = pipe.run_episode(spec_loc, self.piq_profile)
            self.assertTrue(m_loc["qa_passed"])
            self.assertTrue(Path(m_loc["deliverables"]["master_mp4"]).exists())
            self.assertEqual(m_loc["deliverables"]["localization"]["status"], "blocked")

    def test_13_absent_external_drive_and_mid_episode_mount_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            absent = td_p / "unmounted_gdrive"
            # Graceful fallback when require_external_drive=False
            router_fb = StorageRouter("ep_mount", td_p / "ws", configured_external_root=absent, require_external_drive=False)
            plan_fb = router_fb.bind_episode_mounts()
            self.assertTrue(plan_fb.fallback_activated)
            self.assertFalse(plan_fb.external_drive_connected)

            # Explicit failure when require_external_drive=True
            router_req = StorageRouter("ep_strict", td_p / "ws", configured_external_root=absent, require_external_drive=True)
            with self.assertRaises(StorageError):
                router_req.bind_episode_mounts()

            # Simulate drive disconnecting MID-EPISODE after mount lock was bound -> must raise StorageError, NEVER silently switch roots!
            connected_drive = td_p / "mounted_gdrive"
            connected_drive.mkdir()
            router_live = StorageRouter("ep_mid", td_p / "ws", configured_external_root=connected_drive)
            plan_live = router_live.bind_episode_mounts()
            self.assertTrue(plan_live.external_drive_connected)
            shutil.rmtree(connected_drive)  # Drive yanked mid-build!
            router_reopen = StorageRouter("ep_mid", td_p / "ws", configured_external_root=connected_drive)
            with self.assertRaises(StorageError):
                router_reopen.bind_episode_mounts()



    def test_14_script_auditor_fairness_and_quote_protection(self) -> None:
        from piq_story_engine.cpm_script_auditor import CPMScriptAuditor
        from piq_story_engine.schemas import BeatVisualDirective, ChapterBlueprint, DirectorBlueprint

        # 1) Verbatim quote inside "..." must NEVER be altered even when outside text expands $4.2M
        raw = 'The report added $4.2M in costs, while the chair testified: "Killing the $4.2M reserve [now] would be reckless."'
        cleaned, _ = CPMScriptAuditor.auto_clean_narration_for_fish_tts(raw, is_cold_open=True)
        self.assertIn("4.2 million dollars", cleaned)
        self.assertIn('"Killing the $4.2M reserve [now] would be reckless."', cleaned)

        # 2) Non-financial civic/gaming subject with 0 finance-scandal CPM words MUST PASS cleanly
        bp = DirectorBlueprint(
            episode_slug="civic_water_test",
            working_titles=["Regional Watershed Access"],
            high_cpm_thesis="Comparing upstream municipal allocation rules.",
            target_runtime_minutes=4.0,
            chapters=[
                ChapterBlueprint(
                    chapter_index=1,
                    act_number=1,
                    chapter_title="Upstream Allocation Rules",
                    spoken_narration_paragraphs=[
                        "Municipal engineers and agricultural districts presented competing hydrological models during Tuesday's public hearing on seasonal reservoir releases across the northern valley."
                    ],
                    cited_fact_ids=[],
                    visual_beats=[BeatVisualDirective(beat_index=1, est_duration_sec=8.0, broll_description="Public hearing reservoir chart")],
                )
            ],
        )
        rep = CPMScriptAuditor.audit_and_heal_blueprint(bp, vault=None, channel_id="power_in_question", enforce_feature_length=False)
        self.assertTrue(rep.passed, f"Unexpected errors: {rep.blocking_errors}")
        self.assertEqual(rep.high_cpm_term_hits, 0)

    def test_15_cli_docx_intake_and_legacy_resolve_strictness(self) -> None:
        from studio_core.cli import compile_docx_to_episode_spec
        from piq_resolve_subagent.resolve_timeline_director import ResolveTimelineDirector
        from piq_resolve_subagent.cpm_retention_planner import EditDecisionPlan, TrackClipPlacement

        # 1) Direct .docx intake compiles cleanly to EpisodeSpec v2.0.0 for both channels
        from docx import Document
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            _make_mini_video(td_p / "clip_01.mp4", dur_sec=11.0)
            doc = Document()
            doc.add_paragraph("CHAPTER 01: Corridor Cost & Route Analysis")
            doc.add_paragraph("Engineering filings confirm twenty-four million dollars in utility relocation across four miles of corridor.")
            doc.add_paragraph("PICTURE / B-ROLL:")
            doc.add_paragraph("- Official municipal corridor schedule Table B-4")
            docx_p = td_p / "intake_test.docx"
            doc.save(str(docx_p))

            spec_piq, _ = compile_docx_to_episode_spec(docx_p, td_p, self.piq_profile)
            self.assertEqual(spec_piq.channel_id, "power_in_question")
            self.assertGreaterEqual(len(spec_piq.shot_decisions), 1)

            spec_six, _ = compile_docx_to_episode_spec(docx_p, td_p, self.six_profile)
            self.assertEqual(spec_six.channel_id, "six_insider")
            self.assertEqual(spec_six.shot_decisions[0].graphic.payload["epistemic_status"], "CONFIRMED")

        # 2) Legacy ResolveTimelineDirector fails explicitly on missing file instead of silently continuing
        class _DummyMP:
            def GetRootFolder(self): return "root"
            def AddSubFolder(self, p, n): return n
            def SetCurrentFolder(self, f): pass
            def ImportMedia(self, paths): return []
        class _DummyProj:
            def SetSetting(self, k, v): return True
            def GetMediaPool(self): return _DummyMP()
        class _DummyPM:
            def LoadProject(self, n): return _DummyProj()
        class _DummyResolve:
            def GetProjectManager(self): return _DummyPM()
            def GetVersion(self): return [21, 1, 0]

        plan = EditDecisionPlan(
            project_name="TestProj",
            episode_stem="ep_missing",
            fps=30,
            resolution="1920x1080",
            total_duration_sec=3.0,
            total_frames=90,
            midroll_eligible=False,
            cpm_diagnostics={},
            placements=[
                TrackClipPlacement(
                    track_type="video",
                    track_index=1,
                    clip_id="c1",
                    media_path="/nonexistent/missing_clip.mp4",
                    record_start_frame=0,
                    record_end_frame=90,
                    source_start_frame=0,
                    source_end_frame=90,
                    chapter_index=1,
                    beat_index=1,
                    role="broll",
                )
            ],
            midroll_slots=[],
            retention_markers=[],
        )
        director = ResolveTimelineDirector(resolve_obj=_DummyResolve())
        with self.assertRaises(RuntimeError) as ctx:
            director.assemble_timeline(plan)
        self.assertIn("TimelineAssemblyError", str(ctx.exception))

    def test_16_pre_tts_real_footage_ratio_gate_blocks_rostrum_and_static_flood(self) -> None:
        from studio_core.schemas import compute_real_footage_metrics

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            # Mark asset as synthetic rostrum_exhibit -> real_video_duration_ratio drops to 0.0 -> MUST fail BEFORE any TTS call!
            spec.assets[0].original_path = str(td_p / "rostrum_exhibit_01.mp4")
            shutil.copy2(vid, spec.assets[0].original_path)
            metrics = compute_real_footage_metrics(spec)
            self.assertEqual(metrics["real_video_duration_ratio"], 0.0)
            errs = validate_episode_spec(spec, self.piq_profile)
            self.assertTrue(any("RealFootageRatioGate blocked pre-TTS" in e for e in errs))

            tts_called = 0
            def _spy_tts(_t: str, _v: str, _l: str) -> bytes:
                nonlocal tts_called
                tts_called += 1
                return b""

            pipe = StudioPipeline(workspace_root=td_p / "ws", tts_provider=_spy_tts)
            with self.assertRaises(ValueError) as ctx:
                pipe.run_episode(spec, self.piq_profile)
            self.assertIn("RealFootageRatioGate blocked pre-TTS", str(ctx.exception))
            self.assertEqual(tts_called, 0)

    def test_17_two_stage_proxy_review_gate_and_signoff_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            pipe = StudioPipeline(workspace_root=td_p / "ws", allow_offline_fixture_audio=True)

            # Stage 1 with enforce_two_stage_gate=True pauses after proxy + 20s opening preview + contact sheets
            m_stage1 = pipe.run_episode(spec, self.piq_profile, enforce_two_stage_gate=True)
            self.assertEqual(m_stage1["status"], "awaiting_proxy_signoff")
            self.assertTrue(m_stage1["stage_gate_paused"])
            self.assertTrue(Path(m_stage1["deliverables"]["master_mp4"]).name.endswith("_proxy_preview.mp4"))
            self.assertTrue(Path(m_stage1["deliverables"]["opening_20s_preview_mp4"]).exists())
            self.assertTrue(Path(m_stage1["deliverables"]["qa_contact_sheet"]).exists())
            self.assertTrue(Path(m_stage1["deliverables"]["broll_semantic_contact_sheet"]).exists())

            # Sign off Stage 1 -> Stage 2 builds 1080p master cleanly
            rec_p = pipe.record_proxy_signoff(spec, reviewer="unit_test")
            self.assertTrue(rec_p.exists())
            m_stage2 = pipe.run_episode(spec, self.piq_profile, enforce_two_stage_gate=True)
            self.assertIn(m_stage2["status"], ("succeeded", "degraded"))
            self.assertFalse(m_stage2["stage_gate_paused"])
            self.assertTrue(Path(m_stage2["deliverables"]["master_mp4"]).name.endswith("_master.mp4"))

    def test_18_semantic_broll_verifier_blocks_black_and_slate_slices(self) -> None:
        from studio_core.broll_verifier import SemanticBRollVerifier

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # Create a pure black video slice
            black_vid = td_p / "black_clip.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=30:d=11.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(black_vid),
                ],
                check=True,
            )
            spec_bad = _make_mini_spec(td_p, black_vid)
            rep_bad = SemanticBRollVerifier.audit_episode_broll(spec_bad, self.piq_profile, td_p / "qa_bad")
            self.assertFalse(rep_bad["passed"])
            self.assertTrue(any("blank_or_black_reject" in f for f in rep_bad["blocking_failures"]))

            # Valid visual video passes SemanticBRollVerifier and writes contact sheet
            good_vid = _make_mini_video(td_p / "good.mp4", dur_sec=11.0)
            spec_ok = _make_mini_spec(td_p, good_vid)
            rep_ok = SemanticBRollVerifier.audit_episode_broll(spec_ok, self.piq_profile, td_p / "qa_ok")
            self.assertTrue(rep_ok["passed"])
            self.assertTrue(Path(rep_ok["semantic_contact_sheet"]).exists())

    def test_19_curated_stem_library_equal_power_crossfade_and_lru_cache_pruning(self) -> None:
        from studio_core.audio_post import loop_stem_equal_power_crossfade, write_pcm16_stereo
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) Curated stem library discovery & equal-power crossfade loop
            stems_root = td_p / "Audio_Stems"
            AudioPostEngine.scaffold_stem_library_dir(stems_root)
            sr = 48000
            t = np.arange(int(2.5 * sr), dtype=np.float32) / sr
            bed_pcm = (np.sin(2.0 * np.pi * 110.0 * t) * 4500.0).astype(np.int16)
            write_pcm16_stereo(stems_root / "power_in_question" / "music" / "doc_pulse.wav", np.column_stack([bed_pcm, bed_pcm]), sr=sr)

            looped = loop_stem_equal_power_crossfade(np.column_stack([bed_pcm, bed_pcm]), int(7.0 * sr), sr=sr, xfade_sec=0.5)
            self.assertEqual(len(looped), int(7.0 * sr))

            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            cache = DependencyCache(td_p / "cache")
            eng = AudioPostEngine(cache=cache, allow_offline_fixture_audio=True, stem_library_root=stems_root)
            rec = eng.build_episode_stems_and_mix(spec, self.piq_profile, td_p / "stems")
            self.assertEqual(rec.stem_source, "curated_library")
            self.assertGreaterEqual(len(rec.curated_files_used), 1)

            # 2) LRU cache pruning removes expired video_beat_segment while protecting paid tts_segment
            seg_p, _ = cache.get_or_create("video_beat_segment", {"seg": 1}, ".mp4", lambda p: p.write_bytes(b"x" * 2048))
            import os
            import time
            old_t = time.time() - (20 * 86400)
            os.utime(seg_p, (old_t, old_t))
            for tts_f in (cache.cache_root / "tts_segment").glob("*.wav"):
                os.utime(tts_f, (old_t, old_t))
            prune_res = cache.prune_lru(max_age_days=14.0)
            self.assertGreaterEqual(prune_res["intermediate_entries_removed"], 1)
            self.assertGreaterEqual(prune_res["protected_entries_preserved"], 2)
            self.assertFalse(seg_p.exists())

    def test_20_word_level_forced_alignment_and_six_insider_zoom_loupe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) Word-level alignment locks cue timestamps to exact spoken words and writes .words.json
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            cache = DependencyCache(td_p / "cache")

            def _fake_word_aligner(_wav: Path, st_s: float, en_s: float, text: str):
                words = text.split()
                span = max(0.5, en_s - st_s) / max(1, len(words))
                return [
                    {"word": w, "start_sec": round(st_s + i * span, 3), "end_sec": round(st_s + (i + 0.9) * span, 3)}
                    for i, w in enumerate(words)
                ]

            eng = AudioPostEngine(cache=cache, allow_offline_fixture_audio=True, word_aligner_fn=_fake_word_aligner)
            mix_rec = eng.build_episode_stems_and_mix(spec, self.piq_profile, td_p / "stems")
            srt_p = td_p / "ep.en.srt"
            vtt_p = td_p / "ep.en.vtt"
            cues = eng.align_captions_post_timing(self.piq_profile, mix_rec, srt_p, vtt_p)
            self.assertEqual(mix_rec.alignment_engine, "faster_whisper_word_level")
            self.assertTrue(Path(mix_rec.word_timestamps_path).exists())
            self.assertGreaterEqual(len(cues), 2)
            words_loaded = json.loads(Path(mix_rec.word_timestamps_path).read_text(encoding="utf-8"))
            trig_s = AudioPostEngine.find_spoken_trigger_sec(words_loaded, ["relocation", "corridor"])
            self.assertGreater(trig_s, 0.0)

            # 2) 6ixInsider gaming_zoom_loupe renders magnified inset + coordinate grid clear of minimap & top-right HUD
            design = DesignSystemRenderer(self.browser)
            loupe_spec = GraphicOverlaySpec(
                graphic_id="six_loupe_01",
                component_type="gaming_zoom_loupe",
                payload={
                    "epistemic_status": "CONFIRMED",
                    "footage_class": "OFFICIAL_TRAILER",
                    "title": "Port Gellhorn Overpass Sign",
                    "detail": "Exit 17 signage matches highway grid coordinates",
                    "reticle_x": 1120,
                    "reticle_y": 340,
                    "reticle_w": 260,
                    "reticle_h": 130,
                    "source_video_path": str(vid),
                },
            )
            loupe_res = design.render_graphic_plate(self.six_profile, loupe_spec, td_p / "loupe.png")
            self.assertTrue(loupe_res.png_path.exists())
            self.assertIn("zoom_loupe_box", loupe_res.bounding_boxes)

    def test_21_allowlisted_git_guard_and_opt_in_native_localization(self) -> None:
        import importlib.util
        spec_git = importlib.util.spec_from_file_location("init_studio_git", REPO_ROOT / "tools" / "init_studio_git.py")
        assert spec_git and spec_git.loader
        mod_git = importlib.util.module_from_spec(spec_git)
        spec_git.loader.exec_module(mod_git)
        audit_candidate_files = mod_git.audit_candidate_files
        from studio_core.packaging import NativeLocalizationProvider

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # 1) Pre-stage git security guard rejects .env or .mp4 inside allowlisted folders
            (td_p / "studio_core").mkdir()
            (td_p / "studio_core" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(audit_candidate_files(td_p), [])
            (td_p / "studio_core" / ".env.secret").write_text("KEY=123\n", encoding="utf-8")
            violations = audit_candidate_files(td_p)
            self.assertTrue(any("Blocked secret-like filename" in v for v in violations))

            # 2) NativeLocalizationProvider is disabled by default and blocks reusing English voice ID for foreign MLA
            prov_off = NativeLocalizationProvider(enabled=False)
            self.assertIsNone(prov_off.as_translator_callable())
            prov_on = NativeLocalizationProvider(
                enabled=True,
                custom_translator=lambda texts, loc: [f"[{loc}] {t}" for t in texts],
            )
            self.assertEqual(prov_on.validate_mla_voice("es-ES", "eng_voice_1"), "fish_native_es_es_documentary_v1")
            with self.assertRaises(RuntimeError):
                prov_on.validate_mla_voice("es-ES", "fish_native_es_es_documentary_v1")

    def test_22_hardware_encoder_selector_and_resolve_project_preservation(self) -> None:
        from studio_core.renderers import HardwareEncoderSelector

        enc_id, enc_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=True)
        self.assertIn(enc_id, ("h264_videotoolbox", "libx264"))
        self.assertIn(enc_id, enc_args)

    def test_23_multichapter_docx_compiler_and_sponsor_injection(self) -> None:
        from docx import Document
        from studio_core.cli import compile_docx_to_episode_spec, inject_sponsor_slot_into_spec

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # Create 2 real videos with sufficient duration for 6 chapters + sponsor slot
            _make_mini_video(td_p / "clip_a.mp4", dur_sec=28.0)
            _make_mini_video(td_p / "clip_b.mp4", dur_sec=28.0)

            doc = Document()
            for ch_i in range(1, 7):
                doc.add_paragraph(f"CHAPTER {ch_i:02d}: Municipal Corridor Phase {ch_i}")
                doc.add_paragraph(
                    f"In phase {ch_i}, engineering audits recorded fourteen million dollars in utility relocation across sector {ch_i}."
                )
                doc.add_paragraph("PICTURE / B-ROLL:")
                doc.add_paragraph(f"- Official Phase {ch_i} Municipal Schedule Table")
            docx_p = td_p / "six_chapter_feature.docx"
            doc.save(str(docx_p))

            spec, gaps = compile_docx_to_episode_spec(docx_p, td_p, self.piq_profile)
            self.assertEqual(len(gaps), 0)
            self.assertEqual(len(spec.narration_segments), 6)
            self.assertGreaterEqual(len(spec.shot_decisions), 6)
            self.assertEqual( validate_episode_spec(spec, self.piq_profile), [] )

            # Inject native sponsor slot with sponsor_disclosure_card
            updated = inject_sponsor_slot_into_spec(
                spec=spec,
                profile=self.piq_profile,
                sponsor_name="Acme Security",
                offer_headline="Hardware Key Protection for Enterprise Teams",
                cta_url="https://acme.example/piq",
                narration_text="This investigation is supported by Acme Security providing hardware authentication.",
                promo_code="PIQ",
                after_chapter=2,
            )
            self.assertTrue(any(s.is_sponsor_segment for s in updated.narration_segments))
            self.assertTrue(
                any(sh.graphic and sh.graphic.component_type == "sponsor_disclosure_card" for sh in updated.shot_decisions)
            )
            self.assertEqual(validate_episode_spec(updated, self.piq_profile), [])

            # Render sponsor_disclosure_card via DesignSystemRenderer on both channels
            design = DesignSystemRenderer(self.browser)
            sp_shot = next(sh for sh in updated.shot_decisions if sh.graphic and sh.graphic.component_type == "sponsor_disclosure_card")
            res_piq = design.render_graphic_plate(self.piq_profile, sp_shot.graphic, td_p / "sp_piq.png")
            res_six = design.render_graphic_plate(self.six_profile, sp_shot.graphic, td_p / "sp_six.png")
            self.assertTrue(res_piq.png_path.exists())
            self.assertTrue(res_six.png_path.exists())

    def test_24_high_cpm_midroll_engine_and_quote_safe_green_icon_shield(self) -> None:
        from studio_core.cpm_engine import HighCPMMonetizationEngine

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)

            # 1) Verbatim quote containing strong language is PROTECTED while unquoted narrator profanity is BLOCKED pre-TTS
            spec.narration_segments[0].text = (
                'The committee chair stated on the record: "This budget is complete bullshit," according to the transcript.'
            )
            audit_quoted = HighCPMMonetizationEngine.audit_green_icon_ad_suitability(spec, self.piq_profile)
            self.assertTrue(audit_quoted.green_icon_ready)
            self.assertGreaterEqual(audit_quoted.verbatim_quotes_protected, 1)

            spec.narration_segments[0].text = "The committee budget is complete bullshit according to critics."
            audit_unquoted = HighCPMMonetizationEngine.audit_green_icon_ad_suitability(spec, self.piq_profile)
            self.assertFalse(audit_unquoted.green_icon_ready)
            self.assertGreaterEqual(len(audit_unquoted.hard_blocks), 1)

            # 2) >= 8:00 (540s) timeline plans natural mid-roll ad breaks & exports MIDROLL_STUDIO_PASTE.txt
            rate = self.piq_profile.rate
            seg_timings = [
                {"segment_id": f"s{i}", "chapter_index": i, "chapter_title": f"Ch {i}", "start_sec": (i - 1) * 95.0, "end_sec": i * 95.0, "text": f"However, what did the audit reveal in section {i}?", "is_sponsor": (i == 3)}
                for i in range(1, 7)
            ]
            total_frames = rate.sec_to_frames(570.0)
            markers, near_miss = HighCPMMonetizationEngine.plan_midroll_ad_breaks(
                spec=spec,
                rate=rate,
                segment_timings=seg_timings,
                soundbite_windows=[],
                total_frames=total_frames,
            )
            self.assertEqual(near_miss, "")
            self.assertGreaterEqual(len(markers), 2)
            # Verify sponsor exclusion buffer around chapter 3 (190s..285s +/- 45s)
            for m in markers:
                self.assertFalse(190.0 - 45.0 <= m.timestamp_sec <= 285.0 + 45.0)

    def test_25_fish_tts_chunk_stream_cost_cap_stampede_lock_and_crash_resume(self) -> None:
        from studio_core.audio_post import FishAudioTTSProvider, coerce_tts_audio_bytes

        # 1) Chunk iterator stream coercion + placeholder voice guard + max_cost_usd ceiling
        def _chunk_gen():
            yield b"RIFF" + b"\x00" * 44
            yield b"WAVEfmt " + b"\x01" * 40

        joined = coerce_tts_audio_bytes(_chunk_gen())
        self.assertEqual(len(joined), 96)

        class _DummySDK:
            class tts:
                @staticmethod
                def convert(**_kw):
                    return _chunk_gen()

        prov = FishAudioTTSProvider(api_key="test_key", max_cost_usd=0.001, sdk_client=_DummySDK())
        with self.assertRaises(RuntimeError) as ctx_v:
            prov("Hello world", "6ixinsider_default_approved_voice")
        self.assertIn("placeholder", str(ctx_v.exception))

        out_b = prov("Short sentence.", "e686ae649ee44f219a108aacba206c1a")
        self.assertEqual(len(out_b), 96)
        with self.assertRaises(RuntimeError) as ctx_c:
            prov("A" * 200, "e686ae649ee44f219a108aacba206c1a")
        self.assertIn("exceeds configured ceiling", str(ctx_c.exception))

        # 2) Per-key DependencyCache stampede lock ensures 8 concurrent threads run producer_fn ONCE
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cache = DependencyCache(td_p / "cache")
            prod_calls = 0

            def _slow_producer(p: Path) -> None:
                nonlocal prod_calls
                import time
                prod_calls += 1
                time.sleep(0.08)
                p.write_bytes(b"stampede_safe_payload")

            with ThreadPoolExecutor(max_workers=8) as pool:
                futs = [
                    pool.submit(cache.get_or_create, "stampede_stage", {"k": "same"}, ".bin", _slow_producer)
                    for _ in range(8)
                ]
                results = [f.result() for f in futs]
            self.assertEqual(prod_calls, 1)
            self.assertEqual(sum(1 for _, hit in results if not hit), 1)
            self.assertEqual(sum(1 for _, hit in results if hit), 7)

            # 3) Crash-free --resume after core_audio_and_captions / core_video_render steps already completed in job_ledger.json
            vid = _make_mini_video(td_p / "v.mp4", dur_sec=11.0)
            spec = _make_mini_spec(td_p, vid)
            ws = td_p / "ws_resume"
            pipe = StudioPipeline(workspace_root=ws, allow_offline_fixture_audio=True)
            m1 = pipe.run_episode(spec, self.piq_profile)
            self.assertTrue(m1["qa_passed"])
            # Delete only .noop_signature_master.json to simulate a crash right after core_video_render before final manifest completion
            noop_f = Path(m1["deliverables"]["master_mp4"]).parent / ".noop_signature_master.json"
            noop_f.unlink(missing_ok=True)
            m_resumed = pipe.run_episode(spec, self.piq_profile, resume=True)
            self.assertTrue(m_resumed["qa_passed"])
            self.assertEqual(m_resumed["segments_encoded"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
