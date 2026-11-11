"""
End-to-End Shared Multi-Channel Production Pipeline Orchestrator (`studio_core/pipeline.py`, v2.2.0)

Coordinates:
- Per-job exclusive flock (`per_job_lock`) & explicit mount binding (`StorageRouter`)
- Priority #1: Hard Pre-TTS `RealFootageRatioGate` (`>= 72%` real motion video, `<= 25%` still/rostrum shots)
  executed BEFORE any Fish Audio TTS spend
- v2.2.0 Green-Icon Ad-Suitability Shield: `HighCPMMonetizationEngine.audit_green_icon_ad_suitability`
  executed pre-TTS (protecting verbatim `"..."` quotes while blocking unquoted advertiser exclusions before 1 cent of TTS spend)
- Priority #5: Pre-TTS `SemanticBRollVerifier` midpoint frame OCR & visual scene classification
  (`*_broll_semantic_contact_sheet.png`) blocking slates and black frames before synthesis
- Live `FishAudioTTSProvider` auto-wired from `~/.gemini/.env` (`FISH_API_KEY`) with `--max-tts-cost-usd` cap
- Crash-Free `--resume`: Persists step receipts (`stems/audio_mix_receipt.json`, `deliverables/<ep>.cues.json`,
  `deliverables/render_execution_receipt.json`) and reloads them when `ledger.can_resume_skip(...)` is True
- v2.2.0 `8:00+` Mid-Roll Studio Paste Sheet & `CPMReadinessReport` generation
"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import resource
import shutil
import time
from typing import Any, Callable, Dict, List, Optional

import cv2
import numpy as np

from .audio_post import AudioMixReceipt, AudioPostEngine, FishAudioTTSProvider
from .broll_verifier import SemanticBRollVerifier
from .browser_worker import get_shared_browser_worker
from .cache_and_jobs import (
    DependencyCache,
    GlobalResourceBudget,
    JobLedger,
    StorageRouter,
    atomic_write_json,
    per_job_lock,
)
from .canonical_planner import CanonicalTimelinePlanner
from .cpm_engine import HighCPMMonetizationEngine
from .design_system import DesignSystemRenderer
from .evidence_qa import EvidenceQAGate
from .packaging import NativeLocalizationProvider, TruthfulPackagingEngine
from .renderers import FFmpegCanonicalRenderer, RenderExecutionReceipt, ResolveBackendAdapter
from .schemas import (
    CaptionCue,
    ChannelProfile,
    EpisodeSpec,
    compute_real_footage_metrics,
    sha256_file,
    sha256_json,
    validate_episode_spec,
)


class StudioPipeline:
    PIPELINE_VERSION = "2.2.0"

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
        stem_library_root: Optional[Path] = None,
        word_aligner_fn: Optional[Callable[[Path, float, float, str], list[dict[str, Any]]]] = None,
        enable_localization: bool = False,
        max_tts_cost_usd: float = 2.50,
    ):
        self.workspace_root = workspace_root.resolve()
        self.cache = DependencyCache(cache_root or (self.workspace_root / ".studio_cache"))
        self.budget = GlobalResourceBudget()
        self.configured_external_root = configured_external_root
        self.require_external_drive = require_external_drive
        self.allow_offline_fixture_audio = allow_offline_fixture_audio
        self.max_tts_cost_usd = float(max_tts_cost_usd)
        if tts_provider is None and not allow_offline_fixture_audio:
            self.tts_provider = FishAudioTTSProvider.from_env(max_cost_usd=self.max_tts_cost_usd)
        else:
            self.tts_provider = tts_provider
        self.translator_fn = translator_fn
        self.resolve_obj = resolve_obj
        self.stem_library_root = stem_library_root
        self.word_aligner_fn = word_aligner_fn
        self.enable_localization = enable_localization

    def _durable_episode_dir(self, spec: EpisodeSpec) -> Path:
        router = StorageRouter(
            episode_id=spec.episode_id,
            workspace_root=self.workspace_root,
            configured_external_root=self.configured_external_root,
            require_external_drive=self.require_external_drive,
        )
        return Path(router.bind_episode_mounts().durable_root)

    def has_valid_proxy_signoff(self, spec: EpisodeSpec) -> bool:
        durable_dir = self._durable_episode_dir(spec)
        receipt_p = durable_dir / "qa" / "proxy_signoff_receipt.json"
        if not receipt_p.exists():
            return False
        try:
            rec = json.loads(receipt_p.read_text(encoding="utf-8"))
            return bool(
                rec.get("approved") is True
                and rec.get("episode_id") == spec.episode_id
                and rec.get("spec_sha256") == spec.compute_spec_hash()
            )
        except Exception:
            return False

    def record_proxy_signoff(
        self,
        spec: EpisodeSpec,
        reviewer: str = "operator",
        notes: str = "Proxy preview, 20s opening clip, semantic B-roll sheet, and QA contact sheet verified.",
    ) -> Path:
        durable_dir = self._durable_episode_dir(spec)
        qa_dir = durable_dir / "qa"
        qa_dir.mkdir(parents=True, exist_ok=True)
        receipt_p = qa_dir / "proxy_signoff_receipt.json"
        spec_sha = spec.compute_spec_hash()
        spec.approval_state.approved = True
        spec.approval_state.episode_id = spec.episode_id
        spec.approval_state.revision_id = spec.revision_id
        spec.approval_state.spec_sha256 = spec_sha
        payload = {
            "approved": True,
            "episode_id": spec.episode_id,
            "revision_id": spec.revision_id,
            "spec_sha256": spec_sha,
            "reviewer": reviewer,
            "notes": notes,
            "approved_epoch": round(time.time(), 3),
        }
        atomic_write_json(receipt_p, payload)
        if (durable_dir / "episode_spec.json").exists():
            spec.save(durable_dir / "episode_spec.json")
        return receipt_p

    def run_episode(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        use_proxies: bool = False,
        resume: bool = False,
        enforce_two_stage_gate: bool = False,
        approve_master: bool = False,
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

        if approve_master:
            self.record_proxy_signoff(spec, reviewer="cli_approve_master")

        has_signoff = bool(
            approve_master
            or (
                spec.approval_state.approved
                and spec.approval_state.spec_sha256 in ("", spec.compute_spec_hash())
            )
            or self.has_valid_proxy_signoff(spec)
        )
        stage_gate_paused = bool(enforce_two_stage_gate and not use_proxies and not has_signoff)
        effective_use_proxies = True if stage_gate_paused else use_proxies

        lock_file = durable_dir / ".episode_job.lock"
        ledger_file = durable_dir / "job_ledger.json"
        if not resume and ledger_file.exists():
            ledger_file.unlink(missing_ok=True)

        with per_job_lock(lock_file, timeout_sec=15.0):
            # Step 0 (PRE-TTS EXTREME PRIORITY #1, GREEN-ICON AD SHIELD, & #5):
            # Validate source files, EpisodeSpec, Green-Icon Ad Suitability (quote-safe),
            # AND SemanticBRollVerifier BEFORE any Fish Audio TTS spend!
            for a in spec.assets:
                if not Path(a.original_path).exists():
                    from .renderers import TimelineAssemblyError
                    raise TimelineAssemblyError(f"Offline/missing source asset '{a.asset_id}': {a.original_path}")

            val_errors = validate_episode_spec(spec, profile)
            if val_errors:
                raise ValueError("Pre-TTS EpisodeSpec validation failed:\n- " + "\n- ".join(val_errors))

            ad_audit = HighCPMMonetizationEngine.audit_green_icon_ad_suitability(spec, profile)
            if not ad_audit.green_icon_ready:
                raise ValueError(
                    "Pre-TTS GreenIconAdSuitabilityGate blocked before TTS spend:\n- "
                    + "\n- ".join(ad_audit.hard_blocks)
                )

            qa_dir = durable_dir / "qa"
            broll_sem_report = SemanticBRollVerifier.audit_episode_broll(spec, profile, qa_dir, strict_slates=True)
            if not broll_sem_report["passed"]:
                raise ValueError(
                    "Pre-TTS SemanticBRollVerifier blocked slice(s): "
                    + "; ".join(broll_sem_report["blocking_failures"])
                )

            ledger = JobLedger(ledger_file)
            hits_before = self.cache.hits
            misses_before = self.cache.misses

            master_name = f"{spec.episode_id}_{'proxy_preview' if effective_use_proxies else 'master'}.mp4"
            durable_master = durable_dir / "deliverables" / master_name
            opening_20s_mp4 = durable_dir / "deliverables" / f"{spec.episode_id}_opening_20s_preview.mp4"
            noop_state_file = durable_dir / "deliverables" / f".noop_signature_{'proxy' if effective_use_proxies else 'master'}.json"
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
                    "mode": "proxy" if effective_use_proxies else "master",
                    "stage_gate_paused": stage_gate_paused,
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
                stem_library_root=self.stem_library_root,
                word_aligner_fn=self.word_aligner_fn,
            )
            browser = get_shared_browser_worker()
            browser.cache = self.cache
            design = DesignSystemRenderer(browser)
            ffmpeg_renderer = FFmpegCanonicalRenderer(self.cache, self.budget)

            try:
                # Step 1: Build Multi-Stem Audio + Word-Aligned Captions (with persisted receipt for crash-free --resume)
                stems_dir = durable_dir / "stems"
                captions_srt = durable_dir / "deliverables" / f"{spec.episode_id}.en.srt"
                captions_vtt = durable_dir / "deliverables" / f"{spec.episode_id}.en.vtt"
                mix_receipt_file = stems_dir / "audio_mix_receipt.json"
                cues_receipt_file = durable_dir / "deliverables" / f"{spec.episode_id}.cues.json"

                mix_box: Dict[str, Any] = {}

                def _step_audio():
                    mix_rec_local = audio_engine.build_episode_stems_and_mix(spec, profile, stems_dir)
                    cues_local = audio_engine.align_captions_post_timing(profile, mix_rec_local, captions_srt, captions_vtt)
                    atomic_write_json(mix_receipt_file, asdict(mix_rec_local))
                    atomic_write_json(cues_receipt_file, [asdict(c) for c in cues_local])
                    mix_box["mix"] = mix_rec_local
                    mix_box["cues"] = cues_local
                    return (
                        mix_rec_local.status,
                        Path(mix_rec_local.final_mix_wav),
                        (audio_engine.tts_calls_made == 0),
                        f"LUFS={mix_rec_local.final_integrated_lufs}",
                    )

                ledger.run_step("core_audio_and_captions", required=True, fn=_step_audio)
                if "mix" in mix_box and "cues" in mix_box:
                    mix_rec: AudioMixReceipt = mix_box["mix"]
                    cues: List[CaptionCue] = mix_box["cues"]
                elif mix_receipt_file.exists() and cues_receipt_file.exists():
                    mix_rec = AudioMixReceipt(**json.loads(mix_receipt_file.read_text(encoding="utf-8")))
                    cues = [CaptionCue(**c) for c in json.loads(cues_receipt_file.read_text(encoding="utf-8"))]
                else:
                    _step_audio()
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
                for sh in spec.shot_decisions:
                    if sh.graphic is not None and sh.graphic.graphic_id not in graphic_pngs:
                        cand_g = gfx_dir / f"{sh.graphic.graphic_id}.png"
                        if cand_g.exists():
                            graphic_pngs[sh.graphic.graphic_id] = cand_g
                        else:
                            design.render_graphic_plate(profile, sh.graphic, cand_g, captions_active=spec.caption_settings.enabled)
                            graphic_pngs[sh.graphic.graphic_id] = cand_g

                # Step 3: Build CanonicalEditPlan + Export FCPXML 1.10 + Render Video
                plan = CanonicalTimelinePlanner.build_canonical_plan(spec, profile, mix_rec, cues, graphic_pngs)
                plan_path = durable_dir / "canonical_edit_plan.json"
                plan.save(plan_path)
                spec.save(durable_dir / "episode_spec.json")

                fcpxml_path = durable_dir / "deliverables" / f"{spec.episode_id}_canonical.fcpxml"
                ResolveBackendAdapter.export_canonical_fcpxml(plan, fcpxml_path)
                resolve_status = ResolveBackendAdapter.assemble_and_verify_resolve(
                    self.resolve_obj, plan, fcpxml_path=fcpxml_path
                )

                scratch_mp4 = scratch_dir / master_name
                render_receipt_file = durable_dir / "deliverables" / f"render_execution_receipt_{'proxy' if effective_use_proxies else 'master'}.json"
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
                        use_proxies=effective_use_proxies,
                    )
                    StorageRouter.verified_promote(scratch_mp4, durable_master, remove_src=True)
                    rec.output_mp4 = str(durable_master)
                    FFmpegCanonicalRenderer.export_opening_preview_clip(durable_master, opening_20s_mp4, duration_sec=20.0)
                    atomic_write_json(render_receipt_file, asdict(rec))
                    render_box["receipt"] = rec
                    return "succeeded", durable_master, (rec.segments_encoded == 0), f"Encoded {rec.segments_encoded}/{rec.segments_total} segments ({rec.encoder_id})"

                t_enc0 = time.perf_counter()
                render_step_id = "core_video_render_proxy" if effective_use_proxies else "core_video_render_master"
                ledger.run_step(render_step_id, required=True, fn=_step_render)
                encode_elapsed = round(time.perf_counter() - t_enc0, 4)
                if "receipt" in render_box:
                    render_rec: RenderExecutionReceipt = render_box["receipt"]
                elif render_receipt_file.exists():
                    render_rec = RenderExecutionReceipt(**json.loads(render_receipt_file.read_text(encoding="utf-8")))
                    render_rec.segments_encoded = 0
                    render_rec.segments_reused_from_cache = render_rec.segments_total
                    if not opening_20s_mp4.exists() and durable_master.exists():
                        FFmpegCanonicalRenderer.export_opening_preview_clip(durable_master, opening_20s_mp4, duration_sec=20.0)
                else:
                    _step_render()
                    render_rec = render_box["receipt"]

                # Step 4: Blocking Evidence-Based QA Gate
                qa_receipt = EvidenceQAGate.audit_master(
                    durable_master, spec, plan, profile, qa_dir, is_proxy_render=effective_use_proxies
                )
                if not qa_receipt.passed:
                    raise RuntimeError("EvidenceQAGate failed: " + "; ".join(qa_receipt.failures))

                # Step 5: Core Packaging (3 Truthful Concepts + Mobile Sheet + 8:00+ Mid-Roll Studio Paste Sheet + CPM Readiness Report)
                pkg_engine = TruthfulPackagingEngine(browser, design)
                pkg_dir = durable_dir / "deliverables" / "packaging"
                clean_vid_asset = next((a for a in spec.assets if a.kind == "video"), None)
                ok_b, hero_bgr = False, None
                if clean_vid_asset and Path(clean_vid_asset.original_path).exists():
                    cap_b = cv2.VideoCapture(clean_vid_asset.original_path)
                    cap_b.set(cv2.CAP_PROP_POS_MSEC, 3800.0)
                    ok_b, hero_bgr = cap_b.read()
                    cap_b.release()
                if not ok_b or hero_bgr is None:
                    hero_bgr = np.full((1080, 1920, 3), 24, dtype=np.uint8)
                pkg_manifest = pkg_engine.generate_packaging_concepts(spec, profile, hero_bgr, pkg_dir)
                midroll_studio_files = HighCPMMonetizationEngine.export_midroll_studio_files(plan, pkg_dir)
                cpm_report_path = qa_dir / f"{spec.episode_id}_cpm_readiness_report.json"
                cpm_report = HighCPMMonetizationEngine.evaluate_episode_cpm_readiness(
                    spec=spec,
                    plan=plan,
                    profile=profile,
                    packaging_concepts=pkg_manifest["concepts"],
                    out_report_path=cpm_report_path,
                )

                # Step 6: Optional Resumable Post-Core Jobs (Companion Short & Opt-In Validated Localization)
                short_meta = None
                if spec.output_requests.companion_short and not effective_use_proxies:
                    short_manifest_file = durable_dir / "deliverables" / "short" / "short_manifest.json"

                    def _step_short():
                        nonlocal short_meta
                        short_meta = pkg_engine.build_companion_short(
                            spec, profile, audio_engine, self.budget, durable_dir / "deliverables" / "short"
                        )
                        return "succeeded", Path(short_meta["short_mp4"]), False, "Companion 9:16 Short built"

                    ledger.run_step("optional_companion_short", required=False, fn=_step_short)
                    if short_meta is None and short_manifest_file.exists():
                        short_meta = json.loads(short_manifest_file.read_text(encoding="utf-8"))

                loc_result = {"status": "skipped", "tracks": {}}
                if spec.output_requests.localized_subtitles:
                    active_translator = self.translator_fn
                    if active_translator is None and self.enable_localization:
                        loc_prov = NativeLocalizationProvider(enabled=True)
                        active_translator = loc_prov.as_translator_callable()

                    def _step_loc():
                        nonlocal loc_result
                        loc_result = audio_engine.export_validated_localization(
                            locales=spec.output_requests.localized_subtitles,
                            cues=cues,
                            translator_fn=active_translator,
                            out_dir=durable_dir / "deliverables" / "subtitles_localized",
                            rate=plan.rate,
                        )
                        return loc_result["status"], None, False, loc_result["detail"]

                    ledger.run_step("optional_localization", required=False, fn=_step_loc, max_retries=0)

            finally:
                browser.cache = None
                shutil.rmtree(scratch_dir / "segments", ignore_errors=True)

            if stage_gate_paused:
                overall_status = "awaiting_proxy_signoff"
            else:
                overall_status = "degraded" if mix_rec.status == "degraded" else "succeeded"

            deliverables = {
                "master_mp4": str(durable_master),
                "opening_20s_preview_mp4": str(opening_20s_mp4),
                "english_srt": str(captions_srt),
                "english_vtt": str(captions_vtt),
                "word_timestamps_json": mix_rec.word_timestamps_path,
                "canonical_fcpxml": str(fcpxml_path),
                "canonical_edit_plan": str(plan_path),
                "stems": mix_rec.stems,
                "qa_receipt": str(qa_dir / f"{spec.episode_id}_qa_receipt.json"),
                "qa_contact_sheet": qa_receipt.inspection_artifacts["qa_contact_sheet"],
                "broll_semantic_contact_sheet": broll_sem_report["semantic_contact_sheet"],
                "broll_semantic_report": str(qa_dir / f"{spec.episode_id}_broll_semantic_report.json"),
                "cpm_readiness_report": str(cpm_report_path),
                "midroll_studio_files": midroll_studio_files,
                "packaging_manifest": str(pkg_dir / "packaging_manifest.json"),
                "mobile_preview_sheet": pkg_manifest["mobile_preview_sheet"],
                "companion_short": short_meta,
                "localization": loc_result,
                "resolve_assembly": resolve_status,
            }

            if not stage_gate_paused:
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
                "stage_gate_paused": stage_gate_paused,
                "episode_id": spec.episode_id,
                "revision_id": spec.revision_id,
                "channel_id": profile.channel_id,
                "real_footage_metrics": compute_real_footage_metrics(spec),
                "cpm_readiness": asdict(cpm_report),
                "elapsed_total_sec": round(time.perf_counter() - t_start, 4),
                "encode_stage_sec": encode_elapsed,
                "tts_calls": audio_engine.tts_calls_made,
                "estimated_live_tts_cost_usd": mix_rec.estimated_live_tts_cost_usd,
                "alignment_calls": audio_engine.alignment_calls_made,
                "segments_total": render_rec.segments_total,
                "segments_reused_from_cache": render_rec.segments_reused_from_cache,
                "segments_encoded": render_rec.segments_encoded,
                "encoder_id": render_rec.encoder_id,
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
