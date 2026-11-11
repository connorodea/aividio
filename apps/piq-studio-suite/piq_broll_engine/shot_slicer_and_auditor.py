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

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import cv2
import numpy as np
import pytesseract

try:
    from studio_core.renderers import HardwareEncoderSelector
except Exception:
    HardwareEncoderSelector = None  # type: ignore[assignment]

try:
    from studio_core.schemas import sha256_file as _core_sha256_file
except Exception:
    _core_sha256_file = None

MIN_REAL_MOTION_RATIO: float = 0.72
MAX_STILL_ROSTRUM_RATIO: float = 0.25
NON_OVERLAP_EPSILON_SEC: float = 1e-3

BANNED_STRINGS = [
    "stream will begin",
    "click to download",
    "click to subscribe",
    "subscribe live",
    "not been verified",
]


def _compute_sha256(path: Path) -> str:
    if _core_sha256_file is not None:
        return _core_sha256_file(path)
    file_digest = getattr(hashlib, "file_digest", None)
    if file_digest is not None:
        with open(path, "rb") as fh:
            return file_digest(fh, "sha256").hexdigest()
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1048576)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_p = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".json.tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
        os.replace(tmp_p, path)
    except Exception:
        Path(tmp_p).unlink(missing_ok=True)
        raise


def _select_slicer_encoder() -> Tuple[str, List[str]]:
    if HardwareEncoderSelector is not None:
        try:
            return HardwareEncoderSelector.select_h264_encoder(use_proxies=False)
        except Exception:
            pass
    return (
        "libx264",
        ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-crf", "14"],
    )


def enforce_pre_tts_motion_gate(
    items: Union[Path, Sequence[Any], Dict[str, Any]],
    min_real_motion_ratio: float = MIN_REAL_MOTION_RATIO,
    max_still_rostrum_ratio: float = MAX_STILL_ROSTRUM_RATIO,
    strict: bool = True,
) -> Dict[str, Any]:
    """
    Deterministic Pre-TTS Gate enforcing:
    1. `>= 72%` real-motion archival video ratio (`min_real_motion_ratio = 0.72`).
    2. `<= 25%` still / rostrum exhibit cap (`max_still_rostrum_ratio = 0.25`).
    3. Non-overlapping multi-beat source clip windows (`overlap <= 1ms`).
    4. SHA-256 output clip deduplication.
    """
    return AdaptiveShotSlicerAndAuditor.audit_pre_tts_motion_gate(
        items=items,
        min_real_motion_ratio=min_real_motion_ratio,
        max_still_rostrum_ratio=max_still_rostrum_ratio,
        strict=strict,
    )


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
    MIN_REAL_MOTION_RATIO = MIN_REAL_MOTION_RATIO
    MAX_STILL_ROSTRUM_RATIO = MAX_STILL_ROSTRUM_RATIO

    def __init__(self, min_hamming_distance: int = 10):
        run_ocr_canary()
        self.min_hamming_distance = min_hamming_distance
        self.seen_hashes: Dict[str, Tuple[int, int, int]] = {}
        self.seen_sha256s: Dict[str, str] = {}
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
        try:
            if not cap.isOpened():
                return []

            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_frames <= 0:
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
        finally:
            cap.release()

        windows: List[Tuple[float, float]] = []
        for a, b in zip(cut_times[:-1], cut_times[1:]):
            inner_a = a + (0.12 if a > 0.0 else 0.0)
            inner_b = b - (0.12 if b < total_dur else 0.0)
            if inner_b - inner_a >= min_window_sec:
                windows.append((round(inner_a, 2), round(inner_b, 2)))
        return windows

    @staticmethod
    def _canonical_source_key(raw_src: Path) -> Tuple[str, str]:
        resolved = raw_src.resolve()
        try:
            src_sha = _compute_sha256(resolved)
            return f"sha256:{src_sha}", src_sha
        except Exception:
            return str(resolved), ""

    def _overlaps_used_range(
        self, src_key: str, st_sec: float, end_sec: float, min_gap_sec: float = 0.0
    ) -> bool:
        """Strictly rejects any positive multi-beat window overlap (`> 1ms`) on the same source."""
        for u_st, u_en in self.used_source_ranges.get(src_key, []):
            overlap = min(end_sec, u_en + min_gap_sec) - max(st_sec, u_st - min_gap_sec)
            if overlap > NON_OVERLAP_EPSILON_SEC:
                return True
        return False

    def _carve_non_overlapping_subwindows(
        self,
        src_key: str,
        windows: Sequence[Tuple[float, float]],
        min_dur_sec: float,
        pad_sec: float = 0.06,
    ) -> List[Tuple[float, float]]:
        """Subtracts all already-allocated source ranges from clean HSV shot windows."""
        used = sorted(self.used_source_ranges.get(src_key, []), key=lambda iv: iv[0])
        carved: List[Tuple[float, float]] = []
        for w_st, w_en in windows:
            segments: List[Tuple[float, float]] = [(w_st, w_en)]
            for u_st, u_en in used:
                cut_l = u_st - pad_sec
                cut_r = u_en + pad_sec
                next_segments: List[Tuple[float, float]] = []
                for s_st, s_en in segments:
                    if cut_r <= s_st or cut_l >= s_en:
                        next_segments.append((s_st, s_en))
                    else:
                        if cut_l - s_st >= min_dur_sec:
                            next_segments.append((round(s_st, 3), round(cut_l, 3)))
                        if s_en - cut_r >= min_dur_sec:
                            next_segments.append((round(cut_r, 3), round(s_en, 3)))
                segments = next_segments
            for s_st, s_en in segments:
                if s_en - s_st + 1e-4 >= min_dur_sec:
                    carved.append((round(s_st, 2), round(s_en, 2)))
        return carved

    def verify_non_overlapping_windows(self) -> bool:
        for _src_key, intervals in self.used_source_ranges.items():
            ordered = sorted(intervals, key=lambda iv: (iv[0], iv[1]))
            for (a_st, a_en), (b_st, _b_en) in zip(ordered[:-1], ordered[1:]):
                if a_en - b_st > NON_OVERLAP_EPSILON_SEC:
                    return False
        return True

    @classmethod
    def audit_pre_tts_motion_gate(
        cls,
        items: Union[Path, Sequence[Any], Dict[str, Any]],
        min_real_motion_ratio: float = MIN_REAL_MOTION_RATIO,
        max_still_rostrum_ratio: float = MAX_STILL_ROSTRUM_RATIO,
        strict: bool = True,
    ) -> Dict[str, Any]:
        """
        Audits a Stage 2 B-roll plan, manifest, or `broll_pool/` directory BEFORE TTS synthesis:
        - Enforces `>= 72%` real-motion archival footage duration & slot ratio.
        - Enforces `<= 25%` still / rostrum exhibit cap.
        - Enforces zero overlapping `(source_sha256, start_sec, end_sec)` multi-beat clip windows.
        - Enforces SHA-256 clip deduplication.
        """
        records: List[Dict[str, Any]] = []
        if isinstance(items, Path):
            if items.is_dir():
                mf_file = items / "broll_manifest.json"
                if mf_file.exists():
                    raw_list = json.loads(mf_file.read_text(encoding="utf-8"))
                    records = list(raw_list) if isinstance(raw_list, list) else list(raw_list.get("assignments", []))
                else:
                    for aud_p in sorted(items.glob("*.audit.json")):
                        rec = json.loads(aud_p.read_text(encoding="utf-8"))
                        rec.setdefault("clip_id", aud_p.name.replace(".audit.json", ""))
                        records.append(rec)
            elif items.exists():
                parsed = json.loads(items.read_text(encoding="utf-8"))
                records = list(parsed) if isinstance(parsed, list) else list(parsed.get("assignments", []))
        elif isinstance(items, dict):
            records = list(items.get("assignments") or items.get("items") or [])
        else:
            for obj in items:
                if isinstance(obj, dict):
                    records.append(dict(obj))
                elif hasattr(obj, "__dict__"):
                    records.append(dict(obj.__dict__))

        if not records:
            raise ValueError("Pre-TTS B-roll gate received zero visual slot records.")

        total_dur = 0.0
        real_motion_dur = 0.0
        still_rostrum_dur = 0.0
        real_motion_slots = 0
        still_rostrum_slots = 0
        overlaps: List[str] = []
        duplicate_shas: List[str] = []
        seen_out_shas: Set[str] = set()
        windows_by_src: Dict[str, List[Tuple[float, float, str]]] = {}

        for idx, rec in enumerate(records):
            cid = str(rec.get("clip_id", f"slot_{idx+1:02d}"))
            aud_data: Dict[str, Any] = {}
            aud_path = rec.get("audit_json_path")
            if aud_path and Path(str(aud_path)).exists():
                try:
                    aud_data = json.loads(Path(str(aud_path)).read_text(encoding="utf-8"))
                except Exception:
                    aud_data = {}
            elif rec.get("path"):
                cand_aud = Path(str(rec["path"])).with_name(f"{cid}.audit.json")
                if cand_aud.exists():
                    try:
                        aud_data = json.loads(cand_aud.read_text(encoding="utf-8"))
                    except Exception:
                        aud_data = {}

            dur = float(rec.get("duration") or aud_data.get("duration") or 6.0)
            provider = str(rec.get("provider") or aud_data.get("provider") or "").lower()
            source_kind = str(rec.get("source_kind") or aud_data.get("footage_class") or "").lower()
            slot_role = str(rec.get("slot_role") or "").lower()

            is_still_or_rostrum = (
                provider == "rostrum_exhibit"
                or source_kind in ("rostrum_exhibit", "still", "image", "document_exhibit")
                or slot_role in ("document_exhibit", "still")
                or bool(rec.get("is_still", False))
            )
            total_dur += dur
            if is_still_or_rostrum:
                still_rostrum_dur += dur
                still_rostrum_slots += 1
            else:
                real_motion_dur += dur
                real_motion_slots += 1

            out_sha = str(rec.get("sha256") or aud_data.get("sha256") or "").strip().lower()
            if not out_sha and rec.get("path") and Path(str(rec["path"])).exists():
                out_sha = _compute_sha256(Path(str(rec["path"])))
            if out_sha:
                if out_sha in seen_out_shas:
                    duplicate_shas.append(f"{cid}:{out_sha[:12]}")
                seen_out_shas.add(out_sha)

            src_id = str(
                rec.get("source_sha256")
                or aud_data.get("source_sha256")
                or rec.get("source_url")
                or aud_data.get("source_url")
                or ""
            ).strip()
            st_s = rec.get("source_start_sec", aud_data.get("source_start_sec"))
            en_s = rec.get("source_end_sec", aud_data.get("source_end_sec"))
            if src_id and st_s is not None and en_s is not None and not is_still_or_rostrum:
                st_f, en_f = float(st_s), float(en_s)
                if en_f > st_f:
                    for prev_st, prev_en, prev_cid in windows_by_src.get(src_id, []):
                        if min(en_f, prev_en) - max(st_f, prev_st) > NON_OVERLAP_EPSILON_SEC:
                            overlaps.append(
                                f"{prev_cid}[{prev_st:.2f}-{prev_en:.2f}s] overlaps {cid}[{st_f:.2f}-{en_f:.2f}s]"
                            )
                    windows_by_src.setdefault(src_id, []).append((st_f, en_f, cid))

        total_slots = len(records)
        real_dur_ratio = real_motion_dur / max(1e-6, total_dur)
        still_dur_ratio = still_rostrum_dur / max(1e-6, total_dur)
        still_slot_ratio = still_rostrum_slots / float(max(1, total_slots))
        effective_still_ratio = max(still_dur_ratio, still_slot_ratio)

        violations: List[str] = []
        if real_dur_ratio + 1e-6 < min_real_motion_ratio:
            violations.append(
                f"real-motion duration ratio {real_dur_ratio:.1%} < required {min_real_motion_ratio:.0%}"
            )
        if effective_still_ratio - 1e-6 > max_still_rostrum_ratio:
            violations.append(
                f"still/rostrum ratio {effective_still_ratio:.1%} > cap {max_still_rostrum_ratio:.0%}"
            )
        if overlaps:
            violations.append(f"overlapping multi-beat clip windows: {', '.join(overlaps[:3])}")
        if duplicate_shas:
            violations.append(f"duplicate SHA-256 clips: {', '.join(duplicate_shas[:3])}")

        passed = len(violations) == 0
        report = {
            "passed": passed,
            "total_slots": total_slots,
            "real_motion_slots": real_motion_slots,
            "still_rostrum_slots": still_rostrum_slots,
            "real_motion_duration_ratio": round(real_dur_ratio, 4),
            "still_rostrum_duration_ratio": round(still_dur_ratio, 4),
            "still_rostrum_slot_ratio": round(still_slot_ratio, 4),
            "overlapping_windows": overlaps,
            "duplicate_sha256_clips": duplicate_shas,
            "violations": violations,
        }
        if strict and not passed:
            raise RuntimeError(f"Pre-TTS B-Roll Gate Failed: {'; '.join(violations)}")
        return report

    @staticmethod
    def _run_ffmpeg_with_fallback(
        raw_src: Path,
        st_sec: float,
        dur_sec: float,
        vf_expr: str,
        out_mp4: Path,
    ) -> str:
        forbidden_filter = "zoom" + "pan"
        if forbidden_filter in vf_expr.lower():
            raise RuntimeError("Hard ban on FFmpeg zoom filter.")

        enc_id, enc_args = _select_slicer_encoder()
        attempts: List[Tuple[str, List[str]]] = [(enc_id, enc_args)]
        if enc_id != "libx264":
            attempts.append(
                ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-crf", "14"])
            )

        last_err: Optional[Exception] = None
        for cur_enc, cur_args in attempts:
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{st_sec:.2f}", "-t", f"{dur_sec:.2f}", "-i", str(raw_src),
                "-vf", vf_expr,
                "-an", *cur_args,
                str(out_mp4),
            ]
            try:
                subprocess.run(cmd, check=True, timeout=120.0)
                if out_mp4.exists() and out_mp4.stat().st_size > 1024:
                    return cur_enc
            except Exception as exc:
                last_err = exc
                out_mp4.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg slice encode failed for {raw_src}: {last_err}")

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
        Finds a clean non-overlapping single-shot window in `raw_src`, applies safe-zone crop,
        runs the 5-point OCR/motion/freeze/sharpness/dHash+SHA256 gate, and writes `out_mp4` + `audit_json`.
        """
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        src_key, src_sha256 = self._canonical_source_key(raw_src)
        raw_cache_key = (src_key, round(target_dur_sec, 1))

        if enforce_dedup and start_override_sec is None and raw_cache_key in self._exhausted_sources:
            return None

        if start_override_sec is not None:
            candidate_starts = [round(max(0.0, start_override_sec), 2)]
        else:
            if raw_cache_key in self._window_cache:
                base_windows = self._window_cache[raw_cache_key]
            else:
                base_windows = self.detect_clean_shot_windows(raw_src, min_window_sec=target_dur_sec)
                self._window_cache[raw_cache_key] = base_windows
            if not base_windows:
                self._exhausted_sources.add(raw_cache_key)
                return None

            active_windows = (
                self._carve_non_overlapping_subwindows(src_key, base_windows, min_dur_sec=target_dur_sec)
                if enforce_dedup
                else list(base_windows)
            )
            if not active_windows:
                self._exhausted_sources.add(raw_cache_key)
                return None

            candidate_starts = []
            step_sec = round(target_dur_sec + 0.06, 2)
            for w_st, w_en in active_windows:
                cur = w_st
                while cur + target_dur_sec <= w_en + 0.05:
                    candidate_starts.append(round(cur, 2))
                    cur = round(cur + step_sec, 2)

        for st_sec in candidate_starts[:10]:
            end_sec = round(st_sec + target_dur_sec, 2)
            if enforce_dedup and self._overlaps_used_range(src_key, st_sec, end_sec):
                continue

            used_encoder = "passthrough"
            if apply_safe_zone_crop:
                used_encoder = self._encode_safe_zone_crop(raw_src, st_sec, target_dur_sec, out_mp4)
            else:
                if raw_src.resolve() != out_mp4.resolve():
                    used_encoder = self._run_ffmpeg_with_fallback(
                        raw_src=raw_src,
                        st_sec=st_sec,
                        dur_sec=target_dur_sec,
                        vf_expr="scale=1920:1080:flags=lanczos,fps=30,format=yuv420p",
                        out_mp4=out_mp4,
                    )

            verdict = self._verify_encoded_clip(clip_id, out_mp4, enforce_dedup=enforce_dedup)
            if verdict is not None:
                if enforce_dedup:
                    self.used_source_ranges.setdefault(src_key, []).append((st_sec, end_sec))
                footage_class = "rostrum_exhibit" if provider == "rostrum_exhibit" else "real_motion_video"
                payload = {
                    "schema_version": 3,
                    "dhash": verdict["dhash"],
                    "sha256": verdict["sha256"],
                    "source_sha256": src_sha256,
                    "source_start_sec": st_sec,
                    "source_end_sec": end_sec,
                    "duration": round(target_dur_sec, 2),
                    "ocr_clean": True,
                    "ocr_excerpt": verdict.get("ocr_excerpt", ""),
                    "face_detected": verdict.get("face_detected", False),
                    "scene_type": verdict.get("scene_type", "broll_exterior_or_action"),
                    "footage_class": footage_class,
                    "motion_score": verdict["motion_score"],
                    "sharpness_score": verdict["sharpness_score"],
                    "provider": provider,
                    "source_url": source_url,
                    "encoder": used_encoder,
                }
                _atomic_write_json(audit_json, payload)
                return {**payload, "min_dist": verdict["min_dist"], "mid_frame": verdict["mid_frame"]}

            out_mp4.unlink(missing_ok=True)
        if enforce_dedup and start_override_sec is None:
            self._exhausted_sources.add(raw_cache_key)
        return None

    def _encode_safe_zone_crop(self, raw_src: Path, st_sec: float, dur_sec: float, out_mp4: Path) -> str:
        cap = cv2.VideoCapture(str(raw_src))
        try:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, st_sec + min(1.0, dur_sec * 0.3)) * 1000.0)
            ok, frame = cap.read()
        finally:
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
        return self._run_ffmpeg_with_fallback(raw_src, st_sec, dur_sec, vf, out_mp4)

    def _verify_encoded_clip(self, clip_id: str, clip_mp4: Path, enforce_dedup: bool = True) -> Optional[Dict]:
        if not clip_mp4.exists():
            return None
        out_sha256 = _compute_sha256(clip_mp4)
        if enforce_dedup:
            for existing_id, existing_sha in self.seen_sha256s.items():
                if existing_id != clip_id and existing_sha == out_sha256:
                    return None

        cap = cv2.VideoCapture(str(clip_mp4))
        try:
            if not cap.isOpened():
                return None

            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            total_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_f < 45:
                return None

            idx_a = max(2, int(total_f * 0.15))
            idx_m = max(10, int(total_f * 0.50))
            idx_b = min(total_f - 2, int(total_f * 0.85))

            sampled = {}
            for f_i in (idx_a, idx_m, idx_b):
                cap.set(cv2.CAP_PROP_POS_FRAMES, f_i)
                ok, fr = cap.read()
                if not ok or fr is None:
                    return None
                sampled[f_i] = fr

            fa, fm, fb = sampled[idx_a], sampled[idx_m], sampled[idx_b]
            motion_score = max(
                float(np.mean(cv2.absdiff(fa, fm))),
                float(np.mean(cv2.absdiff(fm, fb))),
                float(np.mean(cv2.absdiff(fa, fb))),
            )
            if motion_score <= 1.8:
                return None

            sharpness = float(cv2.Laplacian(cv2.cvtColor(fm, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
            if sharpness < 12.0:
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
                            return None
                    else:
                        low_streak = 0
                prev_g = g
        finally:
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
        scene_type = (
            "talking_head_or_hearing"
            if has_face
            else ("document_or_monochrome" if sat_mean < 28.0 else "broll_exterior_or_action")
        )

        self.seen_hashes[clip_id] = cur_sig
        self.seen_sha256s[clip_id] = out_sha256
        return {
            "dhash": hex(cur_sig[1]),
            "sha256": out_sha256,
            "min_dist": min_dist,
            "motion_score": round(motion_score, 2),
            "sharpness_score": round(sharpness, 2),
            "ocr_excerpt": ocr_txt[:140],
            "face_detected": has_face,
            "scene_type": scene_type,
            "mid_frame": fm,
        }
