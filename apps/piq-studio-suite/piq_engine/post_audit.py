"""
PIQ Post-Render Automated Self-Audit Gate (Upgraded v2 — Safe Rational FPS & Intentional-Still Support)
Eliminates unsafe `eval(r_fps)` and distinguishes explicit `intentional_still_ranges_sec` /
`intentional_silence_ranges_sec` from accidental freezes and dropouts.
"""
from __future__ import annotations

from fractions import Fraction
import json
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple
import cv2
import numpy as np


class PostAuditGate:
    @staticmethod
    def audit_final_master(
        mp4_path: Path,
        intentional_still_ranges_sec: Optional[List[Tuple[float, float]]] = None,
        intentional_silence_ranges_sec: Optional[List[Tuple[float, float]]] = None,
    ) -> dict:
        if not mp4_path.exists():
            raise RuntimeError(f"File does not exist: {mp4_path}")

        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration,size:stream=codec_type,codec_name,duration,r_frame_rate,width,height,channels,sample_rate",
            "-of", "json", str(mp4_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        meta = json.loads(res.stdout)

        v_stream = next((s for s in meta.get("streams", []) if s["codec_type"] == "video"), None)
        a_stream = next((s for s in meta.get("streams", []) if s["codec_type"] == "audio"), None)
        if not v_stream or not a_stream:
            raise RuntimeError("Missing video or audio stream in rendered master.")

        v_dur = float(v_stream.get("duration", meta["format"].get("duration", 0)))
        a_dur = float(a_stream.get("duration", meta["format"].get("duration", 0)))
        sync_diff = abs(v_dur - a_dur)
        if sync_diff > 0.15:
            raise RuntimeError(f"AUDIO/VIDEO SYNC VIOLATION: video={v_dur:.2f}s, audio={a_dur:.2f}s (diff {sync_diff:.2f}s > 0.15s)")

        w = int(v_stream.get("width", 0))
        h = int(v_stream.get("height", 0))
        if w != 1920 or h != 1080:
            raise RuntimeError(f"RESOLUTION VIOLATION: {w}x{h} != 1920x1080")

        r_fps = str(v_stream.get("r_frame_rate", "30/1"))
        parts = r_fps.split("/")
        fps_frac = Fraction(int(parts[0]), int(parts[1]) if len(parts) > 1 and int(parts[1]) != 0 else 1)
        fps_val = float(fps_frac)

        still_ok = intentional_still_ranges_sec or []
        sil_ok = intentional_silence_ranges_sec or []

        silence_cmd = ["ffmpeg", "-nostats", "-vn", "-i", str(mp4_path), "-af", "silencedetect=noise=-38dB:d=1.8", "-f", "null", "-"]
        silence_proc = subprocess.Popen(silence_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        cap = cv2.VideoCapture(str(mp4_path))
        fps = cap.get(cv2.CAP_PROP_FPS) or fps_val
        step_frames = max(1, int(round(fps * 0.5)))
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

        low_diff_streak = 0
        last_gray = None
        cur_f = 0
        while cur_f < total_frames:
            if cur_f % step_frames == 0:
                ret, frame = cap.read()
                if not ret or frame is None:
                    break
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if last_gray is not None:
                    diff = float(np.mean(cv2.absdiff(gray, last_gray)))
                    t_sec = cur_f / fps
                    in_approved_still = any(a <= t_sec <= b for a, b in still_ok)
                    if diff < 1.2 and not in_approved_still:
                        low_diff_streak += 1
                        if low_diff_streak >= 3:
                            cap.release()
                            silence_proc.kill()
                            raise RuntimeError(f"VIDEO FREEZE VIOLATION: 1.5s unmarked frozen window at {t_sec:.2f}s (diff={diff:.2f})")
                    else:
                        low_diff_streak = 0
                last_gray = gray
            else:
                if not cap.grab():
                    break
            cur_f += 1
        cap.release()

        _, silence_stderr = silence_proc.communicate()
        s_starts = [float(x) for x in re.findall(r"silence_start:\s*(\d+(?:\.\d+)?)", silence_stderr or "")]
        s_ends = [float(x) for x in re.findall(r"silence_end:\s*(\d+(?:\.\d+)?)", silence_stderr or "")]
        for st, en in zip(s_starts, s_ends):
            if not any(min(en, b) - max(st, a) >= (en - st) * 0.7 for a, b in sil_ok):
                raise RuntimeError(f"AUDIO DROPOUT DETECTED: {st:.2f}s..{en:.2f}s")

        return {
            "passed": True,
            "duration": v_dur,
            "sync_diff": sync_diff,
            "resolution": f"{w}x{h}",
            "fps": fps_val,
            "audio_channels": a_stream.get("channels"),
            "audio_sample_rate": a_stream.get("sample_rate"),
        }
