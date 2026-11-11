"""
Safe-Zone Heatmap Overlay & Deterministic 80% Center Viewport Focal-Point Auditor
(`piq_packaging_engine/safe_zone_heatmap.py`)

Implements Upgrade 5 while strictly honoring Gate 9 (ZERO `PIL.ImageDraw`, ZERO `zoompan`):
1. `audit_focal_points_in_center_viewport`: Deterministically detects high-contrast focal points
   (Haar faces, bright ivory/gold dollar figures & headlines, and evidentiary stamps/logos)
   and asserts they stay strictly within the 80% center viewport (`[10%..90%]` on X and Y).
2. `burn_thumbnail_ui_safe_zone_and_heatmap`: Burns YouTube mobile/feed UI chrome masks
   (channel avatar, subscribe button, duration pill, red seekbar, 80% center viewport reticle)
   plus a subtle high-contrast focal heatmap onto preview thumbnails for `packaging_preview_sheet.jpg`.
3. `burn_shorts_ui_safe_zone_video`: Burns an alpha YouTube Shorts UI safe-zone mask
   (channel avatar, @PowerInQuestion handle, Subscribe pill, right-rail Like/Dislike/Comment/Share
   buttons, bottom seekbar, and 80% center viewport reticle + focal heatmap) onto
   `short_master_1080x1920.mp4`.
"""
from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np


@dataclass
class FocalPointHit:
    kind: str  # "face" | "high_contrast_glyph_or_logo"
    centroid_x: float
    centroid_y: float
    bbox: Tuple[int, int, int, int]  # (x0, y0, x1, y1)
    area_px: int
    inside_center_80pct: bool


@dataclass
class ViewportFocalAuditResult:
    passed: bool
    width: int
    height: int
    center_ratio: float
    viewport_bounds: Tuple[int, int, int, int]  # (vx0, vy0, vx1, vy1)
    center_saliency_share: float
    focal_points: List[FocalPointHit] = field(default_factory=list)
    violations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return asdict(self)


class SafeZoneHeatmapQA:
    _FACE_CASCADE: Optional[cv2.CascadeClassifier] = None
    DURATION_BADGE_EXCLUSION_NORM: Tuple[float, float, float, float] = (0.80, 0.83, 1.00, 1.00)
    SQUINT_WIDTH: int = 160
    SQUINT_HEIGHT: int = 90

    @classmethod
    def _get_face_cascade(cls) -> cv2.CascadeClassifier:
        if cls._FACE_CASCADE is None:
            cls._FACE_CASCADE = cv2.CascadeClassifier(
                cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
            )
        return cls._FACE_CASCADE

    @staticmethod
    def compute_center_viewport_bounds(
        width: int, height: int, center_ratio: float = 0.80
    ) -> Tuple[int, int, int, int]:
        margin = (1.0 - center_ratio) * 0.5
        vx0 = int(round(width * margin))
        vy0 = int(round(height * margin))
        vx1 = int(round(width * (1.0 - margin)))
        vy1 = int(round(height * (1.0 - margin)))
        return vx0, vy0, vx1, vy1

    @classmethod
    def compute_duration_badge_bounds(cls, width: int, height: int) -> Tuple[int, int, int, int]:
        nx0, ny0, nx1, ny1 = cls.DURATION_BADGE_EXCLUSION_NORM
        return (
            int(round(width * nx0)),
            int(round(height * ny0)),
            int(round(width * nx1)),
            int(round(height * ny1)),
        )

    @classmethod
    def score_mobile_squint_legibility(cls, img_bgr: np.ndarray) -> Dict[str, float]:
        """
        Evaluates thumbnail legibility at true `160x90` mobile squint scale (`cv2.INTER_AREA`),
        combining RMS luminance contrast, foreground-to-background dynamic range, and glyph edge acuity.
        """
        squint = cv2.resize(
            img_bgr, (cls.SQUINT_WIDTH, cls.SQUINT_HEIGHT), interpolation=cv2.INTER_AREA
        )
        gray = cv2.cvtColor(squint, cv2.COLOR_BGR2GRAY).astype(np.float32)
        rms_contrast = float(np.std(gray))
        p99, p10 = np.percentile(gray, [99.0, 10.0])
        dyn_range = float(max(0.0, p99 - p10))
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        edge_acuity = float(np.mean(cv2.magnitude(gx, gy)))
        squint_score = round(0.45 * rms_contrast + 0.16 * dyn_range + 0.30 * edge_acuity, 2)
        return {
            "squint_score": squint_score,
            "rms_contrast_160x90": round(rms_contrast, 2),
            "dynamic_range_p99_p10": round(dyn_range, 2),
            "edge_acuity_160x90": round(edge_acuity, 2),
        }

    @classmethod
    def verify_duration_badge_zone_clear(cls, img_bgr: np.ndarray) -> bool:
        """
        Asserts that the bottom-right YouTube duration-badge exclusion zone (`x >= 80%, y >= 83%`)
        contains zero high-contrast glyph callouts, bright text strokes, or saliency peaks.
        """
        ih, iw = img_bgr.shape[:2]
        dx0, dy0, dx1, dy1 = cls.compute_duration_badge_bounds(iw, ih)
        sal = cls.compute_focal_saliency_map(img_bgr)
        patch_sal = sal[dy0:dy1, dx0:dx1]
        if patch_sal.size > 0 and float(np.max(patch_sal)) >= 0.50:
            return False
        patch_gray = cv2.cvtColor(img_bgr[dy0:dy1, dx0:dx1], cv2.COLOR_BGR2GRAY)
        bright_ratio = float(np.mean(patch_gray >= 185)) if patch_gray.size > 0 else 0.0
        return bright_ratio < 0.015

    @classmethod
    def compute_focal_saliency_map(cls, img_bgr: np.ndarray) -> np.ndarray:
        """
        Computes a deterministic `[0.0..1.0]` high-contrast focal saliency map highlighting
        typography (dollar figures, headlines), institutional stamps/logos, and sharp facial features.
        """
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        local_mean = cv2.GaussianBlur(gray, (31, 31), 9.0)
        local_contrast = np.abs(gray - local_mean)

        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        grad_mag = cv2.magnitude(gx, gy)

        # Boost brand gold (#D99B38 -> BGR 56,155,217), rust (#B84A27 -> BGR 39,74,184), and ivory (#F6F1E5)
        b_ch, g_ch, r_ch = cv2.split(img_bgr.astype(np.float32))
        warm_accent = np.maximum(0.0, (r_ch - b_ch) * 0.85)
        ivory_bright = np.maximum(0.0, gray - 185.0) * 1.4

        raw_sal = local_contrast * 1.25 + grad_mag * 0.35 + warm_accent * 0.45 + ivory_bright
        smoothed = cv2.GaussianBlur(raw_sal, (15, 15), 4.0)
        max_val = float(np.max(smoothed))
        if max_val <= 1e-5:
            return np.zeros_like(gray, dtype=np.float32)
        return np.clip(smoothed / max_val, 0.0, 1.0)

    @classmethod
    def audit_focal_points_in_center_viewport(
        cls,
        img_bgr: np.ndarray,
        center_ratio: float = 0.80,
        strict: bool = False,
        enforce_duration_badge: Optional[bool] = None,
    ) -> ViewportFocalAuditResult:
        """
        Deterministically asserts that all high-contrast focal points (faces, dollar figures,
        headlines, stamps/logos) stay strictly within the `center_ratio` (default 80%) center viewport
        and (for 16:9 thumbnails) stay clear of the bottom-right duration-badge exclusion zone.
        """
        ih, iw = img_bgr.shape[:2]
        vx0, vy0, vx1, vy1 = cls.compute_center_viewport_bounds(iw, ih, center_ratio=center_ratio)
        check_duration_box = (iw > int(ih * 1.4)) if enforce_duration_badge is None else bool(enforce_duration_badge)
        dx0, dy0, dx1, dy1 = cls.compute_duration_badge_bounds(iw, ih)

        hits: List[FocalPointHit] = []
        violations: List[str] = []

        # 1. Face detection check
        gray_u8 = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        faces = cls._get_face_cascade().detectMultiScale(
            gray_u8, scaleFactor=1.1, minNeighbors=5, minSize=(48, 48)
        )
        for fx, fy, fw, fh in faces:
            cx = float(fx + fw * 0.5)
            cy = float(fy + fh * 0.5)
            inside = (vx0 <= cx <= vx1) and (vy0 <= cy <= vy1)
            hits.append(
                FocalPointHit(
                    kind="face",
                    centroid_x=round(cx, 1),
                    centroid_y=round(cy, 1),
                    bbox=(int(fx), int(fy), int(fx + fw), int(fy + fh)),
                    area_px=int(fw * fh),
                    inside_center_80pct=inside,
                )
            )
            if not inside:
                violations.append(
                    f"Face focal point centroid ({cx:.1f}, {cy:.1f}) outside 80% center viewport {(vx0, vy0, vx1, vy1)}."
                )
            elif check_duration_box and (fx + fw > dx0 and fy + fh > dy0):
                violations.append(
                    f"Face focal bbox {(int(fx), int(fy), int(fx + fw), int(fy + fh))} intrudes into bottom-right duration-badge exclusion zone {(dx0, dy0, dx1, dy1)}."
                )

        # 2. High-contrast dollar figures, headlines & logo/stamp clusters
        sal = cls.compute_focal_saliency_map(img_bgr)
        total_sal = float(np.sum(sal)) + 1e-6
        center_sal = float(np.sum(sal[vy0:vy1, vx0:vx1]))
        center_share = round(center_sal / total_sal, 4)

        # Threshold top high-contrast structures (sal >= 0.52)
        peak_mask = (sal >= 0.52).astype(np.uint8) * 255
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (13, 9))
        closed = cv2.morphologyEx(peak_mask, cv2.MORPH_CLOSE, kernel)
        num_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(closed, connectivity=8)

        min_cluster_area = max(140, int(iw * ih * 0.00018))
        for lbl_idx in range(1, num_labels):
            x = int(stats[lbl_idx, cv2.CC_STAT_LEFT])
            y = int(stats[lbl_idx, cv2.CC_STAT_TOP])
            w = int(stats[lbl_idx, cv2.CC_STAT_WIDTH])
            h = int(stats[lbl_idx, cv2.CC_STAT_HEIGHT])
            area = int(stats[lbl_idx, cv2.CC_STAT_AREA])
            if area < min_cluster_area:
                continue
            cx, cy = float(centroids[lbl_idx][0]), float(centroids[lbl_idx][1])
            # Both the centroid and >=85% of the focal bounding span must sit inside the 80% viewport
            x_in = max(0, min(x + w, vx1) - max(x, vx0))
            y_in = max(0, min(y + h, vy1) - max(y, vy0))
            overlap_frac = (x_in * y_in) / float(max(1, w * h))
            inside = (vx0 <= cx <= vx1) and (vy0 <= cy <= vy1) and (overlap_frac >= 0.80)
            hits.append(
                FocalPointHit(
                    kind="high_contrast_glyph_or_logo",
                    centroid_x=round(cx, 1),
                    centroid_y=round(cy, 1),
                    bbox=(x, y, x + w, y + h),
                    area_px=area,
                    inside_center_80pct=inside,
                )
            )
            if not inside:
                violations.append(
                    f"High-contrast focal point ({x},{y},{x+w},{y+h}) centroid=({cx:.1f},{cy:.1f}) "
                    f"overlap={overlap_frac:.2f} violates 80% center viewport {(vx0, vy0, vx1, vy1)}."
                )
            elif check_duration_box and (x + w > dx0 and y + h > dy0):
                violations.append(
                    f"Focal point ({x},{y},{x+w},{y+h}) intrudes into bottom-right duration-badge exclusion zone {(dx0, dy0, dx1, dy1)}."
                )

        if check_duration_box and not cls.verify_duration_badge_zone_clear(img_bgr):
            violations.append(
                f"Bottom-right duration-badge exclusion zone {(dx0, dy0, dx1, dy1)} contains high-contrast clutter."
            )

        passed = len(violations) == 0
        result = ViewportFocalAuditResult(
            passed=passed,
            width=iw,
            height=ih,
            center_ratio=center_ratio,
            viewport_bounds=(vx0, vy0, vx1, vy1),
            center_saliency_share=center_share,
            focal_points=hits,
            violations=violations,
        )
        if strict and not passed:
            raise AssertionError(" | ".join(violations))
        return result

    @classmethod
    def burn_thumbnail_ui_safe_zone_and_heatmap(
        cls, thumb_bgr: np.ndarray, duration_label: str = "18:42"
    ) -> np.ndarray:
        """
        Burns a semi-transparent focal-point heatmap + YouTube mobile UI safe-zone mask
        (outer 10% crop/occlusion danger border, 80% center viewport reticle, watch-later hover,
        duration pill, and bottom seekbar) onto a copy of `thumb_bgr` for `packaging_preview_sheet.jpg`.
        """
        ih, iw = thumb_bgr.shape[:2]
        vx0, vy0, vx1, vy1 = cls.compute_center_viewport_bounds(iw, ih, 0.80)
        out = thumb_bgr.copy().astype(np.float32)

        # 1. Subtle high-contrast focal heatmap glow over top saliency peaks
        sal = cls.compute_focal_saliency_map(thumb_bgr)
        heat_u8 = cv2.applyColorMap((sal * 255.0).astype(np.uint8), cv2.COLORMAP_JET).astype(np.float32)
        heat_alpha = np.clip((sal - 0.35) * 0.38, 0.0, 0.26)[:, :, None]
        out = out * (1.0 - heat_alpha) + heat_u8 * heat_alpha

        # 2. Alpha shade outside the 80% center viewport (outer 10% danger margin)
        outside = np.ones((ih, iw), dtype=bool)
        outside[vy0:vy1, vx0:vx1] = False
        danger_tint = np.array([22.0, 20.0, 88.0], dtype=np.float32)  # Dark crimson-slate mask
        out[outside] = out[outside] * 0.68 + danger_tint * 0.32

        canvas = np.clip(out, 0, 255).astype(np.uint8)

        # 3. Crisp 80% Center Viewport safe-zone border
        gold = (56, 155, 217)
        cv2.rectangle(canvas, (vx0, vy0), (vx1, vy1), gold, 3, cv2.LINE_AA)
        cv2.putText(
            canvas,
            "80% SAFE VIEWPORT",
            (vx0 + 14, vy0 + 34),
            cv2.FONT_HERSHEY_DUPLEX,
            0.78,
            gold,
            2,
            cv2.LINE_AA,
        )

        # Bottom-right duration badge & exclusion zone boundary
        ex0, ey0, ex1, ey1 = cls.compute_duration_badge_bounds(iw, ih)
        cv2.rectangle(canvas, (ex0, ey0), (ex1 - 2, ey1 - 2), (48, 68, 224), 2, cv2.LINE_AA)
        ui_layer = canvas.copy()
        # Top-right hover icons box (Watch Later / Queue)
        rx0, ry0 = int(iw * 0.90), int(ih * 0.035)
        rx1, ry1 = int(iw * 0.982), int(ih * 0.21)
        cv2.rectangle(ui_layer, (rx0, ry0), (rx1, ry1), (14, 14, 16), -1)

        # Bottom-right duration badge
        dx0, dy0 = int(iw * 0.812), int(ih * 0.842)
        dx1, dy1 = int(iw * 0.982), int(ih * 0.955)
        cv2.rectangle(ui_layer, (dx0, dy0), (dx1, dy1), (10, 10, 12), -1)

        # Bottom mobile watch-progress seekbar
        sy0 = int(ih * 0.978)
        cv2.rectangle(ui_layer, (0, sy0), (iw, ih), (45, 45, 48), -1)
        cv2.rectangle(ui_layer, (0, sy0), (int(iw * 0.38), ih), (36, 32, 224), -1)

        canvas = cv2.addWeighted(ui_layer, 0.72, canvas, 0.28, 0)
        cv2.putText(
            canvas,
            duration_label,
            (dx0 + 26, dy1 - 32),
            cv2.FONT_HERSHEY_DUPLEX,
            1.55,
            (248, 248, 248),
            3,
            cv2.LINE_AA,
        )
        return canvas

    @classmethod
    def build_shorts_ui_mask_layers(
        cls, width: int = 1080, height: int = 1920
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Pre-computes `(mask_bgr_float32, alpha_float32_hw1)` for a `1080x1920` YouTube Shorts
        UI safe-zone overlay (channel avatar, @PowerInQuestion handle, Subscribe pill, right-rail
        Like/Dislike/Comment/Share/Remix stack, bottom seekbar, and 80% center viewport guide).
        """
        overlay = np.zeros((height, width, 3), dtype=np.uint8)
        alpha = np.zeros((height, width), dtype=np.float32)

        vx0, vy0, vx1, vy1 = cls.compute_center_viewport_bounds(width, height, 0.80)

        # 1. Outer 10% margin danger tint
        outside = np.ones((height, width), dtype=bool)
        outside[vy0:vy1, vx0:vx1] = False
        overlay[outside] = (24, 20, 76)
        alpha[outside] = 0.28

        # 2. Top Shorts mobile header mask (y: 0..240)
        overlay[0:240, :] = (14, 14, 18)
        alpha[0:240, :] = np.maximum(alpha[0:240, :], 0.36)
        cv2.putText(overlay, "Shorts", (56, 128), cv2.FONT_HERSHEY_DUPLEX, 1.25, (245, 245, 245), 2, cv2.LINE_AA)
        alpha[85:145, 48:240] = 0.78

        # 3. Right-rail action column (Like, Dislike, Comments, Share, Remix, Audio Pivot: x 905..1048)
        btn_labels = ["LIKE", "DISLIKE", "COMMENTS", "SHARE", "REMIX"]
        for idx, lbl in enumerate(btn_labels):
            cy = 900 + idx * 165
            cx = 982
            cv2.circle(overlay, (cx, cy), 42, (28, 28, 32), -1, cv2.LINE_AA)
            cv2.circle(overlay, (cx, cy), 42, (210, 210, 215), 2, cv2.LINE_AA)
            (tw, _th), _ = cv2.getTextSize(lbl, cv2.FONT_HERSHEY_SIMPLEX, 0.42, 1)
            cv2.putText(
                overlay, lbl, (cx - tw // 2, cy + 68), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (235, 235, 235), 1, cv2.LINE_AA
            )
            y_top, y_bot = max(0, cy - 48), min(height, cy + 78)
            alpha[y_top:y_bot, 916:1048] = 0.68

        # 4. Bottom channel avatar + @handle + Subscribe button + Related Video funnel + Title (y: 1360..1860)
        overlay[1360:1884, 0:895] = (14, 14, 18)
        alpha[1360:1884, 0:895] = np.maximum(alpha[1360:1884, 0:895], 0.42)

        # Channel Avatar circle
        av_cx, av_cy, av_r = 96, 1545, 38
        cv2.circle(overlay, (av_cx, av_cy), av_r, (56, 155, 217), -1, cv2.LINE_AA)
        cv2.putText(overlay, "PIQ", (av_cx - 26, av_cy + 10), cv2.FONT_HERSHEY_DUPLEX, 0.68, (18, 18, 18), 2, cv2.LINE_AA)
        alpha[av_cy - 42 : av_cy + 42, av_cx - 42 : av_cx + 42] = 0.82

        # @PowerInQuestion + Subscribe button pill
        cv2.putText(overlay, "@PowerInQuestion", (152, 1556), cv2.FONT_HERSHEY_DUPLEX, 0.82, (245, 245, 245), 2, cv2.LINE_AA)
        alpha[1520:1570, 148:455] = 0.82
        cv2.rectangle(overlay, (472, 1514), (692, 1574), (245, 245, 245), -1)
        cv2.putText(overlay, "Subscribe", (504, 1554), cv2.FONT_HERSHEY_DUPLEX, 0.78, (18, 18, 18), 2, cv2.LINE_AA)
        alpha[1514:1574, 472:692] = 0.85

        # Related Video funnel link pill + caption lines
        cv2.rectangle(overlay, (58, 1435), (610, 1488), (34, 36, 42), -1)
        cv2.putText(
            overlay,
            "RELATED VIDEO // FULL FEATURE",
            (78, 1471),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.62,
            (235, 235, 235),
            2,
            cv2.LINE_AA,
        )
        alpha[1435:1488, 58:610] = 0.75

        cv2.putText(
            overlay,
            "YouTube Shorts UI Occlusion Safe-Zone Mask (QA)",
            (58, 1638),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.68,
            (225, 225, 225),
            2,
            cv2.LINE_AA,
        )
        alpha[1605:1655, 55:760] = 0.75

        # 5. Bottom Red Seekbar + Mobile Nav Bar (y: 1884..1920)
        cv2.rectangle(overlay, (0, 1884), (width, 1898), (70, 70, 75), -1)
        cv2.rectangle(overlay, (0, 1884), (int(width * 0.46), 1898), (36, 32, 228), -1)
        cv2.rectangle(overlay, (0, 1898), (width, height), (10, 10, 12), -1)
        alpha[1884:height, :] = 0.88

        # 6. 80% Center Viewport Gold Guide Reticle & Safe-Zone Ceiling/Floor Lines
        gold = (56, 155, 217)
        cv2.rectangle(overlay, (vx0, vy0), (vx1, vy1), gold, 3, cv2.LINE_AA)
        alpha[vy0 : vy0 + 4, vx0:vx1] = 0.85
        alpha[vy1 - 4 : vy1, vx0:vx1] = 0.85
        alpha[vy0:vy1, vx0 : vx0 + 4] = 0.85
        alpha[vy0:vy1, vx1 - 4 : vx1] = 0.85
        cv2.putText(
            overlay,
            "80% CENTER VIEWPORT SAFE ZONE",
            (vx0 + 18, vy0 + 36),
            cv2.FONT_HERSHEY_DUPLEX,
            0.66,
            gold,
            2,
            cv2.LINE_AA,
        )
        alpha[vy0 + 8 : vy0 + 46, vx0 + 12 : vx0 + 490] = 0.85

        return overlay.astype(np.float32), alpha[:, :, None]

    @classmethod
    def burn_shorts_ui_safe_zone_video(
        cls, src_mp4: Path, out_mp4: Path, include_heatmap: bool = True
    ) -> Path:
        """
        Streams `src_mp4` (`1080x1920 @ 30fps`) and burns the alpha YouTube Shorts UI safe-zone
        mask (+ subtle high-contrast focal heatmap) directly onto `out_mp4` while copying the
        exact `48kHz` `-14 LUFS` audio stream losslessly (`-c:a copy`).
        """
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_mp4.with_name(f"_{out_mp4.stem}_qa_tmp.mp4")

        cap = cv2.VideoCapture(str(src_mp4))
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"Cannot open Short MP4 for safe-zone mask burn: {src_mp4}")

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1080
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1920
        overlay_f32, alpha_f32 = cls.build_shorts_ui_mask_layers(width=w, height=h)
        inv_alpha = 1.0 - alpha_f32

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{w}x{h}", "-r", f"{fps:.2f}",
            "-i", "-",
            "-i", str(src_mp4),
            "-map", "0:v:0", "-map", "1:a:0?",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-shortest",
            str(tmp_out),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        assert proc.stdin is not None
        rc = -1
        try:
            f_idx = 0
            cached_heat: Optional[np.ndarray] = None
            cached_heat_alpha: Optional[np.ndarray] = None
            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                f_arr = frame.astype(np.float32)
                if include_heatmap:
                    # Recompute saliency every 6 frames (200ms) for smooth, ultra-fast QA encoding
                    if f_idx % 6 == 0 or cached_heat is None:
                        small = cv2.resize(frame, (w // 4, h // 4), interpolation=cv2.INTER_AREA)
                        sal_s = cls.compute_focal_saliency_map(small)
                        sal_full = cv2.resize(sal_s, (w, h), interpolation=cv2.INTER_LINEAR)
                        cached_heat = cv2.applyColorMap((sal_full * 255.0).astype(np.uint8), cv2.COLORMAP_JET).astype(np.float32)
                        cached_heat_alpha = np.clip((sal_full - 0.42) * 0.34, 0.0, 0.22)[:, :, None]
                    assert cached_heat is not None and cached_heat_alpha is not None
                    f_arr = f_arr * (1.0 - cached_heat_alpha) + cached_heat * cached_heat_alpha

                blended = np.clip(f_arr * inv_alpha + overlay_f32 * alpha_f32, 0, 255).astype(np.uint8)
                proc.stdin.write(blended.tobytes())
                f_idx += 1

            proc.stdin.close()
            rc = proc.wait(timeout=120.0)
        except Exception:
            proc.kill()
            tmp_out.unlink(missing_ok=True)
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
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"Failed burning Shorts safe-zone mask onto {out_mp4}")

        tmp_out.replace(out_mp4)
        return out_mp4
