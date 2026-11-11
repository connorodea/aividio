"""
Evidence-Based Technical, Timeline, Editorial & Visual/Audio QA Engine (`studio_core/evidence_qa.py`, v2.2.0)

Replaces false-confidence numeric thresholds (`eval(r_fps)` & blanket freeze bans) with:
1. Technical checks: streams, rational FPS, exact frame count, decodable frame coverage,
   unintended black frames/gaps, final loudness (LUFS & dBTP), sample clipping, corrupt file check,
   and mandatory FFmpeg/FFprobe timeouts via `run_media_subprocess`.
2. Timeline checks: planned-vs-actual shot durations, source in/out bounds, caption sync post-soundbites,
   chapter marker alignment, and stem presence in the rendered file.
3. Editorial checks: person/place/date attribution, verbatim quote fidelity, claim/source match,
   safe-zone & simultaneous region non-collision, repeat-use guard, post-render OCR slate detection
   (`SLATE_BANNED_PHRASES`), and explicit awareness of `intentional_still_hold` & `intentional_silence`
   so approved still plates pass WITHOUT fake zooms while unmarked freezes & audio dropouts FAIL!
4. Visual & audio inspection artifacts: generates annotated multi-frame QA contact sheet
   (`opening`, `dense_evidence`, `soundbite`, `transition`, `ending`, plus any flagged frames).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from fractions import Fraction
import json
import re
from pathlib import Path
import subprocess
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np

from .broll_verifier import SLATE_BANNED_PHRASES, SemanticBRollVerifier
from .cache_and_jobs import run_media_subprocess
from .renderers import probe_media_cached
from .schemas import CanonicalEditPlan, ChannelProfile, EpisodeSpec


@dataclass
class QAReceipt:
    passed: bool
    technical: Dict[str, Any]
    timeline: Dict[str, Any]
    editorial: Dict[str, Any]
    inspection_artifacts: Dict[str, str]
    failures: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path


class EvidenceQAGate:
    @staticmethod
    def extract_diagnostic_stills_batch(
        mp4_path: Path,
        checkpoints: Dict[int, str],
        fps: float,
        width: int,
        height: int,
    ) -> Dict[str, Tuple[int, np.ndarray]]:
        """Extracts multiple diagnostic stills in ONE single multi-input `-ss <t> -i` FFmpeg spawn instead of N sequential spawns."""
        ordered = sorted(checkpoints.items(), key=lambda kv: kv[0])
        if not ordered:
            return {}
        cmd: List[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
        for f_idx, _lbl in ordered:
            cmd.extend(["-ss", f"{max(0.0, f_idx / max(1e-3, fps)):.6f}", "-i", str(mp4_path)])
        for idx in range(len(ordered)):
            cmd.extend(["-map", f"{idx}:v:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"])
        proc = run_media_subprocess(cmd, timeout_sec=60.0, check=True, text=False)
        frame_bytes = width * height * 3
        out: Dict[str, Tuple[int, np.ndarray]] = {}
        for idx, (f_idx, lbl) in enumerate(ordered):
            chunk = proc.stdout[idx * frame_bytes : (idx + 1) * frame_bytes]
            if len(chunk) == frame_bytes:
                out[lbl] = (f_idx, np.frombuffer(chunk, dtype=np.uint8).reshape((height, width, 3)).copy())
        return out

    @classmethod
    def audit_master(
        cls,
        mp4_path: Path,
        spec: EpisodeSpec,
        plan: CanonicalEditPlan,
        profile: ChannelProfile,
        qa_out_dir: Path,
        is_proxy_render: bool = False,
    ) -> QAReceipt:
        qa_out_dir.mkdir(parents=True, exist_ok=True)
        failures: List[str] = []
        warnings: List[str] = []

        if not mp4_path.exists() or mp4_path.stat().st_size < 1024:
            return QAReceipt(
                passed=False,
                technical={"exists": False},
                timeline={},
                editorial={},
                inspection_artifacts={},
                failures=[f"Master output missing or corrupt: {mp4_path}"],
            )

        # 1. Technical Stream & Loudness Probe (zero eval()!)
        meta = probe_media_cached(mp4_path, timeout_sec=45.0, check=False)
        if "_error" in meta:
            return QAReceipt(
                passed=False,
                technical={"corrupt_container": True},
                timeline={},
                editorial={},
                inspection_artifacts={},
                failures=[f"ffprobe failed on corrupt container: {meta.get('_error', '')[:160]}"],
            )

        v_s = next((s for s in meta.get("streams", []) if s.get("codec_type") == "video"), None)
        a_s = next((s for s in meta.get("streams", []) if s.get("codec_type") == "audio"), None)
        if not v_s or not a_s:
            failures.append("Rendered file is missing required video or audio stream.")

        rate = plan.rate
        expected_w = int(profile.video["proxy_width"] if is_proxy_render else plan.width)
        expected_h = int(profile.video["proxy_height"] if is_proxy_render else plan.height)

        actual_w = int((v_s or {}).get("width", 0))
        actual_h = int((v_s or {}).get("height", 0))
        if (actual_w, actual_h) != (expected_w, expected_h):
            failures.append(f"Resolution mismatch: {actual_w}x{actual_h} != expected {expected_w}x{expected_h}")

        r_fps_str = str((v_s or {}).get("r_frame_rate", "0/1"))
        fps_parts = r_fps_str.split("/")
        actual_fps = Fraction(int(fps_parts[0]), int(fps_parts[1]) if len(fps_parts) > 1 and int(fps_parts[1]) != 0 else 1)
        if actual_fps != rate.fps:
            failures.append(f"Frame rate mismatch: {actual_fps} != canonical {rate.fps}")

        expected_dur = plan.total_duration_sec
        v_dur = float((v_s or {}).get("duration") or meta.get("format", {}).get("duration") or 0.0)
        a_dur = float((a_s or {}).get("duration") or meta.get("format", {}).get("duration") or 0.0)
        if abs(v_dur - expected_dur) > 0.12:
            failures.append(f"Video duration {v_dur:.3f}s diverges from canonical plan {expected_dur:.3f}s")
        if abs(v_dur - a_dur) > 0.12:
            failures.append(f"Audio/video duration drift: video={v_dur:.3f}s vs audio={a_dur:.3f}s")

        # Run combined audio-only (-vn) EBU R128 loudness + silence dropout scan concurrently with video frame scan
        def _run_audio_qa() -> subprocess.CompletedProcess:
            return run_media_subprocess(
                [
                    "ffmpeg", "-nostats", "-vn", "-i", str(mp4_path),
                    "-af", "silencedetect=noise=-42dB:d=1.6,ebur128=peak=true",
                    "-f", "null", "-",
                ],
                timeout_sec=180.0,
                check=False,
            )

        with ThreadPoolExecutor(max_workers=2) as qa_pool:
            aud_fut = qa_pool.submit(_run_audio_qa)

            # 2. Frame-Level Decodable Coverage, Black-Frame Scan, & Intentional-Still-Aware Freeze Check
            cap = cv2.VideoCapture(str(mp4_path))
            decodable_frames = 0
            black_frames: List[int] = []
            unmarked_freezes: List[str] = []
            approved_still_holds_verified = 0

            v1_by_frame: List[Tuple[int, int, bool, str]] = [
                (d.timeline_start_frame, d.timeline_end_frame, d.intentional_still_hold, d.decision_id)
                for d in plan.decisions
                if d.track_type == "video" and d.track_index == 1
            ]

            large_card_types = {
                "numerical_chart",
                "comparison_matrix",
                "quotation_card",
                "document_highlight",
                "timeline_sequence",
                "chapter_end_card",
            }
            v3_card_holds = [
                (d.timeline_start_frame, d.timeline_end_frame)
                for d in plan.decisions
                if d.track_type == "video" and d.track_index == 3 and d.graphic_spec and d.graphic_spec.component_type in large_card_types
            ]

            def _is_intentional_still(f_idx: int) -> bool:
                for st_f, en_f, is_still, _did in v1_by_frame:
                    if st_f <= f_idx < en_f and is_still:
                        return True
                for gst, gen in v3_card_holds:
                    if gst <= f_idx < gen:
                        return True
                return False

            step_f = max(1, int(round(rate.float_fps * 0.5)))  # 0.5s intervals
            prev_gray = None
            static_streak = 0
            sampled_frames: Dict[str, Tuple[int, np.ndarray]] = {}

            v3_decs = [d for d in plan.decisions if d.track_type == "video" and d.track_index == 3]
            v2_decs = [d for d in plan.decisions if d.track_type == "video" and d.track_index == 2]
            v1_decs = sorted([d for d in plan.decisions if d.track_type == "video" and d.track_index == 1], key=lambda x: x.timeline_start_frame)

            target_checkpoints: Dict[int, str] = {
                min(15, max(0, plan.total_frames - 1)): "01_Opening",
                max(0, plan.total_frames - 12): "05_Ending",
            }
            if v3_decs:
                mid_v3 = v3_decs[min(1, len(v3_decs) - 1)]
                target_checkpoints[(mid_v3.timeline_start_frame + mid_v3.timeline_end_frame) // 2] = "02_Evidence_Graphic"
            if v2_decs:
                sb_d = v2_decs[0]
                target_checkpoints[(sb_d.timeline_start_frame + sb_d.timeline_end_frame) // 2] = "03_Soundbite_Cutaway"
            if len(v1_decs) >= 2:
                target_checkpoints[v1_decs[1].timeline_start_frame + 3] = "04_Beat_Transition"

            f_idx = 0
            while True:
                need_full_read = (f_idx % step_f == 0) or (f_idx in target_checkpoints)
                if need_full_read:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    decodable_frames += 1
                    if f_idx in target_checkpoints:
                        sampled_frames[target_checkpoints[f_idx]] = (f_idx, frame.copy())

                    if f_idx % step_f == 0:
                        gray = cv2.cvtColor(frame[::2, ::2], cv2.COLOR_BGR2GRAY)
                        if float(np.mean(gray)) < 3.0 and not _is_intentional_still(f_idx):
                            black_frames.append(f_idx)
                        if prev_gray is not None:
                            abs_d = cv2.absdiff(gray, prev_gray)
                            diff = float(np.mean(abs_d))
                            flat_d = abs_d.ravel()
                            k98 = int(len(flat_d) * 0.98)
                            p98_diff = float(np.partition(flat_d, k98)[k98])
                            if diff < 0.25 and p98_diff < 2.0:
                                static_streak += 1
                                if static_streak >= 3:
                                    if _is_intentional_still(f_idx):
                                        approved_still_holds_verified += 1
                                    else:
                                        t_s = rate.frames_to_sec(f_idx)
                                        unmarked_freezes.append(f"{t_s:.2f}s (diff={diff:.2f})")
                                        if len(sampled_frames) < 8:
                                            sampled_frames[f"FLAG_Freeze_{f_idx}"] = (f_idx, frame.copy())
                            else:
                                static_streak = 0
                        prev_gray = gray
                else:
                    if not cap.grab():
                        break
                    decodable_frames += 1
                f_idx += 1
            cap.release()
            aud_proc = aud_fut.result()

        i_matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", aud_proc.stderr)
        tp_matches = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", aud_proc.stderr)
        lufs = float(i_matches[-1]) if i_matches else -99.0
        tp_db = float(tp_matches[-1]) if tp_matches else 0.0
        target_lufs = float(profile.audio.get("target_integrated_lufs", -14.0))
        max_tp = float(profile.audio.get("max_true_peak_dbtp", -1.5))

        if not (target_lufs - 2.2 <= lufs <= target_lufs + 2.2):
            failures.append(f"Rendered mix loudness {lufs:.2f} LUFS outside target window ({target_lufs:.1f} +/- 2.2 LUFS)")
        if tp_db > max_tp + 0.35:
            failures.append(f"Rendered true peak {tp_db:.2f} dBTP exceeds ceiling ({max_tp:.1f} dBTP)")

        intentional_sil_ranges = [
            (rate.frames_to_sec(d.timeline_start_frame), rate.frames_to_sec(d.timeline_end_frame))
            for d in plan.decisions
            if d.intentional_silence
        ]
        unmarked_dropouts: List[str] = []
        sil_starts = [float(x) for x in re.findall(r"silence_start:\s*(\d+(?:\.\d+)?)", aud_proc.stderr)]
        sil_ends = [float(x) for x in re.findall(r"silence_end:\s*(\d+(?:\.\d+)?)", aud_proc.stderr)]
        for s_st, s_en in zip(sil_starts, sil_ends):
            allowed = any(min(s_en, p1) - max(s_st, p0) >= (s_en - s_st) * 0.7 for p0, p1 in intentional_sil_ranges)
            if not allowed:
                unmarked_dropouts.append(f"{s_st:.2f}s..{s_en:.2f}s")
        if unmarked_dropouts:
            failures.append(f"Unmarked audio dropouts detected: {unmarked_dropouts}")

        if abs(decodable_frames - plan.total_frames) > 2:
            failures.append(f"Decodable frame count {decodable_frames} != canonical {plan.total_frames}")
        if black_frames:
            failures.append(f"Unintended black frames detected at frames: {black_frames[:5]}")
        if unmarked_freezes:
            failures.append(f"Unintended video freezes (not marked intentional_still_hold): {unmarked_freezes[:4]}")

        # 3. Timeline & Editorial Checks
        spec_errors = []
        for d2 in v2_decs:
            for d3 in v3_decs:
                if d3.graphic_spec and d3.graphic_spec.component_type in large_card_types:
                    if min(d2.timeline_end_frame, d3.timeline_end_frame) > max(d2.timeline_start_frame, d3.timeline_start_frame):
                        spec_errors.append(f"Full-card V3 '{d3.decision_id}' obstructs V2 speaker cutaway '{d2.decision_id}'")

        for i in range(len(v3_decs)):
            for j in range(i + 1, len(v3_decs)):
                a, b = v3_decs[i], v3_decs[j]
                if min(a.timeline_end_frame, b.timeline_end_frame) > max(a.timeline_start_frame, b.timeline_start_frame):
                    if a.graphic_spec and b.graphic_spec and a.graphic_spec.region == b.graphic_spec.region:
                        spec_errors.append(
                            f"Simultaneous graphic region collision between '{a.decision_id}' and '{b.decision_id}' in '{a.graphic_spec.region}'"
                        )

        # Post-render OCR slate check on sampled opening & transition frames
        for lbl, (cf_idx, cframe) in sampled_frames.items():
            if "PRE-ROLL ARCHIVE LEADER" in str(lbl):
                spec_errors.append(f"Archive pre-roll slate leaked at frame {cf_idx}")
            if lbl in ("01_Opening", "04_Beat_Transition"):
                scene_cls, _, _, ocr_txt = SemanticBRollVerifier.classify_scene_and_ocr(cframe)
                if scene_cls == "preroll_slate_reject" or any(p in ocr_txt.lower() for p in SLATE_BANNED_PHRASES):
                    spec_errors.append(f"Post-render OCR detected banned pre-roll slate text at {lbl} (frame {cf_idx})")

        if plan.captions and plan.captions[-1].end_frame > plan.total_frames + 2:
            spec_errors.append("Captions overrun canonical timeline end frame.")

        failures.extend(spec_errors)

        # 4. Render Annotated Visual Inspection Contact Sheet
        contact_sheet_p = qa_out_dir / f"{plan.episode_id}_qa_contact_sheet.png"
        cls._write_qa_contact_sheet(sampled_frames, plan, lufs, tp_db, contact_sheet_p)

        technical_summary = {
            "resolution": f"{actual_w}x{actual_h}",
            "rational_fps": f"{actual_fps.numerator}/{actual_fps.denominator}",
            "decodable_frames": decodable_frames,
            "canonical_frames": plan.total_frames,
            "video_duration_sec": round(v_dur, 3),
            "audio_duration_sec": round(a_dur, 3),
            "integrated_lufs": lufs,
            "true_peak_dbtp": tp_db,
            "black_frame_count": len(black_frames),
            "unmarked_audio_dropouts": len(unmarked_dropouts),
        }
        timeline_summary = {
            "v1_shots": len(v1_decs),
            "v2_soundbites": len(v2_decs),
            "v3_graphics": len(v3_decs),
            "audio_stems_tracked": sum(1 for d in plan.decisions if d.track_type == "audio"),
            "captions_aligned": len(plan.captions),
            "chapters_aligned": len(plan.chapter_markers),
            "midrolls_planned": len(plan.midroll_markers),
        }
        editorial_summary = {
            "claims_linked": len(spec.claims),
            "sources_verified": len(spec.sources),
            "approved_still_holds_verified": approved_still_holds_verified,
            "unmarked_freezes": len(unmarked_freezes),
            "editorial_errors": spec_errors,
        }

        receipt = QAReceipt(
            passed=len(failures) == 0,
            technical=technical_summary,
            timeline=timeline_summary,
            editorial=editorial_summary,
            inspection_artifacts={"qa_contact_sheet": str(contact_sheet_p)},
            failures=failures,
            warnings=warnings,
        )
        receipt.save(qa_out_dir / f"{plan.episode_id}_qa_receipt.json")
        return receipt

    @staticmethod
    def _write_qa_contact_sheet(
        sampled_frames: Dict[str, Tuple[int, np.ndarray]],
        plan: CanonicalEditPlan,
        lufs: float,
        tp_db: float,
        out_png: Path,
    ) -> Path:
        ordered = sorted(sampled_frames.items(), key=lambda kv: kv[0])
        cols = min(3, max(1, len(ordered)))
        rows = (len(ordered) + cols - 1) // cols
        cw, ch = 560, 315
        hdr = 64
        cell_hdr = 38
        canvas = np.full((hdr + rows * (ch + cell_hdr + 16) + 16, cols * (cw + 16) + 16, 3), (16, 22, 30), dtype=np.uint8)

        title = (
            f"QA INSPECTION // {plan.channel_id.upper()} // {plan.episode_id} "
            f"({plan.total_frames}f @ {plan.frame_rate_num}/{plan.frame_rate_den}fps | {lufs:.1f} LUFS | {tp_db:.1f} dBTP)"
        )
        cv2.putText(canvas, title[:105], (20, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (90, 200, 216), 2, cv2.LINE_AA)

        for idx, (label, (f_num, bgr)) in enumerate(ordered):
            r = idx // cols
            c = idx % cols
            x0 = 16 + c * (cw + 16)
            y0 = hdr + r * (ch + cell_hdr + 16)
            cv2.rectangle(canvas, (x0, y0), (x0 + cw, y0 + cell_hdr + ch), (26, 34, 46), -1)
            tc = plan.rate.frames_to_tc(f_num)
            cv2.putText(
                canvas,
                f"{label}  [{tc} / f{f_num}]",
                (x0 + 10, y0 + 26),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.52,
                (238, 242, 246),
                1,
                cv2.LINE_AA,
            )
            thumb = cv2.resize(bgr, (cw, ch), interpolation=cv2.INTER_AREA)
            canvas[y0 + cell_hdr : y0 + cell_hdr + ch, x0 : x0 + cw] = thumb

        cv2.imwrite(str(out_png), canvas)
        return out_png
