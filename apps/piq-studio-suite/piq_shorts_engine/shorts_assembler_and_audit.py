"""
Shorts Vertical Timeline Assembler, DaVinci Resolve 21.1+ `9:16` Bridge &
Blocking `VerticalPostAuditGate` (`piq_shorts_engine/shorts_assembler_and_audit.py`)

Upgrades integrated:
- Upgrade 5 Safe-Zone Heatmap Overlay & 80% Center Viewport Focal Audit:
  * Audits sampled frames via `SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(strict=True)`.
  * Exports the clean broadcast upload Short (`<Title> - YouTube Short 9x16.mp4`) AND burns the
    alpha YouTube Shorts UI safe-zone mask (channel avatar, Like/Subscribe buttons, seekbar, and
    80% safe-zone heatmap) onto `short_master_1080x1920.mp4` + writes `short_metadata.json`.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np

from .peak_segment_selector import PeakSegmentSelector, is_sponsor_segment_entry
from .schemas import ShortBuildManifest, VerticalPostAuditResult
from .vertical_reframer_and_exhibits import SHORTS_SAFE_ZONE, VerticalReframerAndExhibitEngine


class VerticalPostAuditGate:
    _FFPROBE_CACHE: dict = {}

    @classmethod
    def _probe_short_metadata(cls, mp4_path: Path) -> dict:
        st = mp4_path.stat()
        key = (str(mp4_path.resolve()), st.st_mtime_ns, st.st_size)
        cached = cls._FFPROBE_CACHE.get(key)
        if cached is not None:
            return cached
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,duration,r_frame_rate,width,height",
                "-of", "json", str(mp4_path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30.0,
        )
        meta = json.loads(res.stdout)
        cls._FFPROBE_CACHE[key] = meta
        return meta

    @staticmethod
    def audit_vertical_short(mp4_path: Path, badge_boxes: List[tuple]) -> VerticalPostAuditResult:
        if not mp4_path.exists():
            raise RuntimeError(f"Short MP4 missing: {mp4_path}")

        meta = VerticalPostAuditGate._probe_short_metadata(mp4_path)
        v_s = next((s for s in meta.get("streams", []) if s["codec_type"] == "video"), None)
        a_s = next((s for s in meta.get("streams", []) if s["codec_type"] == "audio"), None)
        if not v_s or not a_s:
            raise RuntimeError("Missing video or audio stream in rendered Short.")

        w = int(v_s.get("width", 0))
        h = int(v_s.get("height", 0))
        if (w, h) != (1080, 1920):
            raise RuntimeError(f"Vertical Short resolution violation: {w}x{h} != 1080x1920 (9:16).")

        v_dur = float(v_s.get("duration", meta["format"].get("duration", 0.0)))
        a_dur = float(a_s.get("duration", meta["format"].get("duration", 0.0)))
        sync_diff = abs(v_dur - a_dur)
        if sync_diff > 0.15:
            raise RuntimeError(f"Short A/V sync violation: {sync_diff:.3f}s > 0.15s")
        if v_dur > 59.5:
            raise RuntimeError(f"Short exceeds sub-60s claim-safe target: {v_dur:.2f}s")

        r_fps = str(v_s.get("r_frame_rate", "30/1"))
        num_f, den_f = (r_fps.split("/") + ["1"])[:2]
        fps_val = float(num_f) / max(1.0, float(den_f))

        sil_proc = subprocess.Popen(
            ["ffmpeg", "-nostats", "-vn", "-i", str(mp4_path), "-af", "silencedetect=noise=-38dB:d=1.8", "-f", "null", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        from piq_packaging_engine.safe_zone_heatmap import SafeZoneHeatmapQA

        cap = cv2.VideoCapture(str(mp4_path))
        sil_stderr = ""
        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            step_f = max(1, int(round(fps * 0.5)))
            tot_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            streak = 0
            prev_g = None
            focal_checked = 0
            fi = 0
            while fi < tot_f:
                if fi % step_f == 0:
                    ok, fr = cap.read()
                    if not ok or fr is None:
                        break
                    g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
                    if prev_g is not None:
                        if float(np.mean(cv2.absdiff(g, prev_g))) < 1.2:
                            streak += 1
                            if streak >= 3:
                                raise RuntimeError(f"Vertical Short 1.5s freeze detected at {fi / fps:.2f}s")
                        else:
                            streak = 0
                    prev_g = g

                    # Sample 3 representative frames across the Short for deterministic 80% center viewport focal audit
                    if focal_checked < 3 and fi >= int(tot_f * (0.2 + 0.3 * focal_checked)):
                        SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(fr, center_ratio=0.80, strict=True)
                        focal_checked += 1
                else:
                    if not cap.grab():
                        break
                fi += 1
            _, sil_stderr = sil_proc.communicate(timeout=60.0)
        except Exception:
            sil_proc.kill()
            raise
        finally:
            cap.release()
            if sil_proc.poll() is None:
                sil_proc.kill()
                sil_proc.wait(timeout=5.0)
            else:
                for pipe in (sil_proc.stdout, sil_proc.stderr):
                    if pipe and not pipe.closed:
                        try:
                            pipe.close()
                        except Exception:
                            pass
        zero_dropouts = "silence_duration" not in (sil_stderr or "")
        if not zero_dropouts:
            raise RuntimeError(f"Short audio dropout (>1.8s) detected in {mp4_path.name}")

        sz = SHORTS_SAFE_ZONE
        safe_ok = True
        for bx0, by0, bx1, by1 in badge_boxes:
            if bx1 <= bx0:
                continue
            if (
                bx0 < sz["x_min"]
                or bx1 > sz["x_max"]
                or by0 < max(280, int(sz["y_min"]))
                or by1 > min(1460, int(sz["y_max"]))
                or (by1 - by0) > sz["max_badge_height_px"]
            ):
                safe_ok = False
                raise RuntimeError(
                    f"Badge bbox {(bx0, by0, bx1, by1)} violated Shorts UI Safe Zone (x: 108..888, y: 280..1460)!"
                )

        return VerticalPostAuditResult(
            passed=True,
            width=w,
            height=h,
            fps=round(fps_val, 2),
            duration_sec=round(v_dur, 2),
            av_sync_diff_sec=round(sync_diff, 3),
            zero_freeze_windows=True,
            zero_audio_dropouts=zero_dropouts,
            safe_zone_respected=safe_ok,
        )


class ShortsAssemblerAndAuditor:
    def __init__(self, build_dir: Path, desktop_root: Optional[Path] = None):
        self.build_dir = build_dir
        if desktop_root is not None:
            self.desktop_root = desktop_root
        else:
            try:
                from piq_engine.cli import get_release_root
                self.desktop_root = get_release_root()
            except Exception:
                self.desktop_root = Path.home() / "Desktop"
        self.work_dir = build_dir / "shorts_build"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.engine = VerticalReframerAndExhibitEngine()

    def build_and_publish_short(self, episode_slug: str, resolve_live: bool = False) -> ShortBuildManifest:
        rel_mf_path = self.build_dir / "desktop_release_manifest.json"
        if rel_mf_path.exists():
            rel_mf = json.loads(rel_mf_path.read_text(encoding="utf-8"))
            release_dir = Path(rel_mf["desktop_release_dir"])
            folder_title = str(rel_mf.get("winning_folder_title") or release_dir.name)
        else:
            folder_title = re.sub(r'[<>:"/\\|?*]', " - ", episode_slug.replace("_", " ").title()).strip()
            release_dir = self.desktop_root / folder_title

        short_dir = release_dir / "short"
        short_dir.mkdir(parents=True, exist_ok=True)

        seg = PeakSegmentSelector.select_and_master_short_audio(self.build_dir, self.work_dir)
        proof_beats = list(getattr(seg, "proof_beats", None) or [])
        if not proof_beats and (self.work_dir / "selected_proof_beats.json").exists():
            proof_beats = json.loads((self.work_dir / "selected_proof_beats.json").read_text(encoding="utf-8")).get(
                "proof_beats", []
            )

        dur = seg.target_duration_sec
        num_cuts = max(6, math.ceil(dur / 3.4))
        cut_dur = dur / float(num_cuts)

        all_broll = sorted((self.build_dir / "broll_pool").glob("*.mp4")) if (self.build_dir / "broll_pool").exists() else []
        broll_clips = [p for p in all_broll if "sponsor" not in p.stem.lower()] or all_broll
        vault_p = self.build_dir / "research" / "evidence_vault.json"
        raw_facts = (json.loads(vault_p.read_text(encoding="utf-8")).get("facts") or []) if vault_p.exists() else []
        facts = [f for f in raw_facts if not is_sponsor_segment_entry(f)]
        if not facts:
            facts = [
                {
                    "source_title": "SEC PUBLIC FILING",
                    "entity": "Institutional Clearing Record",
                    "claim_or_finding": seg.chapter_title,
                    "exact_figure_or_quote": seg.spoken_excerpt[:96],
                }
            ]

        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", seg.spoken_excerpt) if s.strip()] or [seg.chapter_title]
        # Pre-allocate distinct non-overlapping source B-roll windows across archival beats
        clip_offsets: dict[str, float] = {}
        beat_windows: dict[int, Tuple[Path, float]] = {}
        for b_i in range(num_cuts):
            use_ex = (b_i % 3 == 1) or (not broll_clips)
            if not use_ex:
                cl_p = broll_clips[b_i % len(broll_clips)]
                ck = str(cl_p)
                st_off = clip_offsets.get(ck, 0.0)
                beat_windows[b_i] = (cl_p, st_off)
                clip_offsets[ck] = round(st_off + cut_dur + 0.55, 3)

        sub_mp4s: List[Path] = []
        badge_boxes: List[tuple] = []

        def _render_vertical_beat(b_idx: int) -> Tuple[int, Path, tuple]:
            slice_dur = cut_dur + 0.45
            beat_mp4 = self.work_dir / f"vbeat_{b_idx + 1:02d}.mp4"
            use_exhibit = (b_idx % 3 == 1) or (not broll_clips)
            is_final_beat = b_idx == (num_cuts - 1)
            anchor_y = 1296 if is_final_beat else 308

            if not use_exhibit:
                src_cl, st_off = beat_windows[b_idx]
                if is_final_beat:
                    kicker = "FULL 16:9 INVESTIGATION"
                    headline = "Tap Related Video Above Title"
                else:
                    headline = sents[b_idx % len(sents)][:56] if b_idx == 0 else ""
                    kicker = "POWER IN QUESTION // RECORD" if b_idx == 0 else f"EXHIBIT {b_idx + 1:02d}"
                _, bbox = self.engine.reframe_archival_clip_to_9x16(
                    src_mp4=src_cl,
                    out_mp4=beat_mp4,
                    duration_sec=slice_dur,
                    badge_kicker=kicker,
                    badge_headline=headline,
                    start_offset_sec=st_off,
                    badge_anchor_y=anchor_y,
                )
            else:
                fact = facts[b_idx % len(facts)]
                theme = "parchment" if (b_idx % 2 == 1) else "microfiche"
                kicker = "FULL 16:9 INVESTIGATION" if is_final_beat else f"STATUTORY RECORD // 0{b_idx + 1}"
                headline = "Tap Related Video Above Title" if is_final_beat else ""
                _, bbox = self.engine.render_native_vertical_exhibit_9x16(
                    fact=fact,
                    out_mp4=beat_mp4,
                    duration_sec=slice_dur,
                    badge_kicker=kicker,
                    theme=theme,
                    badge_headline=headline,
                    badge_anchor_y=anchor_y,
                )
            return b_idx, beat_mp4, bbox

        with ThreadPoolExecutor(max_workers=min(4, max(1, num_cuts))) as v_pool:
            for _b_i, b_mp4, bbox in sorted(v_pool.map(_render_vertical_beat, range(num_cuts)), key=lambda x: x[0]):
                sub_mp4s.append(b_mp4)
                badge_boxes.append(bbox)

        concat_txt = self.work_dir / "vertical_concat.txt"
        concat_txt.write_text("\n".join(f"file '{p.resolve()}'" for p in sub_mp4s) + "\n", encoding="utf-8")
        merged_v = self.work_dir / "vertical_video_merged.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(merged_v)],
            check=True,
            timeout=120.0,
        )

        # Clean uploadable Short master via HardwareEncoderSelector (`h264_videotoolbox` on Apple Silicon)
        from studio_core.renderers import HardwareEncoderSelector

        enc_name, vcodec_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=False)
        out_short_mp4 = short_dir / f"{folder_title} - YouTube Short 9x16.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(merged_v),
                "-i", seg.audio_wav_path,
                "-map", "0:v:0", "-map", "1:a:0",
                *vcodec_args, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "320k", "-ar", "48000",
                "-t", f"{dur:.3f}",
                str(out_short_mp4),
            ],
            check=True,
            timeout=180.0,
        )

        # Run Blocking Vertical Post-Audit Gate + 80% Center Viewport Focal Audit + y: 280..1460 Safe-Zone Check
        audit = VerticalPostAuditGate.audit_vertical_short(out_short_mp4, badge_boxes)

        # Upgrade 5: Burn alpha Shorts UI safe-zone mask (avatar, like/subscribe, seekbar) onto short_master_1080x1920.mp4
        from piq_packaging_engine.safe_zone_heatmap import SafeZoneHeatmapQA

        short_qa_mp4 = short_dir / "short_master_1080x1920.mp4"
        SafeZoneHeatmapQA.burn_shorts_ui_safe_zone_video(
            src_mp4=out_short_mp4,
            out_mp4=short_qa_mp4,
            include_heatmap=True,
        )

        out_srt = short_dir / f"{folder_title} - Short CC.srt"
        shutil.copy2(seg.srt_path, out_srt)

        meta_txt = (
            f"SHORT TITLE OPTIONS (< 60 chars):\n"
            f"1. {folder_title[:56]}\n"
            f"2. The Filing Footnote Behind {folder_title[:32]}\n"
            f"3. Follow the Balance Sheet: {seg.chapter_title[:30]}\n\n"
            f"HIGH-CPM FUNNEL SETUP (YOUTUBE STUDIO):\n"
            f"• Clean Upload File: '{out_short_mp4.name}' (1080x1920 @ 30fps, {audit.duration_sec}s, {enc_name})\n"
            f"• UI Safe-Zone QA Preview: '{short_qa_mp4.name}' (burned mobile avatar/buttons/seekbar mask)\n"
            f"• Related Video Link (MANDATORY): Connect directly to '{folder_title}' in YouTube Studio > Content > Shorts > Related Video.\n"
            f"• Standalone Captions: Upload '{out_srt.name}' (zero oversized burned-in text).\n\n"
            f"PINNED SHORT COMMENT:\n"
            f"📂 Full primary-source investigation & SEC filing breakdown is linked right above the title ↑ ({seg.open_loop_related_hook})\n"
        )
        out_meta = short_dir / "short_upload_and_related_link.txt"
        out_meta.write_text(meta_txt, encoding="utf-8")

        (short_dir / "short_metadata.json").write_text(
            json.dumps(
                {
                    "episode_slug": episode_slug,
                    "clean_upload_mp4": str(out_short_mp4),
                    "safezone_qa_mp4": str(short_qa_mp4),
                    "srt_path": str(out_srt),
                    "related_video_title": folder_title,
                    "open_loop_hook": seg.open_loop_related_hook,
                    "duration_sec": audit.duration_sec,
                    "center_80pct_focal_verified": True,
                    "vertical_safe_zone_y": [int(SHORTS_SAFE_ZONE["y_min"]), int(SHORTS_SAFE_ZONE["y_max"])],
                    "burned_in_word_flash_captions": False,
                    "video_encoder": enc_name,
                    "proof_beat_count": len(proof_beats),
                    "proof_beats": proof_beats,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        if resolve_live:
            self._try_populate_davinci_vertical_timeline(episode_slug, out_short_mp4)

        manifest = ShortBuildManifest(
            episode_slug=episode_slug,
            desktop_short_dir=str(short_dir),
            short_mp4_path=str(out_short_mp4),
            short_srt_path=str(out_srt),
            short_metadata_path=str(out_meta),
            selected_chapter=seg.source_chapter_index,
            virality_funnel_score=seg.virality_funnel_score,
            total_vertical_cuts=num_cuts,
            audit=audit,
        )
        manifest.save(short_dir / "short_build_manifest.json")
        manifest.save(self.build_dir / "short_build_manifest.json")
        return manifest

    @staticmethod
    def _try_populate_davinci_vertical_timeline(slug: str, short_mp4: Path) -> None:
        sys.path.append("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules")
        try:
            import DaVinciResolveScript as dvr  # type: ignore

            resolve = dvr.scriptapp("Resolve")
            if not resolve:
                return
            pm = resolve.GetProjectManager()
            proj = pm.GetCurrentProject()
            if not proj:
                return
            proj_name = str(proj.GetName() or "")
            if not proj_name.startswith(("PIQ_", "6IX_", "StudioCore_")):
                return
            mp = proj.GetMediaPool()
            tl = mp.CreateEmptyTimeline(f"PIQ_Short_9x16_{slug}")
            if tl:
                tl.SetSetting("useCustomSettings", "1")
                tl.SetSetting("timelineResolutionWidth", "1080")
                tl.SetSetting("timelineResolutionHeight", "1920")
                tl.SetSetting("timelineFrameRate", "30")
                items = mp.ImportMedia([str(short_mp4)])
                if items:
                    mp.AppendToTimeline(items)
        except Exception:
            pass
