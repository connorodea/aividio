"""
End-to-End Shared Multi-Channel Production Pipeline Orchestrator (`studio_core/pipeline.py`)

Coordinates:
- Per-job exclusive flock (`per_job_lock`) & explicit mount binding (`StorageRouter`)
- Versioned `EpisodeSpec` validation (catching evidence gaps before synthesis!)
- Dependency-cached audio stems, transcript-aware pause handling, and caption alignment (`AudioPostEngine`)
- Single-owner browser rendering of profile-driven design components (`DesignSystemRenderer`)
- Unified `CanonicalEditPlan` generation (`CanonicalTimelinePlanner`)
- Dual-backend execution (`ResolveBackendAdapter` + `FFmpegCanonicalRenderer`) with no-op warm skip
- `EvidenceQAGate` technical/timeline/editorial/visual inspection
- Core release vs optional resumable derivatives (localization, Shorts, packaging)
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import resource
import shutil
import time
from typing import Any, Callable, Dict, Optional

import cv2

from .audio_post import AudioPostEngine
from .browser_worker import SingleOwnerBrowserWorker, get_shared_browser_worker
from .cache_and_jobs import (
    DependencyCache,
    GlobalResourceBudget,
    JobLedger,
    StorageRouter,
    atomic_write_json,
    per_job_lock,
)
from .canonical_planner import CanonicalTimelinePlanner
from .design_system import DesignSystemRenderer
from .evidence_qa import EvidenceQAGate
from .packaging import TruthfulPackagingEngine
from .renderers import FFmpegCanonicalRenderer, ResolveBackendAdapter
from .schemas import ChannelProfile, EpisodeSpec, sha256_file, sha256_json


class StudioPipeline:
    PIPELINE_VERSION = "2.0.0"

    def __init__(
        self,
        workspace_root: Path,
        cache_root: Optional[Path] = None,
        configured_external_root: Optional[Path] = None,
        require_external_drive: bool = False,
        allow_offline_fixture_audio: bool = False,
        tts_provider: Optional[Callable[[str, str, str], bytes]] = None,
        translator_fn: Optional[Callable[[list[str], str], list[str]]] = None,
        resolve_obj: Any = None,
    ):
        self.workspace_root = workspace_root.resolve()
        self.cache = DependencyCache(cache_root or (self.workspace_root / ".studio_cache"))
        self.budget = GlobalResourceBudget()
        self.configured_external_root = configured_external_root
        self.require_external_drive = require_external_drive
        self.allow_offline_fixture_audio = allow_offline_fixture_audio
        self.tts_provider = tts_provider
        self.translator_fn = translator_fn
        self.resolve_obj = resolve_obj

    def run_episode(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        use_proxies: bool = False,
        resume: bool = False,
    ) -> Dict[str, Any]:
        t_start = time.perf_counter()
        router = StorageRouter(
            episode_id=spec.episode_id,
            workspace_root=self.workspace_root,
            configured_external_root=self.configured_external_root,
            require_external_drive=self.require_external_drive,
        )
        mounts = router.bind_episode_mounts()
        durable_dir = Path(mounts.durable_root)
        scratch_dir = Path(mounts.scratch_root)

        lock_file = durable_dir / ".episode_job.lock"
        ledger_file = durable_dir / "job_ledger.json"
        if not resume and ledger_file.exists():
            ledger_file.unlink(missing_ok=True)

        with per_job_lock(lock_file, timeout_sec=15.0):
            ledger = JobLedger(ledger_file)
            hits_before = self.cache.hits
            misses_before = self.cache.misses

            # Fast No-Op Integrity Gate: if identical spec + profile + assets + intact master & QA receipt exist,
            # skip TTS, ASR/alignment, browser rendering, and FFmpeg encoding completely!
            master_name = f"{spec.episode_id}_{'proxy_preview' if use_proxies else 'master'}.mp4"
            durable_master = durable_dir / "deliverables" / master_name
            noop_state_file = durable_dir / "deliverables" / f".noop_signature_{'proxy' if use_proxies else 'master'}.json"
            asset_hashes = {
                a.asset_id: sha256_file(Path(a.original_path))
                for a in spec.assets
                if Path(a.original_path).exists()
            }
            episode_input_sig = sha256_json(
                {
                    "pipeline_v": self.PIPELINE_VERSION,
                    "spec_hash": spec.compute_spec_hash(),
                    "profile_hash": profile.profile_hash,
                    "asset_hashes": asset_hashes,
                    "mode": "proxy" if use_proxies else "master",
                }
            )

            if noop_state_file.exists() and durable_master.exists():
                saved_sig = json.loads(noop_state_file.read_text(encoding="utf-8"))
                if (
                    saved_sig.get("episode_input_sig") == episode_input_sig
                    and sha256_file(durable_master) == saved_sig.get("master_sha256")
                ):
                    elapsed_noop = round(time.perf_counter() - t_start, 4)
                    return {
                        "status": saved_sig.get("overall_status", "succeeded"),
                        "noop_fast_skip": True,
                        "episode_id": spec.episode_id,
                        "channel_id": profile.channel_id,
                        "elapsed_total_sec": elapsed_noop,
                        "tts_calls": 0,
                        "alignment_calls": 0,
                        "segments_encoded": 0,
                        "cache_hits_delta": 1,
                        "cache_misses_delta": 0,
                        "master_mp4": str(durable_master),
                        "qa_passed": True,
                        "deliverables": saved_sig.get("deliverables", {}),
                    }

            audio_engine = AudioPostEngine(
                cache=self.cache,
                tts_provider=self.tts_provider,
                allow_offline_fixture_audio=self.allow_offline_fixture_audio,
            )
            browser = get_shared_browser_worker()
            browser.cache = self.cache
            design = DesignSystemRenderer(browser)
            ffmpeg_renderer = FFmpegCanonicalRenderer(self.cache, self.budget)

            try:
                # Step 1: Validate Spec & Build Multi-Stem Audio + Captions
                stems_dir = durable_dir / "stems"
                captions_srt = durable_dir / "deliverables" / f"{spec.episode_id}.en.srt"
                captions_vtt = durable_dir / "deliverables" / f"{spec.episode_id}.en.vtt"

                mix_box: Dict[str, Any] = {}

                def _step_audio():
                    mix_rec = audio_engine.build_episode_stems_and_mix(spec, profile, stems_dir)
                    cues = audio_engine.align_captions_post_timing(profile, mix_rec, captions_srt, captions_vtt)
                    mix_box["mix"] = mix_rec
                    mix_box["cues"] = cues
                    return mix_rec.status, Path(mix_rec.final_mix_wav), (audio_engine.tts_calls_made == 0), f"LUFS={mix_rec.final_integrated_lufs}"

                ledger.run_step("core_audio_and_captions", required=True, fn=_step_audio)
                mix_rec = mix_box["mix"]
                cues = mix_box["cues"]

                # Step 2: Render Profile-Driven Design System Graphic Plates
                gfx_dir = durable_dir / "graphics"
                gfx_dir.mkdir(parents=True, exist_ok=True)
                graphic_pngs: Dict[str, Path] = {}

                def _step_graphics():
                    all_hit = True
                    for sh in spec.shot_decisions:
                        if sh.graphic is not None:
                            out_g = gfx_dir / f"{sh.graphic.graphic_id}.png"
                            r_g = design.render_graphic_plate(profile, sh.graphic, out_g, captions_active=spec.caption_settings.enabled)
                            graphic_pngs[sh.graphic.graphic_id] = out_g
                            if not r_g.cache_hit:
                                all_hit = False
                    return "succeeded", None, all_hit, f"Rendered {len(graphic_pngs)} graphic plates"

                ledger.run_step("core_graphics", required=True, fn=_step_graphics)

                # Step 3: Build CanonicalEditPlan + Export FCPXML 1.10 + Render Master Video
                plan = CanonicalTimelinePlanner.build_canonical_plan(spec, profile, mix_rec, cues, graphic_pngs)
                plan_path = durable_dir / "canonical_edit_plan.json"
                plan.save(plan_path)
                spec.save(durable_dir / "episode_spec.json")

                fcpxml_path = durable_dir / "deliverables" / f"{spec.episode_id}_canonical.fcpxml"
                ResolveBackendAdapter.export_canonical_fcpxml(plan, fcpxml_path)
                resolve_status = ResolveBackendAdapter.assemble_and_verify_resolve(self.resolve_obj, plan)

                scratch_mp4 = scratch_dir / master_name
                render_box: Dict[str, Any] = {}

                def _step_render():
                    rec = ffmpeg_renderer.render_plan(
                        plan=plan,
                        spec=spec,
                        profile=profile,
                        final_mix_wav=Path(mix_rec.final_mix_wav),
                        out_mp4=scratch_mp4,
                        scratch_dir=scratch_dir / "segments",
                        fcpxml_path=fcpxml_path,
                        use_proxies=use_proxies,
                    )
                    StorageRouter.verified_promote(scratch_mp4, durable_master, remove_src=True)
                    rec.output_mp4 = str(durable_master)
                    render_box["receipt"] = rec
                    return "succeeded", durable_master, (rec.segments_encoded == 0), f"Encoded {rec.segments_encoded}/{rec.segments_total} segments"

                t_enc0 = time.perf_counter()
                ledger.run_step("core_video_render", required=True, fn=_step_render)
                encode_elapsed = round(time.perf_counter() - t_enc0, 4)
                render_rec = render_box["receipt"]

                # Step 4: Blocking Evidence-Based QA Gate
                qa_dir = durable_dir / "qa"
                qa_receipt = EvidenceQAGate.audit_master(
                    durable_master, spec, plan, profile, qa_dir, is_proxy_render=use_proxies
                )
                if not qa_receipt.passed:
                    raise RuntimeError("EvidenceQAGate failed: " + "; ".join(qa_receipt.failures))

                # Step 5: Core Packaging (3 Truthful Concepts + Mobile Sheet)
                pkg_engine = TruthfulPackagingEngine(browser, design)
                pkg_dir = durable_dir / "deliverables" / "packaging"
                # Extract clean un-composited hero frame from primary source video asset (never from overlay-composited master!)
                clean_vid_asset = next((a for a in spec.assets if a.kind == "video"), None)
                ok_b, hero_bgr = False, None
                if clean_vid_asset and Path(clean_vid_asset.original_path).exists():
                    cap_b = cv2.VideoCapture(clean_vid_asset.original_path)
                    cap_b.set(cv2.CAP_PROP_POS_MSEC, 3800.0)
                    ok_b, hero_bgr = cap_b.read()
                    cap_b.release()
                if not ok_b or hero_bgr is None:
                    import numpy as np
                    hero_bgr = np.full((1080, 1920, 3), 24, dtype=np.uint8)
                pkg_manifest = pkg_engine.generate_packaging_concepts(spec, profile, hero_bgr, pkg_dir)

                # Step 6: Optional Resumable Post-Core Jobs (Companion Short & Validated Localization)
                short_meta = None
                if spec.output_requests.companion_short and not use_proxies:
                    def _step_short():
                        nonlocal short_meta
                        short_meta = pkg_engine.build_companion_short(
                            spec, profile, audio_engine, self.budget, durable_dir / "deliverables" / "short"
                        )
                        return "succeeded", Path(short_meta["short_mp4"]), False, "Companion 9:16 Short built"

                    ledger.run_step("optional_companion_short", required=False, fn=_step_short)

                loc_result = {"status": "skipped", "tracks": {}}
                if spec.output_requests.localized_subtitles:
                    def _step_loc():
                        nonlocal loc_result
                        loc_result = audio_engine.export_validated_localization(
                            locales=spec.output_requests.localized_subtitles,
                            cues=cues,
                            translator_fn=self.translator_fn,
                            out_dir=durable_dir / "deliverables" / "subtitles_localized",
                            rate=plan.rate,
                        )
                        return loc_result["status"], None, False, loc_result["detail"]

                    ledger.run_step("optional_localization", required=False, fn=_step_loc, max_retries=0)

            finally:
                browser.cache = None
                shutil.rmtree(scratch_dir / "segments", ignore_errors=True)

            overall_status = "degraded" if mix_rec.status == "degraded" else "succeeded"
            deliverables = {
                "master_mp4": str(durable_master),
                "english_srt": str(captions_srt),
                "english_vtt": str(captions_vtt),
                "canonical_fcpxml": str(fcpxml_path),
                "canonical_edit_plan": str(plan_path),
                "stems": mix_rec.stems,
                "qa_receipt": str(qa_dir / f"{spec.episode_id}_qa_receipt.json"),
                "qa_contact_sheet": qa_receipt.inspection_artifacts["qa_contact_sheet"],
                "packaging_manifest": str(pkg_dir / "packaging_manifest.json"),
                "mobile_preview_sheet": pkg_manifest["mobile_preview_sheet"],
                "companion_short": short_meta,
                "localization": loc_result,
                "resolve_assembly": resolve_status,
            }

            atomic_write_json(
                noop_state_file,
                {
                    "episode_input_sig": episode_input_sig,
                    "master_sha256": sha256_file(durable_master),
                    "overall_status": overall_status,
                    "deliverables": deliverables,
                },
            )

            peak_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
            inter_mb = round(
                sum(f.stat().st_size for f in durable_dir.rglob("*") if f.is_file()) / (1024 * 1024),
                2,
            )

            manifest_out = {
                "status": overall_status,
                "noop_fast_skip": False,
                "episode_id": spec.episode_id,
                "revision_id": spec.revision_id,
                "channel_id": profile.channel_id,
                "elapsed_total_sec": round(time.perf_counter() - t_start, 4),
                "encode_stage_sec": encode_elapsed,
                "tts_calls": audio_engine.tts_calls_made,
                "estimated_live_tts_cost_usd": mix_rec.estimated_live_tts_cost_usd,
                "alignment_calls": audio_engine.alignment_calls_made,
                "segments_total": render_rec.segments_total,
                "segments_reused_from_cache": render_rec.segments_reused_from_cache,
                "segments_encoded": render_rec.segments_encoded,
                "cache_hits_delta": self.cache.hits - hits_before,
                "cache_misses_delta": self.cache.misses - misses_before,
                "peak_rss_mb": peak_rss_mb,
                "durable_bundle_mb": inter_mb,
                "mounts": asdict(mounts),
                "audio_mix": asdict(mix_rec),
                "render_execution": asdict(render_rec),
                "qa_passed": qa_receipt.passed,
                "deliverables": deliverables,
            }
            atomic_write_json(durable_dir / "release_manifest.json", manifest_out)
            return manifest_out
