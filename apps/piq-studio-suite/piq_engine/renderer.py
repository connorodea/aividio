from __future__ import annotations
"""
PIQ Stage 3 Renderer & Multi-Track DaVinci Resolve Engine (v2)
Enforces:
1. Upgrade 2 Native DaVinci Resolve Background Daemon Gate (`launch_resolve`):
   - Checks `ResolveTimelineDirector.ensure_headless_daemon(ipc_wait_sec=5.0)`.
   - Renders natively through DaVinci Resolve GPU Fusion + Fairlight + Optical Flow when connected,
     falling back to FFmpeg chapter concat ONLY if Resolve is unavailable / binary missing.
2. Dynamic Audio-Driven Clip Budgeting via BeatPlanner.
3. 1:1 1920x1080 Apple ProRes 4444 transparent V3 overlays via PlaywrightRenderer
   (including ROI 1 `sponsor_lower_third.html` and ROI 4 final-20s `end_screen_funnel.html`).
4. Blocking post-render self-audit (`PostAuditGate`).
"""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import threading
from pathlib import Path
from typing import Optional

from .beat_planner import BeatPlanner
from .compositor import CompositorGate
from .playwright_renderer import PlaywrightRenderer
from .post_audit import PostAuditGate

from piq_resolve_subagent import (
    AutonomousSelfHealer,
    CPMRetentionPlanner,
    OverlayChoreographer,
    ResolveTimelineDirector,
    TactileSoundDesigner,
    export_fcpxml_1_10,
)
from piq_showrunner import PIQMasterShowrunner


class Renderer:
    def __init__(self, build_dir: Path, launch_resolve: bool = False):
        self.build_dir = build_dir
        self.launch_resolve = launch_resolve
        self.graphics_dir = build_dir / "graphics_prores"
        self.graphics_dir.mkdir(parents=True, exist_ok=True)
        self.render_dir = build_dir / "chapter_renders"
        self.render_dir.mkdir(parents=True, exist_ok=True)
        self.tpl_dir = Path(__file__).parent / "templates"
        self.pw_renderer = PlaywrightRenderer(self.tpl_dir)
        self._pw_lock = threading.Lock()

    def _load_sponsor_and_tease_meta(self) -> tuple[Optional[dict], str]:
        sp_meta = None
        tease = ""
        sp_file = self.build_dir / "sponsor_slot_spec.json"
        if sp_file.exists():
            try:
                sp_meta = json.loads(sp_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        bp_file = self.build_dir / "director_blueprint.json"
        if bp_file.exists():
            try:
                bp_raw = json.loads(bp_file.read_text(encoding="utf-8"))
                if not sp_meta and isinstance(bp_raw.get("sponsor_slot"), dict):
                    sp_meta = bp_raw["sponsor_slot"]
                tease = str(bp_raw.get("next_investigation_tease", ""))
            except Exception:
                pass
        return sp_meta, tease

    def render_chapter_sequence(
        self,
        ch_idx: int,
        audio_info: dict,
        broll_clips: list[dict],
        is_final_chapter: bool = False,
        sponsor_meta: Optional[dict] = None,
        next_tease: str = "",
    ) -> Path:
        """Renders a single chapter sequence with dynamic cuts and Playwright ProRes 4444 overlays."""
        dur = float(audio_info["duration"])
        wav_path = Path(audio_info["wav_path"])
        ch_out = self.render_dir / f"ch{ch_idx:02d}_final.mp4"
        is_sponsor = bool(audio_info.get("is_sponsor_slot", False))

        beats = BeatPlanner.plan_chapter_beats(
            ch_idx, dur, is_sponsor_slot=is_sponsor, is_final_chapter=is_final_chapter
        )
        num_cuts = len(beats)
        cut_dur = dur / float(num_cuts)

        broll_merged = self.render_dir / f"ch{ch_idx:02d}_broll_merged.mp4"
        if not (broll_merged.exists() and broll_merged.stat().st_size > 10000):
            print(f"\n[CH {ch_idx:02d}] Rendering {num_cuts} dynamic beats ({dur:.2f}s, {cut_dur:.2f}s/beat)...")

            sub_beats = []
            for b_idx in range(num_cuts):
                cl = broll_clips[b_idx % len(broll_clips)]
                b_mp4 = self.render_dir / f"ch{ch_idx:02d}_beat{b_idx + 1}.mp4"
                slice_dur = cut_dur
                if not (b_mp4.exists() and b_mp4.stat().st_size > 10000):
                    vf = "scale=1920:1080:flags=lanczos,setsar=1/1,eq=contrast=1.05:saturation=1.02:brightness=-0.01,vignette=PI/5,format=yuv420p"
                    cmd_b = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", "0.0", "-t", f"{slice_dur:.4f}", "-i", cl["path"],
                        "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14",
                        str(b_mp4),
                    ]
                    CompositorGate.run_safe_ffmpeg(cmd_b)
                sub_beats.append(b_mp4)

            list_file = self.render_dir / f"ch{ch_idx:02d}_concat.txt"
            with open(list_file, "w", encoding="utf-8") as lf:
                for b in sub_beats:
                    lf.write(f"file '{b.resolve()}'\n")

            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(broll_merged),
                ],
                check=True,
            )

        # Render primary chapter overlay (ROI 1 sponsor_lower_third vs chapter_banner)
        primary_ov = self.graphics_dir / f"ch{ch_idx:02d}_{'sponsor' if is_sponsor else 'banner'}.mov"
        if is_sponsor:
            sp = sponsor_meta or {}
            brand = sp.get("brand_name") or "PARTNER"
            if not (primary_ov.exists() and primary_ov.stat().st_size > 1000):
                with self._pw_lock:
                    self.pw_renderer.render_to_prores4444(
                        "sponsor_lower_third.html",
                        {
                            "disclosure_badge": "SPONSORED PARTNER",
                            "sponsor_name": brand.upper(),
                            "headline": sp.get("offer_headline", "Exclusive Viewer Partner Offer"),
                            "subtext": f"Use code {sp.get('promo_code', 'PIQ')} — supports primary-source investigations",
                            "promo_label": f"CODE: {sp.get('promo_code', 'PIQ')}",
                            "offer_url": str(sp.get("offer_url", f"{brand.lower()}.com/piq")).replace("https://", ""),
                        },
                        primary_ov,
                        duration_sec=dur,
                    )
            ov_window_end = dur
        else:
            if not (primary_ov.exists() and primary_ov.stat().st_size > 1000):
                with self._pw_lock:
                    self.pw_renderer.render_to_prores4444(
                        "chapter_banner.html",
                        {
                            "kicker": f"CHAPTER {ch_idx:02d}",
                            "title": audio_info.get("title", f"CHAPTER {ch_idx:02d}"),
                            "subtitle": "POWER IN QUESTION RECORD",
                        },
                        primary_ov,
                        duration_sec=3.8,
                    )
            ov_window_end = 3.8

        # ROI 4: Composite Interactive 20-Second End-Screen Funnel on final chapter!
        if is_final_chapter and dur >= 20.0:
            es_dur = min(20.0, dur * 0.65)
            es_start = max(4.0, dur - es_dur)
            es_mov = self.graphics_dir / f"ch{ch_idx:02d}_end_screen_funnel.mov"
            if not (es_mov.exists() and es_mov.stat().st_size > 1000):
                with self._pw_lock:
                    self.pw_renderer.render_to_prores4444(
                        "end_screen_funnel.html",
                        {
                            "kicker": "NEXT INVESTIGATION // CONTINUING RECORD",
                            "next_video_tease": next_tease or "Watch the Connected Institutional Balance-Sheet Investigation Next",
                            "cta_subtext": "Open the recommended dossier below to trace where the liability moved next.",
                            "subscribe_label": "SUBSCRIBE FOR NEW FILINGS",
                        },
                        es_mov,
                        duration_sec=es_dur,
                    )
            cmd_ch = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(broll_merged),
                "-i", str(primary_ov),
                "-itsoffset", f"{es_start:.3f}", "-i", str(es_mov),
                "-i", str(wav_path),
                "-filter_complex",
                (
                    f"[0:v]format=yuv420p[base];"
                    f"[1:v]scale=1920:1080:flags=lanczos[ov1];"
                    f"[2:v]scale=1920:1080:flags=lanczos[ov2];"
                    f"[base][ov1]overlay=0:0:enable='between(t,0.0,{ov_window_end:.2f})':format=auto[vmid];"
                    f"[vmid][ov2]overlay=0:0:enable='between(t,{es_start:.2f},{dur:.2f})':format=auto[vout]"
                ),
                "-map", "[vout]", "-map", "3:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15", "-r", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
                "-t", f"{dur:.3f}",
                str(ch_out),
            ]
        else:
            cmd_ch = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(broll_merged),
                "-i", str(primary_ov),
                "-i", str(wav_path),
                "-filter_complex",
                f"[0:v]format=yuv420p[base];[1:v]scale=1920:1080:flags=lanczos[ov];[base][ov]overlay=0:0:enable='between(t,0.0,{ov_window_end:.2f})':format=auto[vout]",
                "-map", "[vout]", "-map", "2:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15", "-r", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
                "-t", f"{dur:.3f}",
                str(ch_out),
            ]

        CompositorGate.run_safe_ffmpeg(cmd_ch)
        print(f"  ✅ Rendered CH {ch_idx:02d}: {ch_out.name}")
        return ch_out

    def _prepare_and_assemble_davinci(self) -> tuple[ResolveTimelineDirector, dict]:
        out_dir = self.build_dir / "resolve_edit"
        out_dir.mkdir(parents=True, exist_ok=True)
        audio_mf = self.build_dir / "audio" / "audio_manifest.json"
        broll_mf = self.build_dir / "broll_manifest.json"
        sp_meta, next_tease = self._load_sponsor_and_tease_meta()

        director = ResolveTimelineDirector()
        if self.launch_resolve:
            daemon_status = director.ensure_headless_daemon(ipc_wait_sec=5.0)
            print(f"  🎬 Resolve Daemon Gate: {daemon_status['reason']}")
        else:
            connected = bool(director.connect(launch_headless_if_closed=False))
            daemon_status = {"connected": connected, "use_ffmpeg_fallback": not connected}

        if not (audio_mf.exists() and broll_mf.exists()):
            return director, {**daemon_status, "assembled": False}

        srt_candidates = list(self.build_dir.glob("*.srt"))
        srt_path = srt_candidates[0] if srt_candidates else None
        planner = CPMRetentionPlanner(fps=30)
        plan = planner.build_plan(
            episode_stem=self.build_dir.name,
            audio_manifest=json.loads(audio_mf.read_text(encoding="utf-8")),
            broll_manifest=json.loads(broll_mf.read_text(encoding="utf-8")),
            srt_path=srt_path,
            graphics_dir=out_dir / "graphics_prores4444",
            sfx_dir=out_dir / "sfx_48k",
            sponsor_meta=sp_meta,
            next_investigation_tease=next_tease,
        )
        healer = AutonomousSelfHealer(fps=30)
        healer.heal_plan(plan, receipts_out=out_dir / "autonomous_qa_receipts.json")
        plan.to_json(out_dir / "edit_decision_plan.json")
        fcpxml_path = export_fcpxml_1_10(plan, out_dir / "episode_master_multitrack.fcpxml")
        print(f"  🎬 Exported multi-track FCPXML 1.10: {fcpxml_path}")

        if daemon_status.get("connected"):
            master_vo = self.build_dir / "master_episode_narration_48k.wav"
            TactileSoundDesigner.generate_sfx_pack(
                out_dir / "sfx_48k",
                episode_duration_sec=plan.total_duration_sec,
                midroll_seconds=[s.timeline_sec for s in plan.midroll_slots],
                master_dialogue_wav=master_vo if master_vo.exists() else None,
            )
            choreo = OverlayChoreographer(self.tpl_dir)
            choreo.render_all_overlays(plan)
            asm = director.assemble_timeline(plan, srt_path=srt_path)
            return director, {**daemon_status, "assembled": bool(asm.get("connected")), "fps": plan.fps}

        return director, {**daemon_status, "assembled": False, "fps": plan.fps}

    def run_stage_3(self, chapters: list[dict], master_audio: Path, output_mp4: Path) -> Path:
        print("\n" + "=" * 70)
        print("STAGE 3: PRORES 4444 OVERLAYS, DAVINCI DAEMON GATE & MASTER EXPORT")
        print("=" * 70)

        exports_dir = Path.cwd() / "exports"
        try:
            if exports_dir.is_symlink() and not exports_dir.exists():
                exports_dir = self.build_dir.parent / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            exports_dir = self.build_dir.parent / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)

        # Upgrade 2: Attempt native DaVinci Resolve GPU render first when --launch-resolve or active Resolve is available!
        director, resolve_state = self._prepare_and_assemble_davinci()
        rendered_via_resolve = False
        if resolve_state.get("assembled") and not resolve_state.get("use_ffmpeg_fallback"):
            try:
                print("🚀 Rendering master MP4 natively via DaVinci Resolve Studio GPU Deliver Queue...")
                director.render_master_mp4(output_mp4, fps=int(resolve_state.get("fps", 30)))
                rendered_via_resolve = True
                print(f"🎉 NATIVE DAVINCI RESOLVE MASTER RENDER COMPLETE: {output_mp4.name}")
            except Exception as exc:
                print(f"⚠️ DaVinci Deliver notice ({exc}); falling back to FFmpeg chapter assembly.")

        if not rendered_via_resolve:
            sp_meta, next_tease = self._load_sponsor_and_tease_meta()
            manifest_file = self.build_dir / "broll_manifest.json"
            broll_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            broll_by_chapter = {}
            for item in broll_data:
                broll_by_chapter.setdefault(item["chapter"], []).append(item)

            audio_manifest = json.loads((self.build_dir / "audio" / "audio_manifest.json").read_text(encoding="utf-8"))
            audio_by_chapter = {item["chapter_index"]: item for item in audio_manifest}

            ch01_approved = exports_dir / "PowerInQuestion_Scene_01_Master_1080p.mp4"
            ch01_final = self.render_dir / "ch01_final.mp4"
            rendered_chapters = []

            total_chs = len(chapters)
            rendered_by_idx: dict[int, Path] = {}

            def _render_ch_worker(pos_and_ch: tuple[int, dict]) -> tuple[int, Path]:
                pos, ch = pos_and_ch
                ch_idx = ch["chapter_index"]
                is_last = pos == (total_chs - 1)
                audio_info = audio_by_chapter[ch_idx]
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
                    return ch_idx, ch_out

                ch_out = self.render_chapter_sequence(
                    ch_idx,
                    audio_info,
                    clips,
                    is_final_chapter=is_last,
                    sponsor_meta=sp_meta,
                    next_tease=next_tease,
                )
                dep_file.write_text(dep_sig, encoding="utf-8")
                return ch_idx, ch_out

            # Pre-render chapter banner / sponsor / end-screen ProRes 4444 overlays on the main thread
            # (Playwright sync_api greenlets are bound to the thread that calls start()), then run FFmpeg chapters in parallel!
            self.pw_renderer.start()
            try:
                for pos, ch in enumerate(chapters):
                    ch_idx = ch["chapter_index"]
                    is_last = pos == (total_chs - 1)
                    audio_info = audio_by_chapter[ch_idx]
                    dur = float(audio_info["duration"])
                    is_sponsor = bool(audio_info.get("is_sponsor_slot", False))
                    primary_ov = self.graphics_dir / f"ch{ch_idx:02d}_{'sponsor' if is_sponsor else 'banner'}.mov"
                    if not (primary_ov.exists() and primary_ov.stat().st_size > 1000):
                        if is_sponsor:
                            sp = sp_meta or {}
                            brand = sp.get("brand_name") or "PARTNER"
                            self.pw_renderer.render_to_prores4444(
                                "sponsor_lower_third.html",
                                {
                                    "disclosure_badge": "SPONSORED PARTNER",
                                    "sponsor_name": brand.upper(),
                                    "headline": sp.get("offer_headline", "Exclusive Viewer Partner Offer"),
                                    "subtext": f"Use code {sp.get('promo_code', 'PIQ')} — supports primary-source investigations",
                                    "promo_label": f"CODE: {sp.get('promo_code', 'PIQ')}",
                                    "offer_url": str(sp.get("offer_url", f"{brand.lower()}.com/piq")).replace("https://", ""),
                                },
                                primary_ov,
                                duration_sec=dur,
                            )
                        else:
                            self.pw_renderer.render_to_prores4444(
                                "chapter_banner.html",
                                {
                                    "kicker": f"CHAPTER {ch_idx:02d}",
                                    "title": audio_info.get("title", f"CHAPTER {ch_idx:02d}"),
                                    "subtitle": "POWER IN QUESTION RECORD",
                                },
                                primary_ov,
                                duration_sec=3.8,
                            )
                    if is_last and dur >= 20.0:
                        es_dur = min(20.0, dur * 0.65)
                        es_mov = self.graphics_dir / f"ch{ch_idx:02d}_end_screen_funnel.mov"
                        if not (es_mov.exists() and es_mov.stat().st_size > 1000):
                            self.pw_renderer.render_to_prores4444(
                                "end_screen_funnel.html",
                                {
                                    "kicker": "NEXT INVESTIGATION // CONTINUING RECORD",
                                    "next_video_tease": next_tease or "Watch the Connected Institutional Balance-Sheet Investigation Next",
                                    "cta_subtext": "Open the recommended dossier below to trace where the liability moved next.",
                                    "subscribe_label": "SUBSCRIBE FOR NEW FILINGS",
                                },
                                es_mov,
                                duration_sec=es_dur,
                            )
            finally:
                self.pw_renderer.close()

            with ThreadPoolExecutor(max_workers=min(4, max(1, total_chs))) as ch_pool:
                for ch_idx, ch_p in ch_pool.map(_render_ch_worker, list(enumerate(chapters))):
                    rendered_by_idx[ch_idx] = ch_p

            rendered_chapters = [rendered_by_idx[ch["chapter_index"]] for ch in chapters]

            print(f"\nConcatenating {len(rendered_chapters)} chapters into master episode MP4...")
            master_list_file = self.render_dir / "master_chapters_concat.txt"
            master_list_file.write_text(
                "".join(f"file '{ch_f.resolve()}'\n" for ch_f in rendered_chapters),
                encoding="utf-8",
            )
            fast_concat_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(master_list_file),
                "-c", "copy",
                str(output_mp4),
            ]
            proc_cat = subprocess.run(fast_concat_cmd, capture_output=True, text=True)
            if proc_cat.returncode != 0 or not output_mp4.exists() or output_mp4.stat().st_size < 10000:
                master_inputs = []
                filter_parts = []
                for i, ch_f in enumerate(rendered_chapters):
                    master_inputs.extend(["-i", str(ch_f)])
                    filter_parts.append(f"[{i}:v][{i}:a]")

                filter_concat = "".join(filter_parts) + f"concat=n={len(rendered_chapters)}:v=1:a=1[vout][aout]"
                cmd_master = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *master_inputs,
                    "-filter_complex", filter_concat,
                    "-map", "[vout]", "-map", "[aout]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15",
                    "-c:a", "aac", "-b:a", "320k", "-ar", "48000",
                    str(output_mp4),
                ]
                CompositorGate.run_safe_ffmpeg(cmd_master)
            print(f"🎉 MASTER EPISODE RENDER COMPLETE: {output_mp4.name}")

        export_p = exports_dir / output_mp4.name
        if output_mp4.resolve() != export_p.resolve():
            subprocess.run(["cp", str(output_mp4), str(export_p)], check=True)

        PostAuditGate.audit_final_master(output_mp4)

        try:
            stem = self.build_dir.name
            delivery = PIQMasterShowrunner.run_post_render_delivery(
                episode_slug=stem,
                build_dir=self.build_dir,
                master_mp4=output_mp4,
            )
            print(f"📦 Released to Desktop: {delivery.get('desktop_release_dir', 'done')}")
        except Exception as e:
            print(f"⚠️ Post-render delivery notice: {e}")

        subprocess.run(["open", str(output_mp4)], check=False)
        return output_mp4
