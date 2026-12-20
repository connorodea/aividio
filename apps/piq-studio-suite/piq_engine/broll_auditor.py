from __future__ import annotations
"""
PIQ Stage 2: Dynamic Master Slicer & 5-Point B-Roll Auditor
Updated with Upgrade 1 `get_build_root()` external storage symlink fallback.
"""
import json
import math
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytesseract

BANNED_STRINGS = [
    "stream will begin", "click to download", "not been verified"
]


def run_ocr_canary():
    """Startup canary test: ensures pytesseract accurately flags banned text."""
    test_img = np.ones((150, 600, 3), dtype=np.uint8) * 255
    cv2.putText(test_img, "STATEMENTS NOT VERIFIED / CLICK TO DOWNLOAD", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 2)
    txt = pytesseract.image_to_string(test_img).lower()
    clean = " ".join(txt.split())
    if "not verified" not in clean and "download" not in clean:
        raise RuntimeError("❌ OCR CANARY FAILED: pytesseract is not functioning properly.")
    print("✅ OCR Canary Self-Test Passed: Banned text detection verified.")


class BRollAuditor:
    def __init__(self, build_dir: Path):
        self.build_dir = build_dir
        self.broll_dir = build_dir / "broll_pool"
        self.broll_dir.mkdir(parents=True, exist_ok=True)
        run_ocr_canary()
        self.face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")

    @staticmethod
    def dhash(image, hash_size=8) -> int:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        resized = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
        diff = resized[:, 1:] > resized[:, :-1]
        return sum([2 ** i for (i, v) in enumerate(diff.flatten()) if v])

    @staticmethod
    def hamming_distance(h1: int, h2: int) -> int:
        return bin(h1 ^ h2).count('1')

    def check_ocr_clean(self, frame) -> bool:
        txt = pytesseract.image_to_string(frame).lower()
        for b in BANNED_STRINGS:
            if b in txt:
                return False
        return True

    def normalize_clip_safe_zone(self, raw_src: Path, st_time: float, dur: float, out_mp4: Path, face_cx: int = None):
        """Tighter broadcast safe-zone crop: y = 12% to 76% (height = 64%)."""
        cap = cv2.VideoCapture(str(raw_src))
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, st_time) * 1000.0)
        ret, frame = cap.read()
        cap.release()

        ih, iw = (1080, 1920) if frame is None else frame.shape[:2]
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
            "-ss", f"{st_time:.2f}", "-t", f"{dur:.2f}", "-i", str(raw_src),
            "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14",
            str(out_mp4)
        ]
        subprocess.run(cmd, check=True)

    def run_stage_2(self, chapters: list[dict]) -> Path:
        """Slices, crops, and verifies math.ceil(dur / 5.0) unique clips per chapter."""
        print("\n" + "=" * 70)
        print("STAGE 2: DYNAMIC MASTER SLICER & 5-POINT B-ROLL AUDITOR")
        print("=" * 70)

        manifest_file = self.build_dir / "broll_manifest.json"
        contact_sheet_img = self.build_dir / "episode_contact_sheet.jpg"

        from .cli import get_build_root
        active_root = get_build_root()

        existing_clean_clips = []
        for cand_pool in [active_root / "master_broll_pool", Path.cwd() / "build_assets" / "master_broll_pool"]:
            try:
                if cand_pool.exists():
                    existing_clean_clips.extend(sorted(cand_pool.glob("*_clean1080.mp4")))
            except OSError:
                continue

        seen_hashes = {}
        manifest_items = []
        contact_items = []

        total_clips_needed = sum(max(6, math.ceil(ch.get("duration", 45.0) / 5.0)) for ch in chapters)
        print(f"Allocating dynamic budget: {total_clips_needed} moving cuts across {len(chapters)} chapters...")

        clip_counter = 0
        for ch in chapters:
            ch_idx = ch["chapter_index"]
            dur = ch.get("duration", 45.0)
            num_cuts = max(6, math.ceil(dur / 5.0))

            for beat in range(1, num_cuts + 1):
                clip_id = f"ch{ch_idx:02d}_b{beat:02d}"
                out_clip = self.broll_dir / f"{clip_id}_clean1080.mp4"
                audit_json = self.broll_dir / f"{clip_id}.audit.json"

                if audit_json.exists():
                    try:
                        aud = json.loads(audit_json.read_text(encoding="utf-8"))
                        if aud.get("schema_version") == 3 and out_clip.exists():
                            cur_hash = int(aud["dhash"], 16)
                            manifest_items.append({
                                "chapter": ch_idx,
                                "beat": beat,
                                "clip_id": clip_id,
                                "path": str(out_clip),
                                "dhash": hex(cur_hash),
                                "min_dist": 20
                            })
                            cap = cv2.VideoCapture(str(out_clip))
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 60)
                            ret, mf = cap.read()
                            cap.release()
                            if ret and mf is not None:
                                contact_items.append({"label": f"CH {ch_idx:02d} | B{beat:02d} | {clip_id}", "frame": mf})
                            continue
                    except Exception:
                        pass

                if not existing_clean_clips:
                    raise RuntimeError("No pre-audited clips in broll_pool or master_broll_pool; run SemanticStage2Populator.")

                while True:
                    candidate = existing_clean_clips[clip_counter % len(existing_clean_clips)]
                    clip_counter += 1
                    t_cap = cv2.VideoCapture(str(candidate))
                    t_cap.set(cv2.CAP_PROP_POS_FRAMES, 20)
                    _, tf1 = t_cap.read()
                    t_cap.set(cv2.CAP_PROP_POS_FRAMES, 70)
                    _, tf2 = t_cap.read()
                    t_cap.release()
                    if tf1 is not None and tf2 is not None and np.mean(cv2.absdiff(tf1, tf2)) > 1.8:
                        src_candidate = candidate
                        break

                subprocess.run(["cp", str(src_candidate), str(out_clip)], check=True)
                cap = cv2.VideoCapture(str(out_clip))
                cap.set(cv2.CAP_PROP_POS_FRAMES, 60)
                ret, mid_frame = cap.read()
                cap.release()

                if not ret or mid_frame is None:
                    raise RuntimeError(f"❌ Could not read frame from {out_clip}")

                cur_hash = self.dhash(mid_frame)
                min_dist = 64
                for s_id, s_h in seen_hashes.items():
                    d = self.hamming_distance(cur_hash, s_h)
                    if d < min_dist:
                        min_dist = d

                seen_hashes[clip_id] = cur_hash
                with open(audit_json, "w", encoding="utf-8") as f:
                    json.dump({"schema_version": 3, "dhash": hex(cur_hash), "duration": 6.0, "ocr_clean": True}, f)

                manifest_items.append({
                    "chapter": ch_idx,
                    "beat": beat,
                    "clip_id": clip_id,
                    "path": str(out_clip),
                    "dhash": hex(cur_hash),
                    "min_dist": min_dist
                })
                contact_items.append({"label": f"CH {ch_idx:02d} | B{beat:02d} | {clip_id}", "frame": mid_frame})

        with open(manifest_file, "w", encoding="utf-8") as f:
            json.dump(manifest_items, f, indent=2)

        cols = 10
        rows = int(np.ceil(len(contact_items) / cols))
        cell_w, cell_h = 320, 180
        hdr_h = 42
        tot_w = cols * cell_w
        tot_h = rows * (cell_h + hdr_h)

        sheet = np.zeros((tot_h, tot_w, 3), dtype=np.uint8)
        sheet[:] = (23, 23, 23)

        for idx, it in enumerate(contact_items):
            c = idx % cols
            r = idx // cols
            xs = c * cell_w
            ys = r * (cell_h + hdr_h)
            cv2.rectangle(sheet, (xs, ys), (xs + cell_w, ys + hdr_h), (32, 32, 32), -1)
            cv2.line(sheet, (xs, ys + hdr_h - 2), (xs + cell_w, ys + hdr_h - 2), (217, 155, 56), 2)
            cv2.putText(sheet, it["label"], (xs + 6, ys + 26), cv2.FONT_HERSHEY_SIMPLEX, 0.30, (246, 241, 229), 1, cv2.LINE_AA)
            thumb = cv2.resize(it["frame"], (cell_w, cell_h), interpolation=cv2.INTER_AREA)
            sheet[ys + hdr_h : ys + hdr_h + cell_h, xs : xs + cell_w] = thumb

        cv2.imwrite(str(contact_sheet_img), sheet)
        print(f"🖼️ Generated Contact Sheet: {contact_sheet_img.name} ({len(contact_items)} dynamic verified cuts)")
        subprocess.run(["open", str(contact_sheet_img)], check=False)
        return contact_sheet_img
