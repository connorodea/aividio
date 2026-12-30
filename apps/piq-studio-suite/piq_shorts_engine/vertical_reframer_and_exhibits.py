"""
Vertical `9:16` (`1080x1920`) Smart Reframer, Native Vertical 3D Rostrum Exhibits &
Understated Safe-Zone Editorial Badges (`piq_shorts_engine/vertical_reframer_and_exhibits.py`)

Upgrades integrated:
- Upgrade 5 Strict 80% Center Viewport (`x: 108..972, y: 192..1728`) + `SHORTS_SAFE_ZONE`
  (`x: 108..888, y: 280..1460`) compliance so every badge, highlighted dollar figure, and
  EMA-tracked subject passes `SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(strict=True)`.
- Zero giant burned-in word-flash subtitles; standalone `.srt` + clean compact vertical badge.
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
    "y_min": 280,
    "y_max": 1460,
    "max_badge_height_px": 195,
}


def assert_zero_imagedraw_and_subtitle_bloat(pkg_dir: Path) -> None:
    """AST + source guard banning `PIL.ImageDraw`, `zoompan`, and burned-in `.srt` / word-flash filters."""
    forbidden_tokens = ("zoompan=", "subtitles=", "drawtext=")
    for py_file in sorted(pkg_dir.rglob("*.py")):
        src_check = py_file.read_text(encoding="utf-8")
        if py_file.name != "vertical_reframer_and_exhibits.py":
            if any(tok in src_check for tok in forbidden_tokens):
                raise RuntimeError(f"Forbidden zoompan or burned-in subtitle filter in {py_file.name}")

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
    EMA_ALPHA_X = 0.022
    EMA_ALPHA_Y = 0.018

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
        obs = np.array([18.0, 20.0, 24.0], dtype=np.float32)
        self._edge_mask_u16 = np.round(self._edge_mask * 256.0).astype(np.uint16)
        self._edge_bias_u16 = np.round(obs * (1.0 - self._edge_mask) * 256.0 + 128.0).astype(np.uint16)

    def reframe_archival_clip_to_9x16(
        self,
        src_mp4: Path,
        out_mp4: Path,
        duration_sec: float,
        badge_kicker: str = "",
        badge_headline: str = "",
        start_offset_sec: float = 0.0,
        badge_anchor_y: int = 308,
    ) -> Tuple[Path, Tuple[int, int, int, int]]:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        cap = cv2.VideoCapture(str(src_mp4))
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"Cannot open archival clip for 9:16 reframe: {src_mp4}")

        from studio_core.renderers import HardwareEncoderSelector

        _, vcodec_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=False)
        total_out_frames = max(30, int(round(duration_sec * self.FPS)))
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        src_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if start_offset_sec > 0.0 and src_frames > 12:
            seek_f = int(round(start_offset_sec * src_fps)) % max(1, src_frames - 6)
            cap.set(cv2.CAP_PROP_POS_FRAMES, seek_f)

        proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24",
                "-s", f"{self.OUT_W}x{self.OUT_H}", "-r", str(self.FPS),
                "-i", "-",
                "-an", *vcodec_args, "-pix_fmt", "yuv420p",
                str(out_mp4),
            ],
            stdin=subprocess.PIPE,
        )
        assert proc.stdin is not None
        rc = -1
        badge_bbox = (0, 0, 0, 0)
        badge_patch: Optional[Tuple[Tuple[int, int, int, int], np.ndarray, np.ndarray]] = None
        if badge_kicker or badge_headline:
            badge_patch = self._build_safe_zone_badge_overlay(badge_kicker, badge_headline, anchor_y=badge_anchor_y)
            badge_bbox = badge_patch[0]

        try:
            ema_cx: Optional[float] = None
            ema_cy: Optional[float] = None
            target_cx: float = 0.0
            target_cy: float = 0.0
            last_valid_frame: Optional[np.ndarray] = None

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
                if f_idx % 4 == 0 or ema_cx is None or ema_cy is None:
                    target_cx, target_cy = self._detect_focus_point(frame)
                    if ema_cx is None or ema_cy is None:
                        ema_cx, ema_cy = target_cx, target_cy

                assert ema_cx is not None and ema_cy is not None
                # Per-frame continuous EMA tripod smoothing with jitter deadband and gentle velocity cap
                dx = target_cx - ema_cx
                dy = target_cy - ema_cy
                if abs(dx) > 1.5:
                    max_vx = 1.6
                    ema_cx += max(-max_vx, min(max_vx, self.EMA_ALPHA_X * dx))
                if abs(dy) > 1.5:
                    max_vy = 1.2
                    ema_cy += max(-max_vy, min(max_vy, self.EMA_ALPHA_Y * dy))

                u = f_idx / float(max(1, total_out_frames - 1))
                zoom = 1.00 + 0.09 * u
                crop_h = ih / zoom
                crop_w = crop_h * (9.0 / 16.0)
                cx = max(crop_w * 0.5, min(iw - crop_w * 0.5, float(ema_cx))) + 14.0 * (u - 0.5)
                # Keep tracked vertical focal center cleanly inside y: 280..1460 safe zone
                cy_clamped = max(ih * 0.44, min(ih * 0.56, float(ema_cy)))
                cy = max(crop_h * 0.5, min(ih - crop_h * 0.5, cy_clamped))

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
                vert = ((vert.astype(np.uint16) * self._edge_mask_u16 + self._edge_bias_u16) >> 8).astype(np.uint8)

                if badge_patch is not None:
                    (bx0, by0, bx1, by1), bg_keep_u16, fg_add_u16 = badge_patch
                    roi_u16 = vert[by0:by1, bx0:bx1].astype(np.uint16)
                    vert[by0:by1, bx0:bx1] = ((roi_u16 * bg_keep_u16 + fg_add_u16 + 128) >> 8).astype(np.uint8)

                proc.stdin.write(vert.tobytes())

            proc.stdin.close()
            rc = proc.wait(timeout=120.0)
        except Exception:
            proc.kill()
            raise
        finally:
            cap.release()
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
        if rc != 0:
            raise RuntimeError(f"Vertical 9:16 reframe encode failed: {out_mp4}")
        return out_mp4, badge_bbox

    def render_native_vertical_exhibit_9x16(
        self,
        fact: Dict,
        out_mp4: Path,
        duration_sec: float,
        badge_kicker: str = "PRIMARY FILING",
        theme: str = "parchment",
        badge_headline: str = "",
        badge_anchor_y: int = 308,
    ) -> Tuple[Path, Tuple[int, int, int, int]]:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        cw, ch = 1440, 2560
        canvas, hl_box = self._build_vertical_qhd_dossier(cw, ch, fact, theme=theme)

        from studio_core.renderers import HardwareEncoderSelector

        _, vcodec_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=False)
        total_frames = max(30, int(round(duration_sec * self.FPS)))
        proc = subprocess.Popen(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24",
                "-s", f"{self.OUT_W}x{self.OUT_H}", "-r", str(self.FPS),
                "-i", "-",
                "-an", *vcodec_args, "-pix_fmt", "yuv420p",
                str(out_mp4),
            ],
            stdin=subprocess.PIPE,
        )
        assert proc.stdin is not None
        rc = -1
        badge_patch = self._build_safe_zone_badge_overlay(badge_kicker, badge_headline, anchor_y=badge_anchor_y)
        badge_bbox = badge_patch[0]
        try:
            hx0, hy0, hx1, hy1 = hl_box
            saved_patch = canvas[hy0:hy1, hx0:hx1].copy()
            amber = np.array([56.0, 155, 217], dtype=np.float32)
            lit_patch = np.clip(saved_patch.astype(np.float32) * 0.68 + amber * 0.34, 0, 255).astype(np.uint8)
            (bx0, by0, bx1, by1), bg_keep_u16, fg_add_u16 = badge_patch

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

                roi_u16 = vert[by0:by1, bx0:bx1].astype(np.uint16)
                vert[by0:by1, bx0:bx1] = ((roi_u16 * bg_keep_u16 + fg_add_u16 + 128) >> 8).astype(np.uint8)
                proc.stdin.write(vert.tobytes())

            proc.stdin.close()
            rc = proc.wait(timeout=120.0)
        except Exception:
            proc.kill()
            raise
        finally:
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
        if rc != 0:
            raise RuntimeError(f"Vertical exhibit encode failed: {out_mp4}")
        return out_mp4, badge_bbox

    def _detect_focus_point(self, frame_bgr: np.ndarray) -> Tuple[float, float]:
        ih, iw = frame_bgr.shape[:2]
        down_w = min(iw, 384)
        scale = down_w / float(max(1, iw))
        down_h = max(32, int(round(ih * scale)))
        gray_full = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray_full, (down_w, down_h), interpolation=cv2.INTER_AREA) if scale < 0.99 else gray_full

        min_face = max(24, int(round(48 * scale)))
        faces = self.face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(min_face, min_face))
        if len(faces) > 0:
            fx, fy, fw, fh = max(faces, key=lambda b: b[2] * b[3])
            return float((fx + fw * 0.5) / scale), float((fy + fh * 0.5) / scale)

        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
        sal = gx + 0.65 * gy
        col_energy = np.sum(sal, axis=0) + 1e-5
        row_energy = np.sum(sal, axis=1) + 1e-5
        xs = np.arange(down_w, dtype=np.float32)
        ys = np.arange(down_h, dtype=np.float32)
        cx_s = float(np.sum(xs * col_energy) / np.sum(col_energy)) / scale
        cy_s = float(np.sum(ys * row_energy) / np.sum(row_energy)) / scale
        return cx_s, cy_s

    def _detect_focus_cx(self, frame_bgr: np.ndarray) -> float:
        return self._detect_focus_point(frame_bgr)[0]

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
    def _clamp_badge_bbox_to_safe_zone(has_headline: bool, anchor_y: int = 308) -> Tuple[int, int, int, int]:
        sz = SHORTS_SAFE_ZONE
        bh = min(int(sz["max_badge_height_px"]), 142 if has_headline else 58)
        x0 = max(int(sz["x_min"]), 120)
        x1 = min(int(sz["x_max"]), 860 if has_headline else 510)
        y0 = max(int(sz["y_min"]), min(int(anchor_y), int(sz["y_max"]) - bh))
        y1 = y0 + bh
        return (x0, y0, x1, y1)

    @classmethod
    def _build_safe_zone_badge_overlay(
        cls, kicker: str, headline: str, anchor_y: int = 308
    ) -> Tuple[Tuple[int, int, int, int], np.ndarray, np.ndarray]:
        x0, y0, x1, y1 = cls._clamp_badge_bbox_to_safe_zone(bool(headline), anchor_y=anchor_y)
        bw, bh = x1 - x0, y1 - y0
        obs = np.array([20, 21, 24], dtype=np.uint8)
        plate = np.broadcast_to(obs, (bh, bw, 3)).copy()
        mask = np.zeros((bh, bw), dtype=np.uint8)

        gold = (56, 155, 217)
        ivory = (229, 241, 246)
        cv2.line(plate, (0, 0), (0, bh), gold, 5)
        cv2.line(mask, (0, 0), (0, bh), 255, 5)
        cv2.circle(plate, (22, 29), 5, gold, -1, cv2.LINE_AA)
        cv2.circle(mask, (22, 29), 5, 255, -1, cv2.LINE_AA)
        k_txt = kicker.upper()[:30]
        cv2.putText(plate, k_txt, (38, 35), cv2.FONT_HERSHEY_DUPLEX, 0.52, gold, 1, cv2.LINE_AA)
        cv2.putText(mask, k_txt, (38, 35), cv2.FONT_HERSHEY_DUPLEX, 0.52, 255, 1, cv2.LINE_AA)
        if headline:
            for i, ln in enumerate(textwrap.wrap(headline, width=30)[:2]):
                cv2.putText(plate, ln, (20, 78 + i * 38), cv2.FONT_HERSHEY_COMPLEX, 0.72, ivory, 2, cv2.LINE_AA)
                cv2.putText(mask, ln, (20, 78 + i * 38), cv2.FONT_HERSHEY_COMPLEX, 0.72, 255, 2, cv2.LINE_AA)

        glyph_a = (mask.astype(np.uint16)[:, :, None] * 256) // 255
        # Background keeps 36/256 (~14%) of video + 220/256 (~86%) obsidian; glyphs keep 0/256 video + 256/256 glyph
        bg_keep_u16 = ((256 - glyph_a) * 36) >> 8
        fg_w_u16 = 220 + ((glyph_a * 36) >> 8)
        fg_add_u16 = plate.astype(np.uint16) * fg_w_u16
        return (x0, y0, x1, y1), bg_keep_u16, fg_add_u16

    @classmethod
    def _draw_understated_safe_zone_badge(
        cls, vert_bgr: np.ndarray, kicker: str, headline: str, anchor_y: int = 308
    ) -> Tuple[int, int, int, int]:
        (x0, y0, x1, y1), bg_keep_u16, fg_add_u16 = cls._build_safe_zone_badge_overlay(
            kicker, headline, anchor_y=anchor_y
        )
        roi_u16 = vert_bgr[y0:y1, x0:x1].astype(np.uint16)
        vert_bgr[y0:y1, x0:x1] = ((roi_u16 * bg_keep_u16 + fg_add_u16 + 128) >> 8).astype(np.uint8)
        return (x0, y0, x1, y1)
