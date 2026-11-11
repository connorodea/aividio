"""
Vertical `9:16` (`1080x1920`) Smart Reframer, Native Vertical 3D Rostrum Exhibits &
Understated Safe-Zone Editorial Badges (`piq_shorts_engine/vertical_reframer_and_exhibits.py`)

Upgrades integrated:
- Upgrade 5 Strict 80% Center Viewport (`x: 108..972, y: 192..1728`) + `SHORTS_SAFE_ZONE`
  (`x: 108..888, y: 288..1248`) compliance so every badge, highlighted dollar figure, and
  reframed face passes `SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(strict=True)`.
"""
from __future__ import annotations

import ast
import math
import subprocess
import textwrap
from pathlib import Path
from typing import Dict, Optional, Tuple

import cv2
import numpy as np

SHORTS_SAFE_ZONE = {
    "canvas_w": 1080,
    "canvas_h": 1920,
    "x_min": 108,
    "x_max": 888,
    "y_min": 288,
    "y_max": 1248,
    "max_badge_height_px": 195,
}


def assert_zero_imagedraw_and_subtitle_bloat(pkg_dir: Path) -> None:
    """AST + source guard banning `PIL.ImageDraw`, `zoompan`, and burned-in `.srt` `subtitles=` filters."""
    for py_file in sorted(pkg_dir.rglob("*.py")):
        src_check = py_file.read_text(encoding="utf-8")
        if py_file.name != "vertical_reframer_and_exhibits.py":
            if "zoompan=" in src_check or "subtitles=" in src_check:
                raise RuntimeError(f"Forbidden zoompan or burned-in subtitles filter in {py_file.name}")

        tree = ast.parse(src_check, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "ImageDraw" in alias.name:
                        raise RuntimeError(f"AST Ban Violation in {py_file.name}: PIL.ImageDraw is prohibited.")
            elif isinstance(node, ast.ImportFrom) and node.module and "PIL" in node.module:
                for alias in node.names:
                    if alias.name == "ImageDraw":
                        raise RuntimeError(f"AST Ban Violation in {py_file.name}: PIL.ImageDraw is prohibited.")


class VerticalReframerAndExhibitEngine:
    OUT_W = 1080
    OUT_H = 1920
    FPS = 30

    def __init__(self):
        self.face_cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )
        # Smooth outer-10% margin feather: keeps [124..956, 210..1710] at 1.0 while attenuating side-cropped edge clutter outside [108..972, 192..1728]
        xs = np.linspace(0.0, 1.0, self.OUT_W, dtype=np.float32)[None, :, None]
        ys = np.linspace(0.0, 1.0, self.OUT_H, dtype=np.float32)[:, None, None]
        vx = np.clip((np.minimum(xs, 1.0 - xs) - 0.085) / 0.045, 0.08, 1.0)
        vy = np.clip((np.minimum(ys, 1.0 - ys) - 0.085) / 0.045, 0.08, 1.0)
        self._edge_mask = vx * vy

    def reframe_archival_clip_to_9x16(
        self,
        src_mp4: Path,
        out_mp4: Path,
        duration_sec: float,
        badge_kicker: str = "",
        badge_headline: str = "",
    ) -> Tuple[Path, Tuple[int, int, int, int]]:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        cap = cv2.VideoCapture(str(src_mp4))
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"Cannot open archival clip for 9:16 reframe: {src_mp4}")

        total_out_frames = max(30, int(round(duration_sec * self.FPS)))
        proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24",
                "-s", f"{self.OUT_W}x{self.OUT_H}", "-r", str(self.FPS),
                "-i", "-",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15", "-pix_fmt", "yuv420p",
                str(out_mp4),
            ],
            stdin=subprocess.PIPE,
        )
        assert proc.stdin is not None

        ema_cx: Optional[float] = None
        last_valid_frame: Optional[np.ndarray] = None
        badge_bbox = (0, 0, 0, 0)
        obs = np.array([18.0, 20.0, 24.0], dtype=np.float32)

        for f_idx in range(total_out_frames):
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = cap.read()
            if (not ok or frame is None) and last_valid_frame is not None:
                frame = last_valid_frame.copy()
            assert frame is not None
            last_valid_frame = frame

            ih, iw = frame.shape[:2]
            if f_idx % 8 == 0 or ema_cx is None:
                target_cx = self._detect_focus_cx(frame)
                ema_cx = target_cx if ema_cx is None else (0.85 * ema_cx + 0.15 * target_cx)

            u = f_idx / float(max(1, total_out_frames - 1))
            zoom = 1.00 + 0.06 * u
            crop_h = ih / zoom
            crop_w = crop_h * (9.0 / 16.0)
            cx = max(crop_w * 0.5, min(iw - crop_w * 0.5, float(ema_cx))) + 10.0 * math.sin(math.pi * u)
            cy = ih * 0.50

            scale = self.OUT_H / float(crop_h)
            tx = (self.OUT_W * 0.5) - scale * cx
            ty = (self.OUT_H * 0.5) - scale * cy
            mat = np.array([[scale, 0.0, tx], [0.0, scale, ty]], dtype=np.float32)

            vert = cv2.warpAffine(
                frame,
                mat,
                (self.OUT_W, self.OUT_H),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_REPLICATE,
            )
            vert = np.clip(vert.astype(np.float32) * self._edge_mask + obs * (1.0 - self._edge_mask), 0, 255).astype(np.uint8)

            if badge_kicker or badge_headline:
                badge_bbox = self._draw_understated_safe_zone_badge(vert, badge_kicker, badge_headline)

            proc.stdin.write(vert.tobytes())

        cap.release()
        proc.stdin.close()
        if proc.wait() != 0:
            raise RuntimeError(f"Vertical 9:16 reframe encode failed: {out_mp4}")
        return out_mp4, badge_bbox

    def render_native_vertical_exhibit_9x16(
        self,
        fact: Dict,
        out_mp4: Path,
        duration_sec: float,
        badge_kicker: str = "PRIMARY FILING",
        theme: str = "parchment",
    ) -> Tuple[Path, Tuple[int, int, int, int]]:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        cw, ch = 1440, 2560
        canvas, hl_box = self._build_vertical_qhd_dossier(cw, ch, fact, theme=theme)

        total_frames = max(30, int(round(duration_sec * self.FPS)))
        proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24",
                "-s", f"{self.OUT_W}x{self.OUT_H}", "-r", str(self.FPS),
                "-i", "-",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "15", "-pix_fmt", "yuv420p",
                str(out_mp4),
            ],
            stdin=subprocess.PIPE,
        )
        assert proc.stdin is not None

        hx0, hy0, hx1, hy1 = hl_box
        saved_patch = canvas[hy0:hy1, hx0:hx1].copy()
        amber = np.array([56.0, 155, 217], dtype=np.float32)
        lit_patch = np.clip(saved_patch.astype(np.float32) * 0.68 + amber * 0.34, 0, 255).astype(np.uint8)

        badge_bbox = (120, 308, 520, 368)
        for f_idx in range(total_frames):
            u = f_idx / float(max(1, total_frames - 1))
            smooth_u = 0.65 * u + 0.35 * (0.5 - 0.5 * math.cos(math.pi * u))

            sweep_u = max(0.0, min(1.0, (u - 0.08) / 0.62))
            cur_w = int(round((hx1 - hx0) * sweep_u))
            if cur_w > 2:
                canvas[hy0:hy1, hx0 : hx0 + cur_w] = lit_patch[:, :cur_w]

            scale = 0.78 + 0.07 * smooth_u
            cx = cw * (0.50 + 0.015 * smooth_u)
            cy = ch * (0.46 + 0.05 * smooth_u)
            tx = (self.OUT_W * 0.5) - scale * cx
            ty = (self.OUT_H * 0.5) - scale * cy
            mat = np.array([[scale, 0.0, tx], [0.0, scale, ty]], dtype=np.float32)

            vert = cv2.warpAffine(
                canvas,
                mat,
                (self.OUT_W, self.OUT_H),
                flags=cv2.INTER_LANCZOS4,
                borderMode=cv2.BORDER_REPLICATE,
            )
            if cur_w > 2:
                canvas[hy0:hy1, hx0 : hx0 + cur_w] = saved_patch[:, :cur_w]

            badge_bbox = self._draw_understated_safe_zone_badge(vert, badge_kicker, "")
            proc.stdin.write(vert.tobytes())

        proc.stdin.close()
        if proc.wait() != 0:
            raise RuntimeError(f"Vertical exhibit encode failed: {out_mp4}")
        return out_mp4, badge_bbox

    def _detect_focus_cx(self, frame_bgr: np.ndarray) -> float:
        ih, iw = frame_bgr.shape[:2]
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        faces = self.face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(48, 48))
        if len(faces) > 0:
            fx, _fy, fw, _fh = max(faces, key=lambda b: b[2] * b[3])
            return float(fx + fw * 0.5)
        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        col_energy = np.sum(gx, axis=0) + 1e-5
        xs = np.arange(iw, dtype=np.float32)
        return float(np.sum(xs * col_energy) / np.sum(col_energy))

    @staticmethod
    def _build_vertical_qhd_dossier(
        cw: int, ch: int, fact: Dict, theme: str = "parchment"
    ) -> Tuple[np.ndarray, Tuple[int, int, int, int]]:
        rng = np.random.default_rng(7)
        if theme == "microfiche":
            canvas = np.full((ch, cw, 3), (16, 18, 22), dtype=np.uint8)
            sheet_col = (26, 28, 34)
            ink = (229, 241, 246)
            muted = (172, 184, 194)
            grid_col = (38, 42, 48)
        else:
            canvas = np.full((ch, cw, 3), (20, 22, 26), dtype=np.uint8)
            sheet_col = (229, 241, 246)
            ink = (23, 23, 23)
            muted = (82, 82, 82)
            grid_col = (210, 222, 228)

        sx0, sy0, sx1, sy1 = 270, 560, 1130, 1620
        cv2.rectangle(canvas, (sx0, sy0), (sx1, sy1), sheet_col, -1)
        for ry in range(sy0 + 48, sy1 - 40, 42):
            cv2.line(canvas, (sx0 + 40, ry), (sx1 - 40, ry), grid_col, 1, cv2.LINE_AA)

        noise = rng.integers(-3, 4, size=(sy1 - sy0, sx1 - sx0, 1), dtype=np.int16)
        canvas[sy0:sy1, sx0:sx1] = np.clip(canvas[sy0:sy1, sx0:sx1].astype(np.int16) + noise, 0, 255).astype(np.uint8)

        gold = (56, 155, 217)
        rust = (39, 74, 184)
        cv2.rectangle(canvas, (sx0, sy0), (sx1, sy1), gold, 4, cv2.LINE_AA)

        kicker = str(fact.get("source_title") or "SEC STATUTORY FILING").upper()[:30]
        title = str(fact.get("claim_or_finding") or "Off-Balance-Sheet Collateral Obligation")
        entity = str(fact.get("entity") or "Institutional Clearing Entity")
        hl = str(fact.get("exact_figure_or_quote") or "$14.8 Billion Repurchase Facility")

        lx = sx0 + 48
        cy = sy0 + 82
        cv2.putText(canvas, kicker, (lx, cy), cv2.FONT_HERSHEY_DUPLEX, 0.66, rust, 2, cv2.LINE_AA)
        cy += 58
        for ln in textwrap.wrap(title, width=23)[:3]:
            cv2.putText(canvas, ln, (lx, cy), cv2.FONT_HERSHEY_COMPLEX, 0.94, ink, 2, cv2.LINE_AA)
            cy += 48

        cy += 16
        cv2.line(canvas, (lx, cy), (sx1 - 48, cy), gold, 2, cv2.LINE_AA)
        cy += 38
        cv2.putText(canvas, f"ENTITY // {entity[:26]}", (lx, cy), cv2.FONT_HERSHEY_SIMPLEX, 0.60, muted, 2, cv2.LINE_AA)
        cy += 24
        cv2.line(canvas, (lx, cy), (sx1 - 48, cy), gold, 2, cv2.LINE_AA)

        cy += 60
        hl_lines = textwrap.wrap(hl, width=22)[:3]
        hx0, hy0 = lx + 12, cy - 32
        hx1, hy1 = sx1 - 54, hy0 + 34 + len(hl_lines) * 48
        cv2.line(canvas, (lx, hy0), (lx, hy1), rust, 7, cv2.LINE_AA)
        ty = hy0 + 40
        for ln in hl_lines:
            cv2.putText(canvas, ln, (lx + 24, ty), cv2.FONT_HERSHEY_COMPLEX, 0.86, ink, 2, cv2.LINE_AA)
            ty += 48

        cv2.rectangle(canvas, (lx, sy1 - 118), (lx + 320, sy1 - 52), rust, 3, cv2.LINE_AA)
        cv2.putText(canvas, "ON PUBLIC RECORD", (lx + 18, sy1 - 76), cv2.FONT_HERSHEY_DUPLEX, 0.70, rust, 2, cv2.LINE_AA)
        return canvas, (hx0, hy0, hx1, hy1)

    @staticmethod
    def _draw_understated_safe_zone_badge(
        vert_bgr: np.ndarray, kicker: str, headline: str
    ) -> Tuple[int, int, int, int]:
        x0, y0 = 120, 308
        x1 = 860 if headline else 510
        y1 = 450 if headline else 366

        roi = vert_bgr[y0:y1, x0:x1].astype(np.float32)
        obs = np.array([20.0, 21.0, 24.0], dtype=np.float32)
        vert_bgr[y0:y1, x0:x1] = np.clip(roi * 0.14 + obs * 0.86, 0, 255).astype(np.uint8)

        gold = (56, 155, 217)
        ivory = (229, 241, 246)
        cv2.line(vert_bgr, (x0, y0), (x0, y1), gold, 5)
        cv2.circle(vert_bgr, (x0 + 22, y0 + 29), 5, gold, -1, cv2.LINE_AA)
        cv2.putText(
            vert_bgr,
            kicker.upper()[:30],
            (x0 + 38, y0 + 35),
            cv2.FONT_HERSHEY_DUPLEX,
            0.52,
            gold,
            1,
            cv2.LINE_AA,
        )
        if headline:
            for i, ln in enumerate(textwrap.wrap(headline, width=30)[:2]):
                cv2.putText(
                    vert_bgr,
                    ln,
                    (x0 + 20, y0 + 78 + i * 38),
                    cv2.FONT_HERSHEY_COMPLEX,
                    0.72,
                    ivory,
                    2,
                    cv2.LINE_AA,
                )
        return (x0, y0, x1, y1)
