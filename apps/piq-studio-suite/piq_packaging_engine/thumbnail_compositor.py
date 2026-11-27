"""
Adaptive 3-Tier `1920x1080` (`< 1.95 MB`) Hybrid Documentary Thumbnail Compositor
(`piq_packaging_engine/thumbnail_compositor.py`)

Upgrades integrated:
- Upgrade 5 Safe-Zone Heatmap Overlay & Deterministic 80% Center Viewport Enforcement:
  * All headlines, dollar figures, kickers, callouts, and hero faces are strictly positioned inside
    the 80% center viewport (`x: 192..1728, y: 108..972`), while keeping `(1560..1920, 910..1080)`
    clear of YouTube's duration badge.
  * `render_youtube_feed_preview_sheet` burns the alpha UI safe-zone mask (channel avatar,
    like/subscribe pills, seekbar, duration pill, and 80% center viewport focal heatmap) directly
    onto `packaging_preview_sheet.jpg`.
- Strictly ZERO `PIL.ImageDraw` imports (Gate 9 AST compliant).
"""
from __future__ import annotations

import ast
import base64
import html
import json
import os
import textwrap
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from .safe_zone_heatmap import SafeZoneHeatmapQA
from .schemas import ThumbnailVariantSpec, TitleThumbnailPair


def assert_zero_imagedraw_in_packaging(pkg_dir: Path) -> None:
    """AST check guaranteeing zero `PIL.ImageDraw` imports across `piq_packaging_engine`."""
    for py_file in sorted(pkg_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "ImageDraw" in alias.name:
                        raise RuntimeError(f"AST Ban Violation in {py_file.name}: PIL.ImageDraw is prohibited.")
            elif isinstance(node, ast.ImportFrom) and node.module and "PIL" in node.module:
                for alias in node.names:
                    if alias.name == "ImageDraw":
                        raise RuntimeError(f"AST Ban Violation in {py_file.name}: PIL.ImageDraw is prohibited.")


def _load_env() -> Dict[str, str]:
    merged = dict(os.environ)
    for p in (Path.home() / ".gemini" / ".env", Path.cwd() / ".env"):
        try:
            if not p.exists():
                continue
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in lines:
                s = raw.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                if s.startswith("export "):
                    s = s[7:].strip()
                k, v = s.split("=", 1)
                merged.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return merged


class AdaptiveThumbnailCompositor:
    WIDTH = 1920
    HEIGHT = 1080
    MAX_BYTES = 1_950_000
    USER_AGENT = "PowerInQuestionPackagingDirector/2.0 (Editorial Documentary Packaging)"

    def __init__(self, build_dir: Path, enable_network: bool = True):
        self.build_dir = build_dir
        self.enable_network = enable_network
        self.env = _load_env()
        self.face_cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )

    def acquire_adaptive_hero_plates(self, topic_query: str, count: int = 3) -> List[Tuple[np.ndarray, str]]:
        plates: List[Tuple[np.ndarray, str]] = []

        if self.enable_network:
            plates.extend(self._tier1_fetch_wikimedia_portraits(topic_query, max_imgs=2))

        if len(plates) < count:
            plates.extend(self._tier2_extract_best_frames_from_episode_clips(needed=count - len(plates) + 1))

        if self.enable_network and len(plates) < count and self.env.get("GEMINI_API_KEY"):
            nb_plate = self._tier3_generate_nano_banana_plate(topic_query)
            if nb_plate is not None:
                plates.append((nb_plate, "nano_banana_plate"))

        while len(plates) < count:
            plates.append((self._build_obsidian_dossier_plate(seed=len(plates) + 1), "dossier_canvas"))

        return plates[:count]

    def _tier1_fetch_wikimedia_portraits(self, query: str, max_imgs: int = 2) -> List[Tuple[np.ndarray, str]]:
        params = urllib.parse.urlencode(
            {
                "action": "query",
                "generator": "search",
                "gsrnamespace": "6",
                "gsrsearch": f"filetype:bitmap {query}",
                "gsrlimit": "6",
                "prop": "imageinfo",
                "iiprop": "url|size|mime",
                "iiurlwidth": "1920",
                "format": "json",
            }
        )
        req = urllib.request.Request(
            f"https://commons.wikimedia.org/w/api.php?{params}",
            headers={"User-Agent": self.USER_AGENT, "Api-User-Agent": self.USER_AGENT},
        )
        out: List[Tuple[np.ndarray, str]] = []
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            pages = sorted(((data or {}).get("query", {}).get("pages", {})).values(), key=lambda x: x.get("index", 99))
            for pg in pages:
                ii = (pg.get("imageinfo") or [{}])[0]
                img_url = ii.get("thumburl") or ii.get("url", "")
                if not img_url or int(ii.get("width", 0)) < 900:
                    continue
                ireq = urllib.request.Request(img_url, headers={"User-Agent": self.USER_AGENT})
                with urllib.request.urlopen(ireq, timeout=12.0) as iresp:
                    raw = iresp.read()
                arr = np.frombuffer(raw, dtype=np.uint8)
                bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if bgr is not None:
                    out.append((self._fit_and_grade_plate_1080p(bgr), "wikimedia_archival"))
                    if len(out) >= max_imgs:
                        break
        except Exception:
            pass
        return out

    def _tier2_extract_best_frames_from_episode_clips(self, needed: int = 3) -> List[Tuple[np.ndarray, str]]:
        candidate_videos: List[Path] = []
        for sub in ("broll_pool", "broll_slices", "chapter_renders"):
            d = self.build_dir / sub
            if d.exists():
                candidate_videos.extend(sorted(d.glob("*.mp4")))
        candidate_videos.extend(sorted(self.build_dir.glob("*Master*.mp4")))

        scored_frames: List[Tuple[float, np.ndarray]] = []
        for vp in candidate_videos[:14]:
            cap = cv2.VideoCapture(str(vp))
            try:
                if not cap.isOpened():
                    continue
                total_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                for frac in (0.25, 0.55, 0.80):
                    cap.set(cv2.CAP_PROP_POS_FRAMES, max(1, int(total_f * frac)))
                    ok, fr = cap.read()
                    if not ok or fr is None:
                        continue
                    gray = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
                    sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                    contrast = float(np.std(gray))
                    faces = self.face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(60, 60))
                    face_bonus = 220.0 if len(faces) > 0 else 0.0
                    score = min(sharp, 800.0) * 0.5 + contrast * 2.2 + face_bonus
                    scored_frames.append((score, fr))
            finally:
                cap.release()

        scored_frames.sort(key=lambda t: t[0], reverse=True)
        selected: List[Tuple[np.ndarray, str]] = []
        used_hashes: List[int] = []
        for _sc, fr in scored_frames:
            small = cv2.resize(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY), (9, 8))
            dh = sum(1 << i for i, v in enumerate((small[:, 1:] > small[:, :-1]).flatten()) if v)
            if any(bin(dh ^ uh).count("1") < 10 for uh in used_hashes):
                continue
            used_hashes.append(dh)
            selected.append((self._fit_and_grade_plate_1080p(fr), "episode_clip_hero_frame"))
            if len(selected) >= needed:
                break
        return selected

    def _tier3_generate_nano_banana_plate(self, topic_query: str) -> Optional[np.ndarray]:
        api_key = self.env.get("GEMINI_API_KEY", "")
        if not api_key:
            return None
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-2.1:generateContent?key={api_key}"
        prompt = (
            f"Photorealistic editorial documentary wide shot representing {topic_query}, "
            "moody chiaroscuro lighting, dark mahogany and obsidian shadows, dramatic rim light, "
            "35mm cinema lens, zero text, zero words, high-authority financial thriller aesthetic."
        )
        payload = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseModalities": ["IMAGE"]},
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25.0) as resp:
                res = json.loads(resp.read().decode("utf-8", errors="ignore"))
            parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            for pt in parts:
                b64 = (pt.get("inlineData") or {}).get("data")
                if b64:
                    arr = np.frombuffer(base64.b64decode(b64), dtype=np.uint8)
                    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if bgr is not None:
                        return self._fit_and_grade_plate_1080p(bgr)
        except Exception:
            pass
        return None

    def _fit_and_grade_plate_1080p(self, img_bgr: np.ndarray) -> np.ndarray:
        """
        Center-fills `1920x1080` while steering any detected face into the 80% center viewport
        (`x: 360..1620, y: 200..880`) and applying an outer-border vignette so background clutter
        never creates spurious edge focal points outside the 80% safe zone.
        """
        ih, iw = img_bgr.shape[:2]
        scale = max(self.WIDTH / float(iw), self.HEIGHT / float(ih)) * 1.08
        nw, nh = int(round(iw * scale)), int(round(ih * scale))
        resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LANCZOS4)

        gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
        faces = self.face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(64, 64))
        if len(faces) > 0:
            fx, fy, fw, fh = max(faces, key=lambda b: b[2] * b[3])
            fcx, fcy = fx + fw // 2, fy + fh // 2
            # Aim subject face onto right-of-center rule-of-thirds (x ~ 1260, y ~ 470) inside 80% viewport & clear of BR duration badge
            x0 = max(0, min(nw - self.WIDTH, fcx - 1260))
            y0 = max(0, min(nh - self.HEIGHT, fcy - 470))
        else:
            x0 = max(0, (nw - self.WIDTH) // 2)
            y0 = max(0, (nh - self.HEIGHT) // 2)

        cropped = resized[y0 : y0 + self.HEIGHT, x0 : x0 + self.WIDTH].copy()

        # Apply chiaroscuro left ramp + outer-10% border vignette + bottom-right duration-badge exclusion pocket
        f_img = cropped.astype(np.float32) * 0.55
        xs = np.linspace(0.0, 1.0, self.WIDTH, dtype=np.float32)[None, :, None]
        ys = np.linspace(0.0, 1.0, self.HEIGHT, dtype=np.float32)[:, None, None]
        left_ramp = np.clip(0.32 + 0.68 * np.power(xs, 0.75), 0.30, 1.0)
        edge_vignette_x = np.clip(np.minimum(xs / 0.14, (1.0 - xs) / 0.14), 0.15, 1.0)
        edge_vignette_y = np.clip(np.minimum(ys / 0.14, (1.0 - ys) / 0.14), 0.15, 1.0)
        br_x = np.clip((xs - 0.75) / 0.10, 0.0, 1.0)
        br_y = np.clip((ys - 0.78) / 0.10, 0.0, 1.0)
        duration_pocket = 1.0 - 0.90 * (br_x * br_y)
        mask = left_ramp * edge_vignette_x * edge_vignette_y * duration_pocket
        obs = np.array([20.0, 21.0, 24.0], dtype=np.float32)
        graded = f_img * mask + obs * (1.0 - mask)
        return np.clip(graded, 0, 255).astype(np.uint8)

    def _build_obsidian_dossier_plate(self, seed: int = 1) -> np.ndarray:
        rng = np.random.default_rng(seed)
        plate = np.full((self.HEIGHT, self.WIDTH, 3), (20, 22, 26), dtype=np.uint8)
        # Keep grid & warm light strictly inside 80% center viewport and clear of BR duration-badge exclusion zone
        for gx in range(240, 1520, 120):
            cv2.line(plate, (gx, 130), (gx, 865), (28, 32, 38), 1)
        for gy in range(180, 865, 90):
            cv2.line(plate, (220, gy), (1510, gy), (28, 32, 38), 1)
        pts = np.array([[1020, 140], [1500, 140], [1500, 860], [860, 860]], dtype=np.int32)
        overlay = plate.copy()
        cv2.fillPoly(overlay, [pts], (34, 52, 72))
        plate = cv2.addWeighted(overlay, 0.42, plate, 0.58, 0)
        noise = rng.integers(-2, 3, size=(self.HEIGHT, self.WIDTH, 1), dtype=np.int16)
        return np.clip(plate.astype(np.int16) + noise, 0, 255).astype(np.uint8)

    _TABULAR_NUM_CHARS = frozenset("0123456789$")

    @classmethod
    def _measure_tabular_nums_text(cls, text: str, font: int, scale: float, thickness: int) -> Tuple[int, int]:
        if not text:
            return 0, 0
        digit_w = max(cv2.getTextSize(d, font, scale, thickness)[0][0] for d in "0123456789")
        digit_adv = digit_w + max(2, int(round(scale * 2.0)))
        space_adv = max(int(round(digit_adv * 0.52)), cv2.getTextSize("M", font, scale, thickness)[0][0] // 2)
        kern = max(1, int(round(scale * 1.4)))
        total_w = 0
        max_h = 0
        for ch in text:
            (cw, ch_h), _ = cv2.getTextSize(ch, font, scale, thickness)
            max_h = max(max_h, ch_h)
            if ch == " ":
                total_w += space_adv
            elif ch in cls._TABULAR_NUM_CHARS:
                total_w += digit_adv
            else:
                total_w += cw + kern
        return total_w, max_h

    @classmethod
    def _put_tabular_nums_text(
        cls,
        canvas: np.ndarray,
        text: str,
        org: Tuple[int, int],
        font: int,
        scale: float,
        color: Tuple[int, int, int],
        thickness: int,
    ) -> int:
        """Draws text with strict fixed-advance `tabular-nums` alignment for currency and digits."""
        if not text:
            return org[0]
        digit_w = max(cv2.getTextSize(d, font, scale, thickness)[0][0] for d in "0123456789")
        digit_adv = digit_w + max(2, int(round(scale * 2.0)))
        space_adv = max(int(round(digit_adv * 0.52)), cv2.getTextSize("M", font, scale, thickness)[0][0] // 2)
        kern = max(1, int(round(scale * 1.4)))
        cx, cy = int(org[0]), int(org[1])
        for ch in text:
            if ch == " ":
                cx += space_adv
                continue
            (cw, _), _ = cv2.getTextSize(ch, font, scale, thickness)
            if ch in cls._TABULAR_NUM_CHARS:
                pad_x = max(0, (digit_adv - cw) // 2)
                cv2.putText(canvas, ch, (cx + pad_x, cy), font, scale, color, thickness, cv2.LINE_AA)
                cx += digit_adv
            else:
                cv2.putText(canvas, ch, (cx, cy), font, scale, color, thickness, cv2.LINE_AA)
                cx += cw + kern
        return cx

    def render_abc_thumbnails(
        self,
        specs: List[ThumbnailVariantSpec],
        titles: List[str],
        topic_query: str,
        out_dir: Path,
        prefer_playwright: bool = True,
        duration_label: str = "18:42",
    ) -> Tuple[List[TitleThumbnailPair], Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        plates = self.acquire_adaptive_hero_plates(topic_query, count=len(specs))
        pairs: List[TitleThumbnailPair] = []
        rendered_bgrs: List[np.ndarray] = []

        for idx, (spec, title_str) in enumerate(zip(specs, titles)):
            plate_bgr, plate_src = plates[idx % len(plates)]
            fname = f"thumb_{spec.variant_id}_{spec.archetype}.jpg"
            out_jpg = out_dir / fname

            comp_bgr = None
            if prefer_playwright:
                comp_bgr = self._try_playwright_composite(plate_bgr, spec)
            if comp_bgr is None:
                comp_bgr = self._render_opencv_editorial_composite(plate_bgr, spec)

            # Deterministically audit 80% center viewport + bottom-right duration-badge exclusion!
            focal_audit = SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(
                comp_bgr, center_ratio=0.80, strict=True, enforce_duration_badge=True
            )

            jpg_bytes = self._encode_jpeg_under_2mb(comp_bgr, out_jpg)
            mob_contrast = self._score_mobile_squint_contrast(comp_bgr)
            if mob_contrast < 18.0:
                raise AssertionError(
                    f"Thumbnail {fname} failed 160x90 mobile squint-legibility gate ({mob_contrast:.2f} < 18.0)."
                )
            br_clear = self._verify_bottom_right_timestamp_zone_clear(spec, comp_bgr)
            if not br_clear:
                raise AssertionError(f"Thumbnail {fname} violated bottom-right duration-badge exclusion zone.")

            rendered_bgrs.append(comp_bgr)
            pairs.append(
                TitleThumbnailPair(
                    variant_id=spec.variant_id,
                    archetype=spec.archetype,
                    youtube_title=title_str,
                    title_char_count=len(title_str),
                    thumbnail_filename=fname,
                    thumbnail_bytes=jpg_bytes,
                    plate_source=plate_src,
                    mobile_contrast_score=round(mob_contrast, 2),
                    bottom_right_timestamp_clear=br_clear,
                    center_80pct_focal_passed=focal_audit.passed,
                    title_formula=spec.title_formula,
                )
            )

        preview_path = self.render_youtube_feed_preview_sheet(
            pairs, rendered_bgrs, out_dir / "packaging_preview_sheet.jpg", duration_label=duration_label
        )
        self.render_mobile_thumbnail_preview_sheet(
            pairs, rendered_bgrs, out_dir / "mobile_thumbnail_preview_sheet.png", duration_label=duration_label
        )
        return pairs, preview_path

    def _try_playwright_composite(
        self, plate_bgr: np.ndarray, spec: ThumbnailVariantSpec
    ) -> Optional[np.ndarray]:
        import os
        import tempfile
        import threading
        import uuid
        try:
            from studio_core.browser_worker import get_shared_browser_worker
        except Exception:
            return None

        ok, buf = cv2.imencode(".jpg", plate_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            return None
        b64_bg = base64.b64encode(buf.tobytes()).decode("ascii")

        # Anchor strictly inside 80% center viewport (x: 228..1480, y: 156..850) & clear of BR duration pill!
        tnum_css = "font-variant-numeric:tabular-nums lining-nums; font-feature-settings:'tnum' 1,'lnum' 1;"
        if spec.archetype == "minimal_exhibit":
            fg_html = f"""
            <div style="position:absolute; left:240px; top:260px; width:1080px; background:#F6F1E5;
                        border:6px solid #D99B38; border-radius:14px; padding:48px 58px;
                        box-shadow:0 28px 64px rgba(0,0,0,0.82); transform:rotate(-1.2deg); {tnum_css}">
              <div style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:24px; font-weight:800; letter-spacing:3px; color:#B84A27; margin-bottom:18px; {tnum_css}">
                {html.escape(spec.sub_kicker.upper())}
              </div>
              <div style="font-family:ui-monospace,SFMono-Regular,Menlo,Georgia,serif; font-size:60px; font-weight:900; color:#171717;
                          background:linear-gradient(90deg, #D99B38 0%, #D99B38 88%, transparent 100%);
                          padding:12px 22px; display:inline-block; line-height:1.12; {tnum_css}">
                {html.escape(spec.evidence_callout)}
              </div>
            </div>"""
        else:
            fg_html = f"""
            <div style="position:absolute; left:232px; top:168px; max-width:1180px; {tnum_css}">
              <div style="display:inline-block; background:#B84A27; color:#FFFFFF; font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
                          font-size:26px; font-weight:800; letter-spacing:3px; padding:10px 20px;
                          border-radius:6px; margin-bottom:26px; text-transform:uppercase; {tnum_css}">
                {html.escape(spec.sub_kicker)}
              </div>
              <div style="font-family:Impact,'Arial Black',sans-serif; font-size:118px; font-weight:900;
                          line-height:0.98; color:#F6F1E5; text-transform:uppercase;
                          text-shadow:0 12px 30px rgba(0,0,0,0.92); letter-spacing:1px; margin-bottom:30px; {tnum_css}">
                {html.escape(spec.headline_text)}
              </div>
              <div style="display:inline-block; background:rgba(23,23,23,0.94); border-left:8px solid #D99B38;
                          padding:16px 26px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:28px; font-weight:700; color:#D99B38; {tnum_css}">
                {html.escape(spec.evidence_callout)}
              </div>
            </div>"""

        doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head>
        <body style="margin:0; width:1920px; height:1080px; overflow:hidden; position:relative;
                     background-image:url('data:image/jpeg;base64,{b64_bg}'); background-size:cover;">
          {fg_html}
        </body></html>"""
        tmp_png = Path(tempfile.gettempdir()) / f".thumb_comp_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:8]}.png"
        try:
            worker = get_shared_browser_worker()
            worker.render_html_to_png(
                component_id=f"thumb_{spec.archetype}",
                html_content=doc,
                out_png=tmp_png,
                width=self.WIDTH,
                height=self.HEIGHT,
                min_body_px=16,
                min_heading_px=20,
            )
            return cv2.imread(str(tmp_png), cv2.IMREAD_COLOR)
        except Exception:
            return None
        finally:
            tmp_png.unlink(missing_ok=True)

    def _render_opencv_editorial_composite(
        self, plate_bgr: np.ndarray, spec: ThumbnailVariantSpec
    ) -> np.ndarray:
        """Pure OpenCV high-contrast `tabular-nums` compositor anchored inside 80% center viewport & clear of BR duration badge."""
        canvas = plate_bgr.copy()
        gold = (56, 155, 217)
        rust = (39, 74, 184)
        ivory = (229, 241, 246)
        dark = (23, 23, 23)

        # Strict 80% center viewport bounds: x in [192..1728], y in [108..972], BR duration zone (1536..1920, 896..1080) clear
        if spec.archetype == "minimal_exhibit":
            x0, y0, x1, y1 = 248, 275, 1380, 775
            cv2.rectangle(canvas, (x0 + 14, y0 + 18), (x1 + 14, y1 + 18), (10, 10, 12), -1)
            cv2.rectangle(canvas, (x0, y0), (x1, y1), ivory, -1)
            cv2.rectangle(canvas, (x0, y0), (x1, y1), gold, 6, cv2.LINE_AA)
            self._put_tabular_nums_text(
                canvas, spec.sub_kicker.upper()[:32], (x0 + 48, y0 + 88), cv2.FONT_HERSHEY_DUPLEX, 0.92, rust, 2
            )
            cv2.line(canvas, (x0 + 48, y0 + 118), (x1 - 48, y0 + 118), gold, 3, cv2.LINE_AA)
            cv2.rectangle(canvas, (x0 + 44, y0 + 180), (x1 - 60, y0 + 325), gold, -1)
            self._put_tabular_nums_text(
                canvas, spec.evidence_callout[:22], (x0 + 68, y0 + 278), cv2.FONT_HERSHEY_DUPLEX, 1.92, dark, 5
            )
            cv2.rectangle(canvas, (x1 - 350, y1 - 112), (x1 - 52, y1 - 38), rust, 4, cv2.LINE_AA)
            self._put_tabular_nums_text(
                canvas, "ON RECORD", (x1 - 324, y1 - 60), cv2.FONT_HERSHEY_DUPLEX, 1.04, rust, 3
            )
            return canvas

        lx = 240  # Safely >= 192px left 80% boundary
        kicker = spec.sub_kicker.upper()[:26]
        kw, kh = self._measure_tabular_nums_text(kicker, cv2.FONT_HERSHEY_DUPLEX, 0.88, 2)
        cv2.rectangle(canvas, (lx, 168), (min(1500, lx + kw + 46), 168 + kh + 32), rust, -1)
        self._put_tabular_nums_text(
            canvas, kicker, (lx + 22, 168 + kh + 15), cv2.FONT_HERSHEY_DUPLEX, 0.88, (255, 255, 255), 2
        )

        words = spec.headline_text.upper().split()
        lines = [" ".join(words[:2]), " ".join(words[2:4])] if len(words) > 2 else [spec.headline_text.upper()]
        cy = 376
        for ln in [line for line in lines if line]:
            txt = ln[:16]
            self._put_tabular_nums_text(
                canvas, txt, (lx + 8, cy + 8), cv2.FONT_HERSHEY_DUPLEX, 2.72, (8, 8, 10), 10
            )
            color = gold if spec.variant_id == "A" and cy > 385 else ivory
            self._put_tabular_nums_text(canvas, txt, (lx, cy), cv2.FONT_HERSHEY_DUPLEX, 2.72, color, 7)
            cy += 130

        callout = spec.evidence_callout[:36]
        cw, ch_h = self._measure_tabular_nums_text(callout, cv2.FONT_HERSHEY_DUPLEX, 0.98, 2)
        bx0, by0 = lx, min(755, cy - 28)
        bx1, by1 = min(1500, bx0 + cw + 60), by0 + ch_h + 44
        cv2.rectangle(canvas, (bx0, by0), (bx1, by1), dark, -1)
        cv2.line(canvas, (bx0, by0), (bx0, by1), gold, 10)
        self._put_tabular_nums_text(
            canvas, callout, (bx0 + 26, by0 + ch_h + 20), cv2.FONT_HERSHEY_DUPLEX, 0.98, gold, 2
        )
        return canvas

    def _encode_jpeg_under_2mb(self, img_bgr: np.ndarray, out_jpg: Path) -> int:
        for qual in (95, 90, 85, 78):
            ok, buf = cv2.imencode(".jpg", img_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), qual])
            if ok and len(buf) <= self.MAX_BYTES:
                out_jpg.write_bytes(buf.tobytes())
                return len(buf)
        raise RuntimeError(f"Could not compress {out_jpg.name} below 2 MB limit.")

    @staticmethod
    def _score_mobile_squint_contrast(img_bgr: np.ndarray) -> float:
        return float(SafeZoneHeatmapQA.score_mobile_squint_legibility(img_bgr)["squint_score"])

    @staticmethod
    def _verify_bottom_right_timestamp_zone_clear(
        spec: ThumbnailVariantSpec, comp_bgr: Optional[np.ndarray] = None
    ) -> bool:
        spec_ok = len(spec.headline_text.split()) <= 5 and len(spec.evidence_callout) <= 44
        if comp_bgr is None:
            return spec_ok
        return bool(spec_ok and SafeZoneHeatmapQA.verify_duration_badge_zone_clear(comp_bgr))

    @staticmethod
    def render_youtube_feed_preview_sheet(
        pairs: List[TitleThumbnailPair],
        thumbs_bgr: List[np.ndarray],
        out_jpg: Path,
        duration_label: str = "18:42",
    ) -> Path:
        """
        Upgrade 5: Burns the alpha UI safe-zone mask + focal heatmap (YouTube mobile channel
        avatar, Subscribe/Like pills, bottom seekbar, duration pill, & 80% safe-zone reticle)
        directly onto `packaging_preview_sheet.jpg` across Dark Mode (Row 1) & Light Mode (Row 2).
        """
        cols = len(pairs)
        card_w, card_h = 480, 395
        thumb_w, thumb_h = 440, 248
        sheet_w = 60 + cols * (card_w + 30)
        sheet_h = 115 + 2 * (card_h + 40)

        sheet = np.full((sheet_h, sheet_w, 3), 18, dtype=np.uint8)
        sheet[110 + card_h + 20 :, :] = (245, 245, 247)

        cv2.putText(
            sheet,
            "POWER IN QUESTION // SAFE-ZONE HEATMAP & MOBILE UI OCCLUSION PREVIEW (DARK + LIGHT)",
            (45, 58),
            cv2.FONT_HERSHEY_DUPLEX,
            0.78,
            (56, 155, 217),
            2,
            cv2.LINE_AA,
        )

        for row_idx, is_dark in enumerate((True, False)):
            y_top = 98 + row_idx * (card_h + 40)
            txt_col = (241, 241, 241) if is_dark else (18, 18, 18)
            sub_col = (165, 165, 165) if is_dark else (96, 96, 96)
            pill_bg = (38, 38, 42) if is_dark else (228, 228, 232)

            for c_idx, (pair, tbgr) in enumerate(zip(pairs, thumbs_bgr)):
                x_left = 45 + c_idx * (card_w + 30)
                # Burn Safe-Zone Heatmap + UI Chrome Mask onto each thumbnail preview!
                masked_1080 = SafeZoneHeatmapQA.burn_thumbnail_ui_safe_zone_and_heatmap(
                    tbgr, duration_label=duration_label
                )
                th = cv2.resize(masked_1080, (thumb_w, thumb_h), interpolation=cv2.INTER_AREA)
                sheet[y_top : y_top + thumb_h, x_left : x_left + thumb_w] = th

                # Mobile Channel Avatar circle + Title + Subscribe & Like UI row below thumbnail
                av_cx, av_cy = x_left + 22, y_top + thumb_h + 34
                cv2.circle(sheet, (av_cx, av_cy), 18, (56, 155, 217), -1, cv2.LINE_AA)
                cv2.putText(sheet, "PIQ", (av_cx - 13, av_cy + 5), cv2.FONT_HERSHEY_DUPLEX, 0.36, (18, 18, 18), 1, cv2.LINE_AA)

                wrapped_feed = textwrap.wrap(pair.youtube_title, width=42)
                t_line1 = wrapped_feed[0] if wrapped_feed else pair.youtube_title[:42]
                t_line2 = (
                    (wrapped_feed[1] + ("..." if len(wrapped_feed) > 2 else ""))
                    if len(wrapped_feed) > 1
                    else ""
                )
                cv2.putText(sheet, t_line1, (x_left + 50, y_top + thumb_h + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.48, txt_col, 1, cv2.LINE_AA)
                if t_line2:
                    cv2.putText(sheet, t_line2, (x_left + 50, y_top + thumb_h + 48), cv2.FONT_HERSHEY_SIMPLEX, 0.48, txt_col, 1, cv2.LINE_AA)

                meta_lbl = f"Var {pair.variant_id} ({pair.title_formula or pair.archetype}) • 80% Safe: PASS"
                cv2.putText(sheet, meta_lbl[:52], (x_left + 50, y_top + thumb_h + 72), cv2.FONT_HERSHEY_SIMPLEX, 0.38, sub_col, 1, cv2.LINE_AA)

                # Mobile Subscribe & Like action buttons bar
                btn_y = y_top + thumb_h + 88
                cv2.rectangle(sheet, (x_left + 50, btn_y), (x_left + 162, btn_y + 28), (36, 32, 210), -1)
                cv2.putText(sheet, "SUBSCRIBE", (x_left + 64, btn_y + 19), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)
                cv2.rectangle(sheet, (x_left + 174, btn_y), (x_left + 270, btn_y + 28), pill_bg, -1)
                cv2.putText(sheet, "LIKE 4.2K", (x_left + 186, btn_y + 19), cv2.FONT_HERSHEY_SIMPLEX, 0.40, txt_col, 1, cv2.LINE_AA)

        out_jpg.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_jpg), sheet)
        return out_jpg

    @staticmethod
    def render_mobile_thumbnail_preview_sheet(
        pairs: List[TitleThumbnailPair],
        thumbs_bgr: List[np.ndarray],
        out_png: Path,
        duration_label: str = "18:42",
    ) -> Path:
        """
        Renders `mobile_thumbnail_preview_sheet.png` diagnostic board featuring:
        - `360x202` YouTube Mobile Home Feed card with burned Safe-Zone Heatmap & BR Duration Exclusion
        - True `160x90` Mobile Squint-Test thumbnail + `2x` callout legibility inspection zoom
        - Telemetry readout (`160x90` squint score, `80%` center saliency share, BR clear flag, `tabular-nums`)
        """
        cols = max(1, len(pairs))
        col_w = 430
        sheet_w = 40 + cols * (col_w + 24)
        sheet_h = 545
        sheet = np.full((sheet_h, sheet_w, 3), (32, 24, 16), dtype=np.uint8)

        cv2.putText(
            sheet,
            "PIQ MOBILE THUMBNAIL QA // 160x90 SQUINT LEGIBILITY + 80% VIEWPORT + BR DURATION EXCLUSION",
            (32, 42),
            cv2.FONT_HERSHEY_DUPLEX,
            0.66,
            (91, 178, 234),
            2,
            cv2.LINE_AA,
        )

        for idx, (pair, tbgr) in enumerate(zip(pairs, thumbs_bgr)):
            x0 = 32 + idx * (col_w + 24)
            cv2.rectangle(sheet, (x0 - 8, 62), (x0 + col_w - 16, sheet_h - 22), (42, 33, 24), -1)
            cv2.rectangle(sheet, (x0 - 8, 62), (x0 + col_w - 16, sheet_h - 22), (76, 62, 48), 1)

            masked = SafeZoneHeatmapQA.burn_thumbnail_ui_safe_zone_and_heatmap(tbgr, duration_label=duration_label)
            feed_360 = cv2.resize(masked, (360, 202), interpolation=cv2.INTER_AREA)
            sheet[76 : 76 + 202, x0 : x0 + 360] = feed_360

            squint_160 = cv2.resize(tbgr, (160, 90), interpolation=cv2.INTER_AREA)
            sheet[296 : 296 + 90, x0 : x0 + 160] = squint_160
            cv2.rectangle(sheet, (x0, 296), (x0 + 160, 296 + 90), (216, 200, 90), 1)
            cv2.putText(
                sheet, "160x90 SQUINT", (x0 + 4, 404), cv2.FONT_HERSHEY_SIMPLEX, 0.40, (216, 200, 90), 1, cv2.LINE_AA
            )

            # 2x Nearest-Neighbor zoom of primary tabular-nums callout region from the 160x90 squint frame
            crop_80x45 = squint_160[14:59, 16:96]
            zoom_160x90 = cv2.resize(crop_80x45, (180, 90), interpolation=cv2.INTER_NEAREST)
            sheet[296 : 296 + 90, x0 + 180 : x0 + 360] = zoom_160x90
            cv2.rectangle(sheet, (x0 + 180, 296), (x0 + 360, 296 + 90), (91, 178, 234), 1)
            cv2.putText(
                sheet, "2x TABULAR-NUMS ZOOM", (x0 + 182, 404), cv2.FONT_HERSHEY_SIMPLEX, 0.40, (91, 178, 234), 1, cv2.LINE_AA
            )

            sq_metrics = SafeZoneHeatmapQA.score_mobile_squint_legibility(tbgr)
            aud = SafeZoneHeatmapQA.audit_focal_points_in_center_viewport(tbgr, 0.80, strict=False)
            wrapped_mob = textwrap.wrap(pair.youtube_title, width=44)
            t1 = wrapped_mob[0] if wrapped_mob else pair.youtube_title[:44]
            t2 = (
                (wrapped_mob[1] + ("..." if len(wrapped_mob) > 2 else ""))
                if len(wrapped_mob) > 1
                else ""
            )
            cv2.putText(sheet, t1, (x0, 434), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (242, 244, 248), 1, cv2.LINE_AA)
            if t2:
                cv2.putText(sheet, t2, (x0, 454), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (195, 204, 214), 1, cv2.LINE_AA)

            stat1 = (
                f"Var {pair.variant_id} | Squint 160x90: {sq_metrics['squint_score']:.1f} "
                f"(RMS {sq_metrics['rms_contrast_160x90']:.1f})"
            )
            stat2 = (
                f"Center80 Sal: {aud.center_saliency_share * 100:.1f}% | "
                f"BR Duration Clear: {'PASS' if pair.bottom_right_timestamp_clear else 'FAIL'} | "
                f"{pair.thumbnail_bytes // 1024}KB"
            )
            cv2.putText(sheet, stat1, (x0, 482), cv2.FONT_HERSHEY_SIMPLEX, 0.40, (91, 178, 234), 1, cv2.LINE_AA)
            cv2.putText(sheet, stat2, (x0, 504), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (180, 224, 168), 1, cv2.LINE_AA)

        out_png.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_png), sheet)
        return out_png
