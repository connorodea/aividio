"""
Big Lez-Style Packaging, MS Paint A/B/C Thumbnail Compositor, & 9:16 Short Bundler (`packaging_director.py`)

Delivers a complete Desktop / G-DRIVE release bundle (`~/Desktop/<Episode Title>/`):
- Master 1080p MS Paint feature `.mp4` + `.srt`
- 3 MS Paint A/B/C Test & Compare Thumbnails (`thumb_A_verandah_stare.jpg`, `thumb_B_yowie_closeup.jpg`, `thumb_C_cosmic_pie.jpg`) rendered at `1920x1080` (`<2MB`) with crude hand-drawn MS Paint title lettering.
- 9:16 Vertical YouTube Short (`short/<Title> - YouTube Short 9x16.mp4` + `short_master_1080x1920.mp4`).
- `youtube_metadata.json` with chapters, tags, and deadpan description.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Dict

import cv2
import numpy as np

from .mspaint_canvas import MSPaintCanvas, MSPaintSceneRenderer, _bgr
from .schemas import CharacterID, EmotionState, EpisodeScript


class BLSPackagingDirector:
    @staticmethod
    def _draw_crude_mspaint_badge(img_bgr: np.ndarray, text: str) -> np.ndarray:
        """Draws a classic blocky MS Paint yellow/black label in the top-left safe zone using 100% hand-drawn MS Paint strokes (zero cv2.putText)."""
        small = cv2.resize(img_bgr, (640, 360), interpolation=cv2.INTER_NEAREST)
        c = MSPaintCanvas(640, 360)
        c.canvas[:, :] = small
        c.rect_filled(20, 16, 290, 56, _bgr("mystery_gold"), _bgr("black"), thickness=1, seed=701)
        c.hand_text(text[:18].upper(), 30, 26, char_w=11, char_h=20, spacing=3, bgr=_bgr("black"), thickness=1, seed=702)
        return c.to_upscaled_1080p()

    @classmethod
    def generate_abc_thumbnails(cls, script: EpisodeScript, thumbs_dir: Path) -> Dict[str, str]:
        thumbs_dir.mkdir(parents=True, exist_ok=True)

        # Thumb A: Side-profile two-shot across roadhouse counter (`SIDE_TWO_SHOT`)
        c_a = MSPaintCanvas(640, 360)
        MSPaintSceneRenderer._render_shop_side_two_shot(c_a, active_speaker=CharacterID.CLAZZA.value, viseme="consonant_teeth", frame_idx=30)
        frame_a = cls._draw_crude_mspaint_badge(c_a.to_upscaled_1080p(), "CHIKO ROLL PORTAL")
        path_a = thumbs_dir / "thumb_A_verandah_stare.jpg"
        cv2.imwrite(str(path_a), frame_a, [int(cv2.IMWRITE_JPEG_QUALITY), 92])

        # Thumb B: Extreme Close-Up Barnaby the Red Bunyip Rage (`DONNY_CU` with angry V-brows)
        c_b = MSPaintCanvas(640, 360)
        MSPaintSceneRenderer._render_donny_closeup(c_b, viseme="ah_open", blink=False, emotion=EmotionState.RAGE.value)
        frame_b = cls._draw_crude_mspaint_badge(c_b.to_upscaled_1080p(), "YEAH NAH MATE")
        path_b = thumbs_dir / "thumb_B_yowie_closeup.jpg"
        cv2.imwrite(str(path_b), frame_b, [int(cv2.IMWRITE_JPEG_QUALITY), 92])

        # Thumb C: Kipper the Frill-Neck Lizard Close-Up at Counter (`CLARENCE_CU` with `oh_round` expression)
        c_c = MSPaintCanvas(640, 360)
        MSPaintSceneRenderer._render_clarence_closeup(c_c, viseme="oh_round", blink=False)
        frame_c = cls._draw_crude_mspaint_badge(c_c.to_upscaled_1080p(), "NULLARBOR TUCKER")
        path_c = thumbs_dir / "thumb_C_cosmic_pie.jpg"
        cv2.imwrite(str(path_c), frame_c, [int(cv2.IMWRITE_JPEG_QUALITY), 92])

        return {
            "thumb_A": str(path_a),
            "thumb_B": str(path_b),
            "thumb_C": str(path_c),
        }

    @classmethod
    def extract_vertical_short(cls, master_mp4: Path, short_dir: Path, title: str) -> Path:
        """Reframes the opening 45 seconds into a crisp Nearest-Neighbor 9:16 (1080x1920) YouTube Short."""
        short_dir.mkdir(parents=True, exist_ok=True)
        short_mp4 = short_dir / "short_master_1080x1920.mp4"
        clean_named = short_dir / f"{title} - YouTube Short 9x16.mp4"

        # Center-crop 1080x1080 square on top of MS Paint letterbox panel to preserve full 2-shot readability
        vf = (
            "crop=1080:1080:420:0,"
            "scale=1080:1350:flags=neighbor,"
            "pad=1080:1920:0:285:color=#101820"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(master_mp4),
                "-t", "45",
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-c:a", "aac", "-b:a", "192k",
                str(short_mp4),
            ],
            check=True,
        )
        shutil.copy2(short_mp4, clean_named)
        return short_mp4

    @classmethod
    def bundle_release(
        cls,
        script: EpisodeScript,
        build_dir: Path,
        master_mp4: Path,
        srt_path: Path,
        release_root: Path,
    ) -> Dict:
        safe_title = "".join(c for c in script.title if c.isalnum() or c in " -_").strip()
        rel_dir = release_root / safe_title
        rel_dir.mkdir(parents=True, exist_ok=True)

        dest_mp4 = rel_dir / f"{safe_title}.mp4"
        dest_srt = rel_dir / f"{safe_title}.srt"
        shutil.copy2(master_mp4, dest_mp4)
        if srt_path.exists():
            shutil.copy2(srt_path, dest_srt)

        contact_src = build_dir / "episode_contact_sheet.jpg"
        if contact_src.exists():
            shutil.copy2(contact_src, rel_dir / "episode_contact_sheet.jpg")

        fcpxml_src = build_dir / f"{script.episode_slug}_resolve.fcpxml"
        if fcpxml_src.exists():
            shutil.copy2(fcpxml_src, rel_dir / f"{safe_title}_DaVinci_Resolve.fcpxml")

        thumbs = cls.generate_abc_thumbnails(script, rel_dir / "thumbnails")
        short_mp4 = cls.extract_vertical_short(master_mp4, rel_dir / "short", safe_title)

        meta = {
            "title_options": [
                script.title,
                f"{script.title} (Full MS Paint Episode)",
                "Donny Put Three Servo Pies in the Dehydrator",
            ],
            "description": (
                f"{script.logline}\n\n"
                "Drawn frame-by-frame in the classic MS Paint aesthetic with original acoustic bush guitar & multi-character voices.\n\n"
                "00:00 Scene 01 - Morning on the Back Verandah\n"
                "00:18 Scene 02 - Kizza Loses the Plot at the Fence\n"
                "00:36 Scene 03 - Bazz and Clazza at the Night Servo\n"
                "00:52 Scene 04 - The Bush Headland Cosmic Epiphany\n"
            ),
            "tags": [
                "big lez style animation",
                "ms paint animation",
                "aussie bush comedy",
                "donny the yowie",
                "brown town tales",
                "indie animation",
            ],
            "thumbnails": thumbs,
            "short_mp4": str(short_mp4),
        }
        meta_path = rel_dir / "youtube_metadata.json"
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

        return {
            "release_dir": str(rel_dir),
            "master_mp4": str(dest_mp4),
            "short_mp4": str(short_mp4),
            "thumbnails": list(thumbs.values()),
            "metadata_json": str(meta_path),
        }
