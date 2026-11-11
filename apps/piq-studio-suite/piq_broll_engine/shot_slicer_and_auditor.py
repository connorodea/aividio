"""
Adaptive Shot-Boundary Slicer & 5-Point Broadcast Auditor (`shot_slicer_and_auditor.py`)

Enforces `piq_engine`'s exact Stage 2 & Stage 3 invariants plus shot-boundary intelligence:
1. HSV Histogram Shot-Boundary Detection (`detect_clean_shot_windows`) so no sliced B-roll clip
   ever straddles an internal hard cut or graphic flash.
2. Startup OCR Canary (`run_ocr_canary`) matching `piq_engine/broll_auditor.py`.
3. Tighter Broadcast Safe-Zone Crop (`y = 12% to 76%`, `w = 74%`) with Haar Cascade face-centering
   (`0.15*iw <= face_cx <= 0.85*iw`), Lanczos `1920x1080 @ 30fps yuv420p`, `-crf 14`, and hard ban on `zoompan`.
4. 3-Frame `pytesseract` OCR check (`15%`, `50%`, `85%`), overall motion `> 1.8`, dense `0.5s` freeze check
   (`zero 1.5s windows with diff < 1.2` matching `PostAuditGate`), and Laplacian sharpness `>= 12.0`.
5. Global 3-Frame Cross-Pan 64-bit `dHash` deduplication (`Hamming distance >= min_hamming_distance`) +
   source time-window overlap protection + `schema_version: 3` `.audit.json`.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np
import pytesseract

BANNED_STRINGS = [
    "stream will begin", "click to download", "not been verified",
]


def run_ocr_canary() -> None:
    """Startup canary self-test verifying `pytesseract` catches banned text accurately."""
    test_img = np.full((150, 620, 3), 255, dtype=np.uint8)
    cv2.putText(
        test_img,
        "STATEMENTS NOT VERIFIED / CLICK TO DOWNLOAD",
        (18, 82),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (0, 0, 0),
        2,
    )
    txt = " ".join(pytesseract.image_to_string(test_img).lower().split())
    if "not verified" not in txt and "download" not in txt:
        raise RuntimeError("OCR CANARY FAILED: pytesseract did not detect banned canary phrase.")


class AdaptiveShotSlicerAndAuditor:
    def __init__(self, min_hamming_distance: int = 10):
        run_ocr_canary()
        self.min_hamming_distance = min_hamming_distance
        self.seen_hashes: Dict[str, Tuple[int, int, int]] = {}
        self.used_source_ranges: Dict[str, List[Tuple[float, float]]] = {}
        self._window_cache: Dict[Tuple[str, float], List[Tuple[float, float]]] = {}
        self._exhausted_sources: Set[Tuple[str, float]] = set()
        self.face_cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )

    @staticmethod
    def dhash(image: np.ndarray, hash_size: int = 8) -> int:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        resized = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
        diff = resized[:, 1:] > resized[:, :-1]
        return sum(1 << i for i, v in enumerate(diff.flatten()) if v)

    @staticmethod
    def hamming_distance(h1: int, h2: int) -> int:
        return bin(h1 ^ h2).count("1")

    @staticmethod
    def detect_clean_shot_windows(
        video_path: Path, min_window_sec: float = 5.6, hist_cut_threshold: float = 0.42
    ) -> List[Tuple[float, float]]:
        """
        Scans `video_path` at ~5 Hz using normalized HSV histograms to locate hard shot cuts,
        returning continuous single-shot `(start_sec, end_sec)` intervals `>= min_window_sec`.
        """
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            cap.release()
            return []

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames <= 0:
            cap.release()
            return []

        step_f = max(1, int(round(fps * 0.20)))  # sample every 0.20s
        cut_times: List[float] = [0.0]
        prev_hist = None

        for f_idx in range(0, total_frames, step_f):
            cap.set(cv2.CAP_PROP_POS_FRAMES, f_idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            small = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
            hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
            hist = cv2.calcHist([hsv], [0, 1], None, [24, 16], [0, 180, 0, 256])
            cv2.normalize(hist, hist)
            if prev_hist is not None:
                bhatt = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA))
                if bhatt >= hist_cut_threshold:
                    cut_times.append(round(f_idx / fps, 3))
            prev_hist = hist

        total_dur = round(total_frames / fps, 3)
        cut_times.append(total_dur)
        cap.release()

        windows: List[Tuple[float, float]] = []
        for a, b in zip(cut_times[:-1], cut_times[1:]):
            inner_a = a + (0.12 if a > 0.0 else 0.0)
            inner_b = b - (0.12 if b < total_dur else 0.0)
            if inner_b - inner_a >= min_window_sec:
                windows.append((round(inner_a, 2), round(inner_b, 2)))
        return windows

    def _overlaps_used_range(self, src_key: str, st_sec: float, end_sec: float) -> bool:
        for u_st, u_en in self.used_source_ranges.get(src_key, []):
            overlap = min(end_sec, u_en) - max(st_sec, u_st)
            if overlap > 0.50:
                return True
        return False

    def slice_and_audit_candidate(
        self,
        raw_src: Path,
        clip_id: str,
        out_mp4: Path,
        audit_json: Path,
        target_dur_sec: float = 6.0,
        start_override_sec: Optional[float] = None,
        apply_safe_zone_crop: bool = True,
        provider: str = "archival",
        source_url: str = "",
        enforce_dedup: bool = True,
    ) -> Optional[Dict]:
        """
        Finds a clean single-shot window in `raw_src`, applies safe-zone crop (when external video),
        runs the 5-point OCR/motion/freeze/sharpness/dHash gate, and writes `out_mp4` + `audit_json`.
        """
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        src_key = str(raw_src.resolve())
        win_key = (src_key, round(target_dur_sec, 1))

        if enforce_dedup and start_override_sec is None and win_key in self._exhausted_sources:
            return None

        if start_override_sec is not None:
            candidate_starts = [max(0.0, start_override_sec)]
        else:
            if win_key in self._window_cache:
                windows = self._window_cache[win_key]
            else:
                windows = self.detect_clean_shot_windows(raw_src, min_window_sec=target_dur_sec)
                self._window_cache[win_key] = windows
            if not windows:
                self._exhausted_sources.add(win_key)
                return None
            candidate_starts = []
            for w_st, w_en in windows:
                cur = w_st
                while cur + target_dur_sec <= w_en + 0.05:
                    candidate_starts.append(round(cur, 2))
                    cur += max(3.0, target_dur_sec)

        for st_sec in candidate_starts[:8]:
            end_sec = round(st_sec + target_dur_sec, 2)
            if enforce_dedup and self._overlaps_used_range(src_key, st_sec, end_sec):
                continue

            if apply_safe_zone_crop:
                self._encode_safe_zone_crop(raw_src, st_sec, target_dur_sec, out_mp4)
            else:
                if raw_src.resolve() != out_mp4.resolve():
                    cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{st_sec:.2f}", "-t", f"{target_dur_sec:.2f}", "-i", str(raw_src),
                        "-vf", "scale=1920:1080:flags=lanczos,fps=30,format=yuv420p",
                        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
                        str(out_mp4),
                    ]
                    if "zoompan" in " ".join(cmd).lower():
                        raise RuntimeError("Hard ban on FFmpeg zoompan.")
                    subprocess.run(cmd, check=True)

            verdict = self._verify_encoded_clip(clip_id, out_mp4, enforce_dedup=enforce_dedup)
            if verdict is not None:
                if enforce_dedup:
                    self.used_source_ranges.setdefault(src_key, []).append((st_sec, end_sec))
                payload = {
                    "schema_version": 3,
                    "dhash": verdict["dhash"],
                    "duration": round(target_dur_sec, 2),
                    "ocr_clean": True,
                    "ocr_excerpt": verdict.get("ocr_excerpt", ""),
                    "face_detected": verdict.get("face_detected", False),
                    "scene_type": verdict.get("scene_type", "broll_exterior_or_action"),
                    "motion_score": verdict["motion_score"],
                    "sharpness_score": verdict["sharpness_score"],
                    "provider": provider,
                    "source_url": source_url,
                }
                audit_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                return {**payload, "min_dist": verdict["min_dist"], "mid_frame": verdict["mid_frame"]}

            out_mp4.unlink(missing_ok=True)
        if enforce_dedup and start_override_sec is None:
            self._exhausted_sources.add(win_key)
        return None

    def _encode_safe_zone_crop(self, raw_src: Path, st_sec: float, dur_sec: float, out_mp4: Path) -> None:
        cap = cv2.VideoCapture(str(raw_src))
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, st_sec + min(1.0, dur_sec * 0.3)) * 1000.0)
        ok, frame = cap.read()
        cap.release()

        ih, iw = (1080, 1920) if (not ok or frame is None) else frame.shape[:2]
        face_cx: Optional[int] = None
        if ok and frame is not None:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = self.face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(48, 48))
            if len(faces) > 0:
                largest = max(faces, key=lambda b: b[2] * b[3])
                face_cx = int(largest[0] + largest[2] // 2)

        out_w = int(iw * 0.74)
        out_h = int(ih * 0.64)
        out_y = int(ih * 0.12)
        if face_cx is not None and (0.15 * iw <= face_cx <= 0.85 * iw):
            out_x = max(0, min(iw - out_w, int(face_cx - out_w // 2)))
        else:
            out_x = (iw - out_w) // 2

        vf = f"crop={out_w}:{out_h}:{out_x}:{out_y},scale=1920:1080:flags=lanczos,fps=30,format=yuv420p"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{st_sec:.2f}", "-t", f"{dur_sec:.2f}", "-i", str(raw_src),
            "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
            str(out_mp4),
        ]
        if "zoompan" in " ".join(cmd).lower():
            raise RuntimeError("Hard ban on FFmpeg zoompan.")
        subprocess.run(cmd, check=True)

    def _verify_encoded_clip(self, clip_id: str, clip_mp4: Path, enforce_dedup: bool = True) -> Optional[Dict]:
        cap = cv2.VideoCapture(str(clip_mp4))
        if not cap.isOpened():
            cap.release()
            return None

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_f < 45:
            cap.release()
            return None

        idx_a = max(2, int(total_f * 0.15))
        idx_m = max(10, int(total_f * 0.50))
        idx_b = min(total_f - 2, int(total_f * 0.85))

        sampled = {}
        for f_i in (idx_a, idx_m, idx_b):
            cap.set(cv2.CAP_PROP_POS_FRAMES, f_i)
            ok, fr = cap.read()
            if not ok or fr is None:
                cap.release()
                return None
            sampled[f_i] = fr

        fa, fm, fb = sampled[idx_a], sampled[idx_m], sampled[idx_b]
        motion_score = max(
            float(np.mean(cv2.absdiff(fa, fm))),
            float(np.mean(cv2.absdiff(fm, fb))),
            float(np.mean(cv2.absdiff(fa, fb))),
        )
        if motion_score <= 1.8:
            cap.release()
            return None

        sharpness = float(cv2.Laplacian(cv2.cvtColor(fm, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
        if sharpness < 12.0:
            cap.release()
            return None

        step_f = max(1, int(fps * 0.5))
        low_streak = 0
        prev_g = None
        for f_i in range(0, total_f, step_f):
            cap.set(cv2.CAP_PROP_POS_FRAMES, f_i)
            ok, fr = cap.read()
            if not ok or fr is None:
                break
            g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
            if prev_g is not None:
                if float(np.mean(cv2.absdiff(g, prev_g))) < 1.2:
                    low_streak += 1
                    if low_streak >= 3:
                        cap.release()
                        return None
                else:
                    low_streak = 0
            prev_g = g
        cap.release()

        combined_ocr = np.vstack([cv2.resize(f, (640, 360), interpolation=cv2.INTER_AREA) for f in (fa, fm, fb)])
        ocr_txt = " ".join(pytesseract.image_to_string(combined_ocr).lower().split())
        if any(b in ocr_txt for b in BANNED_STRINGS):
            return None

        cur_sig = (self.dhash(fa), self.dhash(fm), self.dhash(fb))
        min_dist = 64
        for existing_id, existing_sig in self.seen_hashes.items():
            if existing_id == clip_id:
                continue
            for hc in cur_sig:
                for hs in existing_sig:
                    d = self.hamming_distance(hc, hs)
                    if d < min_dist:
                        min_dist = d

        if enforce_dedup and min_dist < self.min_hamming_distance:
            return None

        gray_m = cv2.cvtColor(fm, cv2.COLOR_BGR2GRAY)
        faces_m = self.face_cascade.detectMultiScale(gray_m, 1.1, 5, minSize=(48, 48))
        has_face = len(faces_m) > 0
        sat_mean = float(np.mean(cv2.cvtColor(fm, cv2.COLOR_BGR2HSV)[:, :, 1]))
        scene_type = "talking_head_or_hearing" if has_face else ("document_or_monochrome" if sat_mean < 28.0 else "broll_exterior_or_action")

        self.seen_hashes[clip_id] = cur_sig
        return {
            "dhash": hex(cur_sig[1]),
            "min_dist": min_dist,
            "motion_score": round(motion_score, 2),
            "sharpness_score": round(sharpness, 2),
            "ocr_excerpt": ocr_txt[:140],
            "face_detected": has_face,
            "scene_type": scene_type,
            "mid_frame": fm,
        }
