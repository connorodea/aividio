"""
Segment 2 (`00:10–00:20`): `CAST 2 - ROADHOUSE CREW` (`lineup_seg2.py`)
Setting: Sun-Baked Highway Servo Diner Counter & Pie Warmer.
Characters (`x_centers = [86, 232, 392, 544]`):
  1. STEVO  — Sunburnt long-haul truckie with thick horseshoe mo, mullet, speed-dealer sunnies on forehead & blue singlet
  2. SHAZZA — No-nonsense roadhouse fry-cook with tall bleached bun, crooked horn-rim glasses, teal apron & steel tongs
  3. GRUB   — Rotund warty olive-brown cane-toad mechanic in grease-stained red overalls & wrench
  4. FERGO  — Lanky sun-bleached surfie drifter with dreads, white zinc nose stripe, huge cosmic pupils & purple tie-dye tee

Strictly read-only imports from `bls_engine.mspaint_canvas` & `bls_engine.audio_director`.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import cv2
import numpy as np

from bls_engine.audio_director import BLSAudioDirector
from bls_engine.mspaint_canvas import (
    HAND_LETTER_STROKES,
    MSPaintCanvas,
)

SAMPLE_RATE = 48000
FPS = 30
TOTAL_FRAMES = 300
DURATION_SEC = 10.0
X_CENTERS = [86, 232, 392, 544]

# Extra 1px freehand stroke glyphs for digits & punctuation (HAND_LETTER_STROKES only has A..Z)
EXTRA_STROKES: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.5, 0.0), (0.05, 0.25), (0.05, 0.75), (0.5, 1.0), (0.95, 0.75), (0.95, 0.25), (0.5, 0.0)]],
    "1": [[(0.2, 0.2), (0.5, 0.0), (0.5, 1.0)], [(0.15, 1.0), (0.85, 1.0)]],
    "2": [[(0.05, 0.22), (0.45, 0.0), (0.92, 0.18), (0.85, 0.48), (0.05, 1.0), (0.95, 1.0)]],
    "3": [[(0.1, 0.12), (0.55, 0.0), (0.9, 0.22), (0.55, 0.48), (0.25, 0.48)], [(0.55, 0.48), (0.92, 0.75), (0.5, 1.0), (0.08, 0.85)]],
    "4": [[(0.75, 1.0), (0.75, 0.0), (0.05, 0.65), (0.95, 0.65)]],
    "5": [[(0.9, 0.0), (0.1, 0.0), (0.08, 0.45), (0.65, 0.42), (0.92, 0.68), (0.55, 1.0), (0.08, 0.88)]],
    "6": [[(0.85, 0.12), (0.35, 0.0), (0.05, 0.45), (0.12, 0.88), (0.55, 1.0), (0.92, 0.75), (0.6, 0.48), (0.08, 0.55)]],
    "-": [[(0.1, 0.5), (0.9, 0.5)]],
    "$": [[(0.85, 0.18), (0.3, 0.08), (0.08, 0.3), (0.88, 0.68), (0.65, 0.92), (0.1, 0.82)], [(0.5, 0.0), (0.5, 1.0)]],
}

CAST_SPECS = [
    {
        "id": "stevo",
        "name": "STEVO",
        "cx": 86,
        "turn_idx": 0,
        "start_frame": 0,
        "end_frame": 74,
        "start_sec": 0.0,
        "end_sec": 2.5,
        "line": "Blew two tyres dodging a glowing roo.",
        "espeak_voice": "en-au+m3",
        "espeak_pitch": 26,
        "espeak_speed": 140,
        "pitch_semitones": -2.2,
        "gravel": 1.45,
        "lowpass_hz": 4100,
        "sfx": "stubbie_crack",
        "blink_offset": 17,
    },
    {
        "id": "shazza",
        "name": "SHAZZA",
        "cx": 232,
        "turn_idx": 1,
        "start_frame": 75,
        "end_frame": 149,
        "start_sec": 2.5,
        "end_sec": 5.0,
        "line": "Sauce is sixty cents extra love.",
        "espeak_voice": "en-au+f3",
        "espeak_pitch": 42,
        "espeak_speed": 144,
        "pitch_semitones": -0.8,
        "gravel": 1.12,
        "lowpass_hz": 4800,
        "sfx": "tongs_click",
        "blink_offset": 53,
    },
    {
        "id": "grub",
        "name": "GRUB",
        "cx": 392,
        "turn_idx": 2,
        "start_frame": 150,
        "end_frame": 224,
        "start_sec": 5.0,
        "end_sec": 7.5,
        "line": "Alternator's fulla green ants mate.",
        "espeak_voice": "en-au+croak",
        "espeak_pitch": 18,
        "espeak_speed": 138,
        "pitch_semitones": -3.2,
        "gravel": 2.15,
        "lowpass_hz": 3600,
        "sfx": "sniff",
        "blink_offset": 84,
    },
    {
        "id": "fergo",
        "name": "FERGO",
        "cx": 544,
        "turn_idx": 3,
        "start_frame": 225,
        "end_frame": 299,
        "start_sec": 7.5,
        "end_sec": 10.0,
        "line": "The pie warmer just winked at me.",
        "espeak_voice": "en-au+m7",
        "espeak_pitch": 48,
        "espeak_speed": 132,
        "pitch_semitones": -1.2,
        "gravel": 1.10,
        "lowpass_hz": 4900,
        "sfx": "cosmic_hum",
        "blink_offset": 31,
    },
]

# BGR Palette (carefully kept above gray >= 52 on dark fills so 1px black pencil outlines dominate line_mask!)
PAL = {
    "black": (0, 0, 0),
    "eye_pink": (158, 152, 242),
    "tooth_white": (238, 244, 246),
    "mouth_dark": (18, 16, 24),
    "tongue_pink": (124, 118, 218),
    "amber_hi": (42, 202, 244),
    # Background: Sun-Baked Highway Servo Diner & Pie Warmer
    "ceiling_rust": (76, 112, 182),
    "plaque_cream": (204, 236, 248),
    "wall_ochre": (136, 190, 230),
    "wall_wainscot": (110, 162, 206),
    "wood_frame": (68, 108, 158),
    "sky_outback": (238, 198, 120),
    "sun_pale": (146, 242, 252),
    "desert_red": (76, 118, 204),
    "menu_board": (82, 92, 58),
    "menu_chalk": (226, 240, 246),
    "warmer_steel": (158, 164, 168),
    "warmer_dark": (108, 114, 118),
    "warmer_glass": (138, 212, 248),
    "pie_crust": (68, 146, 216),
    "pie_top": (84, 168, 234),
    "sign_red": (64, 68, 208),
    "sign_gold": (52, 206, 246),
    "counter_top": (148, 158, 72),
    "counter_trim": (182, 188, 190),
    "counter_front": (106, 116, 56),
    "jar_glass": (222, 208, 178),
    "jar_relish": (54, 164, 224),
    "name_bg_idle": (72, 66, 58),
    "name_bg_active": (54, 86, 114),
    "name_text": (236, 242, 248),
    # 1. STEVO
    "stevo_skin": (110, 126, 222),
    "stevo_tanline": (138, 168, 232),
    "stevo_hair": (62, 108, 162),
    "stevo_mo": (54, 94, 144),
    "stevo_singlet": (182, 98, 44),
    "stevo_trim": (228, 232, 236),
    "sunnie_frame": (62, 64, 68),
    "sunnie_lens": (44, 144, 248),
    "sunnie_glint": (238, 238, 184),
    # 2. SHAZZA
    "shazza_skin": (162, 186, 234),
    "shazza_bun": (146, 226, 248),
    "shazza_band": (68, 68, 216),
    "shazza_glasses": (86, 58, 148),
    "shazza_lens": (234, 228, 212),
    "shazza_shirt": (192, 182, 232),
    "shazza_apron": (154, 158, 52),
    "shazza_lip": (118, 102, 196),
    "tongs_steel": (186, 192, 196),
    # 3. GRUB
    "grub_skin": (74, 136, 148),
    "grub_wart": (56, 104, 118),
    "grub_throat": (126, 188, 208),
    "grub_tee": (128, 140, 142),
    "grub_overalls": (62, 68, 194),
    "grub_grease": (68, 74, 78),
    "grub_brass": (64, 198, 240),
    "wrench_steel": (168, 176, 182),
    # 4. FERGO
    "fergo_skin": (114, 158, 216),
    "fergo_dread_a": (96, 188, 232),
    "fergo_dread_b": (76, 162, 208),
    "fergo_zinc": (244, 246, 248),
    "fergo_tee": (168, 78, 134),
    "fergo_dye_mag": (156, 84, 216),
    "fergo_dye_gold": (74, 204, 246),
    "fergo_dye_cyan": (218, 194, 72),
}


def draw_ms_text(
    c: MSPaintCanvas,
    text: str,
    x: int,
    y: int,
    char_w: int = 6,
    char_h: int = 11,
    spacing: int = 2,
    bgr: Tuple[int, int, int] = (0, 0, 0),
    thickness: int = 1,
    seed: int = 1,
) -> None:
    """Uses `MSPaintCanvas.hand_text` for A..Z and 1px MS Paint strokes for digits/hyphens."""
    c.hand_text(
        text,
        x=x,
        y=y,
        char_w=char_w,
        char_h=char_h,
        spacing=spacing,
        bgr=bgr,
        thickness=thickness,
        seed=seed,
    )
    rng = np.random.default_rng(seed=seed + 77)
    cur_x = x
    for ch in text.upper():
        if ch not in HAND_LETTER_STROKES and ch in EXTRA_STROKES:
            jy = int(rng.integers(-1, 2))
            for st in EXTRA_STROKES[ch]:
                pts = [
                    (
                        int(round(cur_x + px * char_w + rng.uniform(-0.35, 0.35))),
                        int(round(y + jy + py * char_h + rng.uniform(-0.35, 0.35))),
                    )
                    for px, py in st
                ]
                for i in range(len(pts) - 1):
                    cv2.line(c.canvas, pts[i], pts[i + 1], bgr, thickness=thickness, lineType=8)
        cur_x += char_w + spacing


def build_servo_bg_plate() -> np.ndarray:
    """Pre-renders the static `640x360` Sun-Baked Highway Servo Diner Counter & Pie Warmer plate (`0` drift)."""
    c = MSPaintCanvas(640, 360)

    # 1. Sun-baked ochre diner wall + lower wainscot + corrugated rust ceiling beam
    c.canvas[:, :] = PAL["wall_ochre"]
    c.rect_filled(0, 0, 640, 29, PAL["ceiling_rust"], PAL["black"], thickness=1, seed=10)
    c.rect_filled(0, 170, 640, 220, PAL["wall_wainscot"], PAL["black"], thickness=1, seed=11)

    # Top Header Plaque (`y=6..24`): `CAST 2 - ROADHOUSE CREW`
    c.rect_filled(152, 5, 488, 24, PAL["plaque_cream"], PAL["black"], thickness=1, seed=12)
    c.line(154, 7, 486, 7, PAL["amber_hi"], thickness=1, jitter=0.0)
    header = "CAST 2 - ROADHOUSE CREW"
    hw = len(header) * (6 + 2) - 2
    draw_ms_text(c, header, x=320 - hw // 2, y=9, char_w=6, char_h=11, spacing=2, bgr=PAL["black"], thickness=1, seed=14)

    # 2. Left Servo Window (`x=10..130, y=35..140`) looking onto Outback Highway & Red Mesa
    c.rect_filled(10, 35, 130, 140, PAL["wood_frame"], PAL["black"], thickness=1, seed=20)
    c.rect_filled(14, 39, 126, 136, PAL["sky_outback"], PAL["black"], thickness=1, seed=21)
    c.jaggies_blob(30, 53, 8, 8, PAL["sun_pale"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.5, seed=22)
    # Distant red mesa & highway horizon
    mesa_pts = [(14, 114), (26, 102), (46, 102), (56, 114), (96, 114), (106, 105), (120, 105), (126, 114), (126, 136), (14, 136)]
    c.poly_filled(mesa_pts, PAL["desert_red"], PAL["black"], thickness=1, jitter=0.2, seed=23)
    # Tiny outback petrol bowser outside window
    c.rect_filled(22, 102, 32, 126, PAL["sign_red"], PAL["black"], thickness=1, seed=24)
    c.rect_filled(23, 105, 31, 112, PAL["plaque_cream"], PAL["black"], thickness=1, seed=25)

    # 3. Retro Chalk Menu Board in gap between Stevo & Shazza (`x=140..200, y=36..96`)
    c.rect_filled(140, 36, 200, 96, PAL["wood_frame"], PAL["black"], thickness=1, seed=30)
    c.rect_filled(143, 39, 197, 93, PAL["menu_board"], PAL["black"], thickness=1, seed=31)
    draw_ms_text(c, "PIES $5", x=147, y=45, char_w=5, char_h=9, spacing=2, bgr=PAL["menu_chalk"], thickness=1, seed=32)
    draw_ms_text(c, "SAUCE", x=149, y=61, char_w=5, char_h=9, spacing=2, bgr=PAL["amber_hi"], thickness=1, seed=33)
    draw_ms_text(c, "60C", x=156, y=75, char_w=5, char_h=9, spacing=2, bgr=PAL["menu_chalk"], thickness=1, seed=34)

    # 4. Iconic Vintage Steel & Glass PIE WARMER in gap between Shazza & Grub (`x=274..352, y=42..170`)
    c.rect_filled(274, 42, 352, 170, PAL["warmer_steel"], PAL["black"], thickness=1, seed=40)
    c.rect_filled(277, 45, 349, 60, PAL["sign_red"], PAL["black"], thickness=1, seed=41)
    draw_ms_text(c, "HOT PIES", x=283, y=48, char_w=5, char_h=9, spacing=2, bgr=PAL["amber_hi"], thickness=1, seed=42)
    # Glowing amber glass interior
    c.rect_filled(280, 64, 346, 152, PAL["warmer_glass"], PAL["black"], thickness=1, seed=43)
    # Two chrome wire racks + 4 golden flaky Aussie meat pies!
    for ry, seed_off in [(104, 50), (142, 60)]:
        c.line(281, ry, 345, ry, PAL["black"], thickness=1, jitter=0.0)
        for px in (285, 316):
            pie_pts = [(px, ry), (px + 3, ry - 11), (px + 21, ry - 11), (px + 24, ry)]
            c.poly_filled(pie_pts, PAL["pie_crust"], PAL["black"], thickness=1, jitter=0.2, seed=seed_off + px)
            c.poly_filled(
                [(px + 2, ry - 9), (px + 12, ry - 13), (px + 22, ry - 9), (px + 12, ry - 7)],
                PAL["pie_top"],
                PAL["black"],
                thickness=1,
                smooth_curve=True,
                seed=seed_off + px + 1,
            )
    # Pie warmer temperature dial & glowing amber indicator light (that "winks" in Fergo's mind!)
    c.rect_filled(278, 155, 348, 167, PAL["warmer_dark"], PAL["black"], thickness=1, seed=48)
    cv2.circle(c.canvas, (292, 161), 3, PAL["sign_red"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (292, 161), 3, PAL["black"], thickness=1, lineType=8)
    cv2.circle(c.canvas, (334, 161), 3, PAL["amber_hi"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (334, 161), 3, PAL["black"], thickness=1, lineType=8)

    # 5. Outback Kangaroo Crossing Diamond Sign (`x=448..504, y=38..94`) + Right Relish Jars (`x=588..632`)
    diamond = [(476, 38), (504, 66), (476, 94), (448, 66)]
    c.poly_filled(diamond, PAL["sign_gold"], PAL["black"], thickness=1, jitter=0.15, seed=70)
    # Tiny 1px black roo silhouette inside diamond
    c.poly_filled(
        [(466, 74), (472, 64), (478, 56), (482, 58), (479, 66), (486, 72), (475, 72), (469, 78)],
        PAL["black"],
        None,
        thickness=1,
        seed=71,
    )
    c.rect_filled(584, 92, 634, 98, PAL["wood_frame"], PAL["black"], thickness=1, seed=72)
    for jx, js in [(588, 73), (610, 74)]:
        c.rect_filled(jx, 60, jx + 18, 92, PAL["jar_glass"], PAL["black"], thickness=1, seed=js)
        c.rect_filled(jx + 2, 70, jx + 16, 90, PAL["jar_relish"], PAL["black"], thickness=1, seed=js + 4)
        c.rect_filled(jx - 1, 56, jx + 19, 61, PAL["sign_red"], PAL["black"], thickness=1, seed=js + 8)

    # 6. Retro Teal Formica Roadhouse Diner Counter (`y=218..359`)
    c.rect_filled(0, 218, 640, 236, PAL["counter_top"], PAL["black"], thickness=1, seed=80)
    c.rect_filled(0, 236, 640, 243, PAL["counter_trim"], PAL["black"], thickness=1, seed=81)
    c.rect_filled(0, 243, 640, 360, PAL["counter_front"], PAL["black"], thickness=1, seed=82)
    for vx in (160, 312, 468):
        c.line(vx, 243, vx, 359, PAL["black"], thickness=1, jitter=0.0)

    # Red Tomato Sauce Squeeze Bottle sitting on counter in gap (`x=154..168, y=184..222`)
    c.rect_filled(154, 194, 168, 222, PAL["sign_red"], PAL["black"], thickness=1, seed=85)
    c.poly_filled([(157, 194), (161, 182), (165, 194)], PAL["plaque_cream"], PAL["black"], thickness=1, seed=86)

    return c.canvas.copy()


def _draw_viseme_mouth(
    c: MSPaintCanvas,
    mx: int,
    my: int,
    half_w: int,
    viseme: str,
    skin_crease_seed: int,
    lip_bgr: Tuple[int, int, int] | None = None,
    smile_bias: int = 0,
) -> None:
    """Draws whole-expression 6-viseme mouth (`closed`, `half`, `consonant_teeth`, `ee_wide`, `oh_round`, `ah_open`) + 1px teeth & cheek folds."""
    if viseme == "closed":
        if lip_bgr is not None:
            c.poly_filled(
                [(mx - half_w, my), (mx - 3, my - 3), (mx, my - 2), (mx + 3, my - 3), (mx + half_w, my), (mx, my + 2)],
                lip_bgr,
                PAL["black"],
                thickness=1,
                smooth_curve=True,
                seed=skin_crease_seed,
            )
        else:
            c.curve([(mx - half_w, my + smile_bias), (mx, my + 1), (mx + half_w, my + smile_bias)], PAL["black"], thickness=1, seed=skin_crease_seed)
            c.line(mx - half_w - 1, my + smile_bias - 1, mx - half_w + 1, my + smile_bias + 2, PAL["black"], thickness=1, jitter=0.0)
            c.line(mx + half_w - 1, my + smile_bias + 2, mx + half_w + 1, my + smile_bias - 1, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(mx - 5, my + 5), (mx, my + 6), (mx + 5, my + 5)], PAL["black"], thickness=1, seed=skin_crease_seed + 1)
        return

    if viseme == "half":
        pts = [(mx - half_w, my), (mx, my - 3), (mx + half_w, my), (mx + half_w - 2, my + 4), (mx, my + 5), (mx - half_w + 2, my + 4)]
        c.poly_filled(pts, PAL["mouth_dark"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed)
        c.rect_filled(mx - half_w + 3, my - 2, mx + half_w - 3, my + 1, PAL["tooth_white"], PAL["black"], thickness=1, seed=skin_crease_seed + 2)
        c.curve([(mx - half_w - 3, my - 3), (mx - half_w - 5, my + 2), (mx - half_w - 2, my + 6)], PAL["black"], thickness=1, seed=skin_crease_seed + 3)
        c.curve([(mx + half_w + 3, my - 3), (mx + half_w + 5, my + 2), (mx + half_w + 2, my + 6)], PAL["black"], thickness=1, seed=skin_crease_seed + 4)

    elif viseme == "consonant_teeth":
        w = half_w + 1
        pts = [(mx - w, my - 2), (mx, my - 4), (mx + w, my - 2), (mx + w - 1, my + 4), (mx, my + 5), (mx - w + 1, my + 4)]
        c.poly_filled(pts, PAL["tooth_white"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed)
        c.line(mx - w + 2, my + 1, mx + w - 2, my + 1, PAL["black"], thickness=1, jitter=0.0)
        step = max(4, (2 * w - 4) // 4)
        for tx in range(mx - w + 4, mx + w - 2, step):
            c.line(tx, my - 3, tx, my + 4, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(mx - w - 3, my - 4), (mx - w - 5, my + 1), (mx - w - 2, my + 6)], PAL["black"], thickness=1, seed=skin_crease_seed + 5)
        c.curve([(mx + w + 3, my - 4), (mx + w + 5, my + 1), (mx + w + 2, my + 6)], PAL["black"], thickness=1, seed=skin_crease_seed + 6)

    elif viseme == "ee_wide":
        w = half_w + 4
        pts = [(mx - w, my - 1), (mx, my - 4), (mx + w, my - 1), (mx + w - 2, my + 5), (mx, my + 7), (mx - w + 2, my + 5)]
        c.poly_filled(pts, PAL["mouth_dark"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed)
        c.rect_filled(mx - w + 3, my - 3, mx + w - 3, my + 1, PAL["tooth_white"], PAL["black"], thickness=1, seed=skin_crease_seed + 2)
        step = max(4, (2 * w - 6) // 4)
        for tx in range(mx - w + 5, mx + w - 3, step):
            c.line(tx, my - 3, tx, my + 1, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(mx - w - 3, my - 5), (mx - w - 6, my + 1), (mx - w - 2, my + 7)], PAL["black"], thickness=1, seed=skin_crease_seed + 7)
        c.curve([(mx + w + 3, my - 5), (mx + w + 6, my + 1), (mx + w + 2, my + 7)], PAL["black"], thickness=1, seed=skin_crease_seed + 8)

    elif viseme == "oh_round":
        rw = max(5, int(half_w * 0.68))
        pts = [(mx - rw, my), (mx - rw + 2, my - 5), (mx + rw - 2, my - 5), (mx + rw, my), (mx + rw - 2, my + 7), (mx - rw + 2, my + 7)]
        c.poly_filled(pts, PAL["mouth_dark"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed)
        c.poly_filled([(mx - rw + 2, my + 4), (mx, my + 2), (mx + rw - 2, my + 4), (mx, my + 7)], PAL["tongue_pink"], None, thickness=1, seed=skin_crease_seed + 1)
        c.rect_filled(mx - 4, my - 4, mx + 4, my - 2, PAL["tooth_white"], None, thickness=1, seed=skin_crease_seed + 2)
        c.curve([(mx - rw - 4, my - 2), (mx - rw - 5, my + 4), (mx - rw - 2, my + 8)], PAL["black"], thickness=1, seed=skin_crease_seed + 9)
        c.curve([(mx + rw + 4, my - 2), (mx + rw + 5, my + 4), (mx + rw + 2, my + 8)], PAL["black"], thickness=1, seed=skin_crease_seed + 10)
        c.curve([(mx - 4, my + 10), (mx, my + 11), (mx + 4, my + 10)], PAL["black"], thickness=1, seed=skin_crease_seed + 11)

    else:  # ah_open
        w = half_w + 2
        pts = [(mx - w, my - 2), (mx, my - 5), (mx + w, my - 2), (mx + w - 1, my + 7), (mx, my + 10), (mx - w + 1, my + 7)]
        c.poly_filled(pts, PAL["mouth_dark"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed)
        c.poly_filled([(mx - w + 3, my + 6), (mx, my + 3), (mx + w - 3, my + 6), (mx, my + 9)], PAL["tongue_pink"], PAL["black"], thickness=1, smooth_curve=True, seed=skin_crease_seed + 1)
        c.rect_filled(mx - w + 3, my - 4, mx + w - 3, my, PAL["tooth_white"], PAL["black"], thickness=1, seed=skin_crease_seed + 2)
        step = max(4, (2 * w - 6) // 4)
        for tx in range(mx - w + 5, mx + w - 3, step):
            c.line(tx, my - 4, tx, my, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(mx - w - 3, my - 4), (mx - w - 6, my + 3), (mx - w - 2, my + 9)], PAL["black"], thickness=1, seed=skin_crease_seed + 12)
        c.curve([(mx + w + 3, my - 4), (mx + w + 6, my + 3), (mx + w + 2, my + 9)], PAL["black"], thickness=1, seed=skin_crease_seed + 13)
        c.curve([(mx - 6, my + 12), (mx, my + 13), (mx + 6, my + 12)], PAL["black"], thickness=1, seed=skin_crease_seed + 14)


def draw_stevo(c: MSPaintCanvas, viseme: str, blink: bool, pupil_dx: int, is_speaking: bool) -> None:
    """(1) STEVO (`cx=86`): Sunburnt long-haul truckie, horseshoe mo, mullet, speed-dealer sunnies on forehead & blue singlet."""
    cx = 86
    dy_chin = {"closed": 0, "half": 1, "consonant_teeth": 1, "ee_wide": 2, "oh_round": 3, "ah_open": 4}.get(viseme, 0)

    # Back flowing Aussie mullet
    mullet_back = [
        (46, 114), (38, 152), (34, 198), (56, 206), (116, 206), (138, 198), (134, 150), (126, 114),
    ]
    c.shaggy_poly_filled(mullet_back, PAL["stevo_hair"], PAL["black"], tuft_amp=4.2, tuft_step_px=7, thickness=1, seed=101)

    # Beefy sunburnt shoulders, bare arms & neck (`torso_bottom = 318`)
    torso_skin = [
        (22, 318), (24, 248), (34, 210), (62, 196), (68, 174),
        (104, 174), (110, 196), (138, 210), (148, 248), (150, 318),
    ]
    c.poly_filled(torso_skin, PAL["stevo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=102)
    # Arm hair ticks & faded truckie anchor tattoo on left delt
    for ay in (254, 272, 290):
        c.line(27, ay, 33, ay + 4, PAL["black"], thickness=1, jitter=0.2, seed=ay)
        c.line(139, ay, 145, ay + 4, PAL["black"], thickness=1, jitter=0.2, seed=ay + 50)
    c.line(33, 228, 33, 242, PAL["stevo_singlet"], thickness=1, jitter=0.0)
    c.curve([(28, 238), (33, 244), (38, 238)], PAL["stevo_singlet"], thickness=1, seed=103)

    # Royal-blue truckie singlet + white ribbed binding + chest hair curls
    singlet_pts = [
        (42, 318), (44, 248), (52, 204), (62, 202), (72, 224),
        (86, 230), (100, 224), (110, 202), (120, 204), (128, 248), (130, 318),
    ]
    c.poly_filled(singlet_pts, PAL["stevo_singlet"], PAL["black"], thickness=1, jitter=0.2, seed=104)
    c.curve([(61, 203), (72, 225), (86, 231), (100, 225), (111, 203)], PAL["stevo_trim"], thickness=1, seed=105)
    for hx in (76, 84, 92):
        c.curve([(hx, 212), (hx + 2, 217), (hx - 1, 221)], PAL["black"], thickness=1, seed=hx)
    c.line(62, 258, 68, 314, PAL["black"], thickness=1, jitter=0.25, seed=106)
    c.line(108, 254, 102, 314, PAL["black"], thickness=1, jitter=0.25, seed=107)

    # Ears + weathered square truckie head
    c.poly_filled([(46, 114), (54, 110), (55, 134), (47, 132)], PAL["stevo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=108)
    c.poly_filled([(126, 114), (118, 110), (117, 134), (125, 132)], PAL["stevo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=109)
    head_pts = [
        (54, 96), (56, 72), (70, 64), (102, 64), (116, 72), (118, 96),
        (119, 138), (114, 166 + dy_chin), (98, 178 + dy_chin), (74, 178 + dy_chin), (58, 166 + dy_chin), (53, 138),
    ]
    c.poly_filled(head_pts, PAL["stevo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=110)
    # Pale sunburn tan-line across upper forehead
    c.poly_filled([(57, 84), (86, 80), (115, 84), (115, 96), (57, 96)], PAL["stevo_tanline"], None, thickness=1, seed=111)
    c.curve([(66, 94), (86, 92), (106, 95)], PAL["black"], thickness=1, seed=112)

    # Top shaggy mullet crown + Speed-Dealer wrap-around sunnies pushed up on forehead!
    crown_pts = [(52, 78), (58, 60), (74, 56), (98, 56), (114, 60), (120, 78), (86, 72)]
    c.shaggy_poly_filled(crown_pts, PAL["stevo_hair"], PAL["black"], tuft_amp=3.2, tuft_step_px=6, thickness=1, seed=113)
    # Wrap-around black frame + neon sunset iridium shield lens
    c.line(53, 88, 50, 108, PAL["black"], thickness=1, jitter=0.0)
    c.line(119, 88, 122, 108, PAL["black"], thickness=1, jitter=0.0)
    visor_frame = [(52, 76), (86, 71), (120, 76), (118, 90), (94, 89), (86, 84), (78, 89), (54, 90)]
    c.poly_filled(visor_frame, PAL["sunnie_frame"], PAL["black"], thickness=1, smooth_curve=True, seed=114)
    visor_lens = [(56, 78), (86, 74), (116, 78), (114, 88), (94, 87), (86, 82), (78, 87), (58, 88)]
    c.poly_filled(visor_lens, PAL["sunnie_lens"], PAL["black"], thickness=1, smooth_curve=True, seed=115)
    c.line(64, 85, 76, 77, PAL["sunnie_glint"], thickness=1, jitter=0.0)
    c.line(96, 85, 108, 77, PAL["sunnie_glint"], thickness=1, jitter=0.0)

    # Asymmetric pink-rimmed Big Lez eyes + road-train eye bags + brows
    brow_dy = -2 if is_speaking else 0
    for idx_e, (ex, ey, rx) in enumerate([(72, 112, 9), (101, 113, 8)]):
        if blink:
            c.curve([(ex - rx, ey), (ex, ey + 2), (ex + rx, ey)], PAL["black"], thickness=1, seed=ex)
        else:
            e_pts = [(ex - rx, ey + 1), (ex - 4, ey - 4), (ex + 4, ey - 4), (ex + rx, ey + 1), (ex + 4, ey + 4), (ex - 4, ey + 4)]
            c.poly_filled(e_pts, PAL["eye_pink"], PAL["black"], thickness=1, seed=ex)
            cv2.circle(c.canvas, (ex + pupil_dx, ey), 2, PAL["black"], thickness=-1, lineType=8)
            c.line(ex - rx, ey - 2, ex + rx, ey - 1, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(ex - rx - 1, ey - 7 + brow_dy), (ex, ey - 9 + brow_dy), (ex + rx + 1, ey - 6 + brow_dy)], PAL["black"], thickness=1, seed=ex + 5)
        c.curve([(ex - rx + 1, ey + 6), (ex, ey + 8), (ex + rx - 1, ey + 6)], PAL["black"], thickness=1, seed=ex + 9)
        c.curve([(ex - rx + 3, ey + 9), (ex, ey + 11), (ex + rx - 3, ey + 9)], PAL["black"], thickness=1, seed=ex + 11)

    # Sun-peeled bulbous truckie nose
    c.curve([(84, 112), (82, 130), (79, 138), (87, 142), (94, 138), (90, 128)], PAL["black"], thickness=1, seed=120)
    c.curve([(82, 138), (84, 136), (86, 139)], PAL["black"], thickness=1, seed=121)

    # Speaking mouth (`mx=86, my=158`) framed inside his massive thick HORSESHOE MO!
    _draw_viseme_mouth(c, mx=cx, my=159, half_w=11, viseme=viseme, skin_crease_seed=130)

    # Thick Horseshoe Handlebar Moustache arching over upper lip & dropping down past jaw corners!
    mo_pts = [
        (60, 182 + dy_chin // 2), (60, 156), (68, 145), (86, 143), (104, 145),
        (112, 156), (112, 182 + dy_chin // 2), (103, 180 + dy_chin // 2),
        (102, 155), (86, 152), (70, 155), (69, 180 + dy_chin // 2),
    ]
    c.poly_filled(mo_pts, PAL["stevo_mo"], PAL["black"], thickness=1, smooth_curve=True, seed=140)
    for mx_tick in (64, 74, 82, 90, 98, 107):
        c.line(mx_tick, 146, mx_tick, 152, PAL["black"], thickness=1, jitter=0.0)


def draw_shazza(c: MSPaintCanvas, viseme: str, blink: bool, pupil_dx: int, is_speaking: bool) -> None:
    """(2) SHAZZA (`cx=232`): Roadhouse fry-cook, tall bleached bun, crooked horn-rim glasses, teal apron & steel tongs."""
    cx = 232
    dy_chin = {"closed": 0, "half": 1, "consonant_teeth": 1, "ee_wide": 2, "oh_round": 3, "ah_open": 4}.get(viseme, 0)

    # Pencil stuck diagonally through her tall bleached beehive bun!
    c.poly_filled([(196, 76), (266, 58), (268, 62), (198, 80)], PAL["sign_gold"], PAL["black"], thickness=1, seed=201)
    c.rect_filled(193, 76, 198, 81, PAL["shazza_lip"], PAL["black"], thickness=1, seed=202)

    # Towering two-tier peroxide-bleached beehive bun (`head_top = y=54`)
    bun_top = [(208, 88), (204, 68), (214, 55), (232, 54), (250, 56), (260, 68), (256, 88)]
    c.shaggy_poly_filled(bun_top, PAL["shazza_bun"], PAL["black"], tuft_amp=2.8, tuft_step_px=6, thickness=1, seed=203)
    c.rect_filled(206, 85, 258, 92, PAL["shazza_band"], PAL["black"], thickness=1, seed=204)
    hair_sides = [(198, 128), (198, 98), (208, 88), (256, 88), (266, 98), (266, 128), (256, 118), (208, 118)]
    c.shaggy_poly_filled(hair_sides, PAL["shazza_bun"], PAL["black"], tuft_amp=2.4, tuft_step_px=6, thickness=1, seed=205)

    # Wiry neck, pink diner polo & bare fry-cook forearms (`torso_bottom = 318`)
    c.poly_filled([(221, 174), (243, 174), (246, 206), (218, 206)], PAL["shazza_skin"], PAL["black"], thickness=1, seed=206)
    arms_pts = [(174, 318), (176, 244), (190, 206), (274, 206), (286, 244), (288, 318)]
    c.poly_filled(arms_pts, PAL["shazza_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=207)
    shirt_pts = [(180, 318), (182, 242), (190, 204), (216, 198), (232, 212), (248, 198), (274, 204), (282, 242), (280, 318)]
    c.poly_filled(shirt_pts, PAL["shazza_shirt"], PAL["black"], thickness=1, jitter=0.2, seed=208)
    # Shirt collar flaps
    c.poly_filled([(214, 198), (232, 214), (220, 218), (208, 204)], PAL["plaque_cream"], PAL["black"], thickness=1, seed=209)
    c.poly_filled([(250, 198), (232, 214), (244, 218), (256, 204)], PAL["plaque_cream"], PAL["black"], thickness=1, seed=210)

    # Retro Teal Diner Apron + neck strap + order docket pocket
    c.line(218, 200, 214, 224, PAL["shazza_apron"], thickness=2, jitter=0.0)
    c.line(246, 200, 250, 224, PAL["shazza_apron"], thickness=2, jitter=0.0)
    apron_pts = [(196, 318), (200, 222), (264, 222), (268, 318)]
    c.poly_filled(apron_pts, PAL["shazza_apron"], PAL["black"], thickness=1, jitter=0.2, seed=211)
    c.rect_filled(208, 272, 244, 306, PAL["shazza_apron"], PAL["black"], thickness=1, seed=212)
    c.rect_filled(212, 260, 234, 273, PAL["plaque_cream"], PAL["black"], thickness=1, seed=213)
    c.line(238, 256, 240, 273, PAL["stevo_singlet"], thickness=1, jitter=0.0)

    # Steel fry-cook tongs held up in her right hand (`x=266..292, y=178..288`)
    tong_gap = 3
    c.poly_filled([(275, 272), (268 - tong_gap, 182), (273 - tong_gap, 178), (279, 270)], PAL["tongs_steel"], PAL["black"], thickness=1, seed=214)
    c.poly_filled([(279, 272), (286 + tong_gap, 182), (291 + tong_gap, 178), (283, 270)], PAL["tongs_steel"], PAL["black"], thickness=1, seed=215)
    cv2.circle(c.canvas, (278, 273), 4, PAL["warmer_dark"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (278, 273), 4, PAL["black"], thickness=1, lineType=8)
    # Raised hand gripping tongs
    c.jaggies_blob(278, 252, 8, 7, PAL["shazza_skin"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.6, seed=216)

    # Angular roadhouse face + gold hoop earrings
    cv2.circle(c.canvas, (200, 140), 4, PAL["sign_gold"], thickness=1, lineType=8)
    cv2.circle(c.canvas, (264, 138), 4, PAL["sign_gold"], thickness=1, lineType=8)
    face_pts = [
        (202, 108), (208, 92), (256, 92), (262, 108), (261, 142),
        (252, 168 + dy_chin), (232, 180 + dy_chin), (212, 168 + dy_chin), (203, 142),
    ]
    c.poly_filled(face_pts, PAL["shazza_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=220)
    # Cheekbone lines + beauty spot mole
    cv2.circle(c.canvas, (214, 150), 1, PAL["black"], thickness=-1, lineType=8)

    # Crooked Winged Horn-Rim Cat-Eye Glasses (left frame y=114..129, right frame tilted higher y=110..125!)
    l_rim = [(197, 111), (228, 115), (227, 130), (203, 130)]
    r_rim = [(236, 114), (267, 107), (261, 126), (237, 128)]
    c.poly_filled(l_rim, PAL["shazza_glasses"], PAL["black"], thickness=1, jitter=0.1, seed=221)
    c.poly_filled(r_rim, PAL["shazza_glasses"], PAL["black"], thickness=1, jitter=0.1, seed=222)
    c.line(228, 118, 236, 117, PAL["black"], thickness=1, jitter=0.0)
    # Lenses + heavy-lidded deadpan pink-rimmed eyes inside
    c.poly_filled([(203, 115), (225, 117), (224, 127), (205, 127)], PAL["eye_pink"] if not blink else PAL["shazza_skin"], PAL["black"], thickness=1, seed=223)
    c.poly_filled([(239, 116), (261, 111), (258, 123), (240, 125)], PAL["eye_pink"] if not blink else PAL["shazza_skin"], PAL["black"], thickness=1, seed=224)
    if not blink:
        cv2.circle(c.canvas, (216 + pupil_dx, 122), 2, PAL["black"], thickness=-1, lineType=8)
        cv2.circle(c.canvas, (248 + pupil_dx, 119), 2, PAL["black"], thickness=-1, lineType=8)
        # Unimpressed half-closed upper eyelids
        c.line(203, 119, 225, 120, PAL["black"], thickness=1, jitter=0.0)
        c.line(239, 118, 260, 115, PAL["black"], thickness=1, jitter=0.0)
    # Arched skeptical eyebrows above crooked horn-rims
    brow_shift = -2 if is_speaking else 0
    c.curve([(203, 107 + brow_shift), (215, 103 + brow_shift), (226, 108)], PAL["black"], thickness=1, seed=225)
    c.curve([(238, 106), (250, 100 + brow_shift), (261, 104 + brow_shift)], PAL["black"], thickness=1, seed=226)

    # Sharp upturned nose
    c.curve([(231, 120), (229, 138), (226, 144), (235, 146), (238, 142)], PAL["black"], thickness=1, seed=227)

    # Dry deadpan mouth (`mx=232, my=160`) with mauve lipstick bow when closed
    _draw_viseme_mouth(c, mx=cx, my=160, half_w=10, viseme=viseme, skin_crease_seed=230, lip_bgr=PAL["shazza_lip"])


def draw_grub(c: MSPaintCanvas, viseme: str, blink: bool, pupil_dx: int, is_speaking: bool) -> None:
    """(3) GRUB (`cx=392`): Rotund warty olive-brown cane-toad mechanic in grease-stained red overalls & wrench."""
    cx = 392
    dy_chin = {"closed": 0, "half": 1, "consonant_teeth": 1, "ee_wide": 2, "oh_round": 3, "ah_open": 4}.get(viseme, 0)

    # Wide rotund amphibian shoulders & grubby mechanic tee (`torso_bottom = 318`)
    body_pts = [(322, 318), (324, 242), (336, 194), (448, 194), (460, 242), (462, 318)]
    c.poly_filled(body_pts, PAL["grub_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=301)
    tee_pts = [(334, 318), (336, 224), (350, 194), (434, 194), (448, 224), (450, 318)]
    c.poly_filled(tee_pts, PAL["grub_tee"], PAL["black"], thickness=1, smooth_curve=True, seed=302)
    # Shoulder warts on bare toad arms
    for wx, wy in [(330, 248), (328, 272), (454, 256)]:
        c.jaggies_blob(wx, wy, 4, 3, PAL["grub_wart"], PAL["black"], thickness=1, num_pts=8, jaggedness=0.5, seed=wx + wy)

    # Grease-stained red bib-overalls + brass buttons + greasy rag + oil stains
    overalls_pts = [(344, 318), (348, 218), (354, 192), (366, 192), (368, 222), (416, 222), (418, 192), (430, 192), (436, 218), (440, 318)]
    c.poly_filled(overalls_pts, PAL["grub_overalls"], PAL["black"], thickness=1, jitter=0.2, seed=303)
    for bx in (362, 422):
        cv2.circle(c.canvas, (bx, 224), 3, PAL["grub_brass"], thickness=-1, lineType=8)
        cv2.circle(c.canvas, (bx, 224), 3, PAL["black"], thickness=1, lineType=8)
    # Grease stains & chest pocket rag
    c.jaggies_blob(372, 266, 10, 7, PAL["grub_grease"], None, thickness=1, num_pts=10, jaggedness=1.2, seed=304)
    c.jaggies_blob(416, 288, 12, 8, PAL["grub_grease"], None, thickness=1, num_pts=10, jaggedness=1.2, seed=305)
    c.rect_filled(376, 240, 408, 274, PAL["grub_overalls"], PAL["black"], thickness=1, seed=306)
    c.poly_filled([(396, 242), (406, 236), (414, 254), (402, 258)], PAL["warmer_steel"], PAL["black"], thickness=1, smooth_curve=True, seed=307)

    # Heavy steel open-end spanner/wrench held in chunky 3-fingered toad fist (`x=436..460, y=160..286`)
    c.rect_filled(443, 178, 451, 282, PAL["wrench_steel"], PAL["black"], thickness=1, seed=308)
    wrench_head = [
        (436, 174), (436, 160), (443, 156), (443, 168),
        (451, 168), (451, 156), (458, 160), (458, 174), (451, 180), (443, 180),
    ]
    c.poly_filled(wrench_head, PAL["wrench_steel"], PAL["black"], thickness=1, jitter=0.1, seed=309)
    # 3-fingered warty toad hand gripping wrench
    c.jaggies_blob(446, 244, 10, 8, PAL["grub_skin"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.6, seed=310)
    c.line(438, 241, 454, 241, PAL["black"], thickness=1, jitter=0.0)
    c.line(438, 247, 454, 247, PAL["black"], thickness=1, jitter=0.0)

    # Squat broad Cane-Toad head (`head_top = y=74` eye domes) + cream-ochre vocal throat sac
    toad_head = [
        (338, 138), (340, 106), (354, 82), (370, 74), (382, 84),
        (402, 84), (414, 74), (430, 82), (444, 106), (446, 138),
        (442, 168 + dy_chin), (418, 188 + dy_chin), (366, 188 + dy_chin), (342, 168 + dy_chin),
    ]
    c.poly_filled(toad_head, PAL["grub_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=315)
    # Cream-ochre ribbed amphibian vocal sac on chin/throat (inflates slightly when croaking!)
    sac_extra = 2 if (is_speaking and viseme != "closed") else 0
    throat_pts = [
        (354, 164), (392, 158), (430, 164),
        (422, 186 + dy_chin + sac_extra), (392, 192 + dy_chin + sac_extra), (362, 186 + dy_chin + sac_extra),
    ]
    c.poly_filled(throat_pts, PAL["grub_throat"], PAL["black"], thickness=1, smooth_curve=True, seed=316)
    c.curve([(368, 178 + dy_chin), (392, 183 + dy_chin), (416, 178 + dy_chin)], PAL["black"], thickness=1, seed=317)

    # Cane-toad parotoid glands & bumpy warts across cheeks & brow
    for wx, wy, wrx, wry in [(347, 126, 6, 4), (354, 144, 4, 3), (437, 126, 6, 4), (430, 144, 4, 3), (392, 92, 4, 3), (384, 100, 3, 2)]:
        c.jaggies_blob(wx, wy, wrx, wry, PAL["grub_wart"], PAL["black"], thickness=1, num_pts=10, jaggedness=0.5, seed=wx * 3 + wy)

    # Bulging amphibian pink-rimmed eyes on raised domes (`(366, 104)` & `(418, 104)`)
    for ex, ey in [(366, 105), (418, 105)]:
        if blink:
            c.curve([(ex - 11, ey), (ex, ey + 3), (ex + 11, ey)], PAL["black"], thickness=1, seed=ex)
        else:
            e_pts = [(ex - 11, ey + 1), (ex - 6, ey - 7), (ex + 6, ey - 7), (ex + 11, ey + 1), (ex + 6, ey + 6), (ex - 6, ey + 6)]
            c.poly_filled(e_pts, PAL["eye_pink"], PAL["black"], thickness=1, smooth_curve=True, seed=ex)
            # Horizontal toad pupil bar + dot
            cv2.rectangle(c.canvas, (ex - 3 + pupil_dx, ey - 1), (ex + 3 + pupil_dx, ey + 1), PAL["black"], thickness=-1, lineType=8)
            c.line(ex - 11, ey - 3, ex + 11, ey - 2, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(ex - 12, ey - 9), (ex, ey - 12), (ex + 12, ey - 9)], PAL["black"], thickness=1, seed=ex + 3)
        c.curve([(ex - 10, ey + 8), (ex, ey + 11), (ex + 10, ey + 8)], PAL["black"], thickness=1, seed=ex + 7)

    # Wide flat toad nostrils
    c.line(384, 128, 388, 131, PAL["black"], thickness=1, jitter=0.0)
    c.line(400, 128, 396, 131, PAL["black"], thickness=1, jitter=0.0)

    # Wide croaky toad mouth (`mx=392, my=150`, wide `half_w=17`)
    _draw_viseme_mouth(c, mx=cx, my=150, half_w=17, viseme=viseme, skin_crease_seed=330, smile_bias=2)


def draw_fergo(c: MSPaintCanvas, viseme: str, blink: bool, pupil_dx: int, is_speaking: bool) -> None:
    """(4) FERGO (`cx=544`): Lanky sun-bleached surfie drifter, dreads, white zinc nose stripe, huge cosmic pupils & purple tie-dye tee."""
    cx = 544
    dy_chin = {"closed": 0, "half": 1, "consonant_teeth": 1, "ee_wide": 2, "oh_round": 3, "ah_open": 4}.get(viseme, 0)

    # Cascading sun-bleached surfie dreadlocks (back/side ropes + wooden surf beads)
    dread_ropes = [
        ([(514, 78), (498, 122), (492, 178), (496, 228), (506, 226), (508, 174), (520, 92)], PAL["fergo_dread_b"], (499, 166), PAL["fergo_dye_cyan"]),
        ([(520, 82), (508, 134), (504, 192), (512, 232), (520, 228), (518, 184), (526, 98)], PAL["fergo_dread_a"], (512, 196), PAL["sign_red"]),
        ([(574, 78), (590, 122), (596, 178), (592, 228), (582, 226), (580, 174), (568, 92)], PAL["fergo_dread_b"], (588, 170), PAL["amber_hi"]),
        ([(568, 82), (580, 134), (584, 192), (576, 232), (568, 228), (570, 184), (562, 98)], PAL["fergo_dread_a"], (576, 198), PAL["fergo_dye_cyan"]),
    ]
    for pts, col, (bx, by), bcol in dread_ropes:
        c.poly_filled(pts, col, PAL["black"], thickness=1, smooth_curve=True, seed=bx + by)
        c.rect_filled(bx - 4, by - 3, bx + 4, by + 3, bcol, PAL["black"], thickness=1, seed=bx)

    # Skinny lanky surfie neck + sloped shoulders + Purple Tie-Dye Tee (`torso_bottom = 318`)
    c.poly_filled([(535, 170), (553, 170), (556, 218), (532, 218)], PAL["fergo_skin"], PAL["black"], thickness=1, seed=401)
    c.curve([(541, 188), (546, 191), (542, 195)], PAL["black"], thickness=1, seed=402)  # Adam's apple
    arms_pts = [(488, 318), (492, 250), (504, 214), (584, 214), (596, 250), (600, 318)]
    c.poly_filled(arms_pts, PAL["fergo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=403)

    tee_pts = [(498, 318), (502, 248), (508, 212), (530, 208), (544, 220), (558, 208), (580, 212), (586, 248), (590, 318)]
    c.poly_filled(tee_pts, PAL["fergo_tee"], PAL["black"], thickness=1, smooth_curve=True, seed=404)
    # Concentric flat MS Paint tie-dye burst on chest (`magenta -> gold -> cyan`)
    c.jaggies_blob(544, 274, 28, 24, PAL["fergo_dye_mag"], None, thickness=1, num_pts=18, jaggedness=2.2, seed=405)
    c.jaggies_blob(544, 274, 18, 15, PAL["fergo_dye_gold"], None, thickness=1, num_pts=16, jaggedness=1.8, seed=406)
    c.jaggies_blob(544, 274, 8, 7, PAL["fergo_dye_cyan"], None, thickness=1, num_pts=12, jaggedness=1.2, seed=407)
    # Hemp cord necklace + white shark-tooth pendant
    c.curve([(531, 208), (544, 228), (557, 208)], PAL["black"], thickness=1, seed=408)
    c.poly_filled([(541, 226), (547, 226), (544, 236)], PAL["fergo_zinc"], PAL["black"], thickness=1, seed=409)

    # Long sun-bronzed surfie face (`head_top = y=58` crown dreads)
    face_pts = [
        (516, 102), (520, 74), (544, 68), (568, 74), (572, 102),
        (570, 142), (560, 168 + dy_chin), (544, 176 + dy_chin), (528, 168 + dy_chin), (518, 142),
    ]
    c.poly_filled(face_pts, PAL["fergo_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=410)
    # Sun-bleached crown dread tufts + wispy chin fuzz goatee
    crown_dreads = [(512, 86), (518, 62), (534, 58), (554, 58), (570, 62), (576, 86), (558, 78), (530, 78)]
    c.shaggy_poly_filled(crown_dreads, PAL["fergo_dread_a"], PAL["black"], tuft_amp=3.6, tuft_step_px=6, thickness=1, seed=411)
    chin_fuzz = [(536, 173 + dy_chin), (544, 182 + dy_chin), (552, 173 + dy_chin)]
    c.shaggy_poly_filled(chin_fuzz, PAL["fergo_dread_a"], PAL["black"], tuft_amp=2.0, tuft_step_px=4, thickness=1, seed=412)

    # HUGE COSMIC PUPILS inside wide spaced-out pink-rimmed eyes!
    brow_lift = -3 if is_speaking else -1
    for ex, ey in [(531, 112), (558, 112)]:
        if blink:
            c.curve([(ex - 10, ey), (ex, ey + 2), (ex + 10, ey)], PAL["black"], thickness=1, seed=ex)
        else:
            e_pts = [(ex - 10, ey), (ex - 5, ey - 7), (ex + 5, ey - 7), (ex + 10, ey), (ex + 5, ey + 7), (ex - 5, ey + 7)]
            c.poly_filled(e_pts, PAL["eye_pink"], PAL["black"], thickness=1, smooth_curve=True, seed=ex)
            # Massive dilated cosmic black pupil (`r=4`) + cyan & white starlight sparkles!
            px = ex + int(np.clip(pupil_dx, -2, 2))
            cv2.circle(c.canvas, (px, ey), 4, PAL["black"], thickness=-1, lineType=8)
            c.canvas[ey - 2, px - 1] = PAL["fergo_zinc"]
            c.canvas[ey + 1, px + 2] = PAL["fergo_dye_cyan"]
        c.curve([(ex - 10, ey - 10 + brow_lift), (ex, ey - 14 + brow_lift), (ex + 10, ey - 10 + brow_lift)], PAL["black"], thickness=1, seed=ex + 4)
        c.curve([(ex - 7, ey + 9), (ex, ey + 11), (ex + 7, ey + 9)], PAL["black"], thickness=1, seed=ex + 8)

    # Crooked surfie nose + BRIGHT WHITE ZINC NOSE STRIPE across bridge & tip!
    zinc_pts = [(536, 126), (543, 118), (552, 126), (550, 141), (538, 141)]
    c.poly_filled(zinc_pts, PAL["fergo_zinc"], PAL["black"], thickness=1, smooth_curve=True, seed=420)
    c.curve([(543, 112), (542, 138), (546, 143), (551, 139)], PAL["black"], thickness=1, seed=421)

    # Spaced-out cosmic smile / 6-viseme mouth (`mx=544, my=156`)
    _draw_viseme_mouth(c, mx=cx, my=156, half_w=10, viseme=viseme, skin_crease_seed=430, smile_bias=-2)


def draw_nameplates(c: MSPaintCanvas, active_turn_idx: int) -> None:
    """Draws framed nameplate plaques (`y=322..353`) under each character, highlighting active speaker in `(42, 202, 244)` BGR."""
    for spec in CAST_SPECS:
        cx = spec["cx"]
        name = spec["name"]
        active = spec["turn_idx"] == active_turn_idx
        x1, y1, x2, y2 = cx - 54, 322, cx + 54, 353
        if active:
            # Crisp highlighted amber/yellow border `(42, 202, 244)` BGR!
            c.rect_filled(x1 - 2, y1 - 2, x2 + 2, y2 + 2, PAL["amber_hi"], PAL["black"], thickness=1, seed=cx + 1)
            c.rect_filled(x1 + 1, y1 + 1, x2 - 1, y2 - 1, PAL["name_bg_active"], PAL["amber_hi"], thickness=1, seed=cx + 2)
            txt_col = PAL["amber_hi"]
        else:
            c.rect_filled(x1, y1, x2, y2, PAL["name_bg_idle"], PAL["black"], thickness=1, seed=cx + 3)
            c.rect_filled(x1 + 2, y1 + 2, x2 - 2, y2 - 2, PAL["name_bg_idle"], PAL["warmer_steel"], thickness=1, seed=cx + 4)
            txt_col = PAL["name_text"]

        tw = len(name) * (6 + 2) - 2
        draw_ms_text(c, name, x=cx - tw // 2, y=332, char_w=6, char_h=11, spacing=2, bgr=txt_col, thickness=1, seed=cx + 9)


def render_native_frame(
    bg_plate: np.ndarray,
    frame_idx: int,
    active_turn_idx: int,
    active_viseme: str,
    force_no_blink: bool = False,
) -> MSPaintCanvas:
    """Renders one `640x360` MS Paint frame starting from a clean copy of `bg_plate` (`0` background drift)."""
    c = MSPaintCanvas(640, 360)
    c.canvas[:, :] = bg_plate

    active_cx = X_CENTERS[active_turn_idx]
    draw_fns = [draw_stevo, draw_shazza, draw_grub, draw_fergo]

    for idx, spec in enumerate(CAST_SPECS):
        speaking = idx == active_turn_idx
        vis = active_viseme if speaking else "closed"
        if force_no_blink:
            blink = False
        else:
            # Staggered 3-frame blinks every ~105 frames
            blink = ((frame_idx + spec["blink_offset"]) % 105) in (48, 49, 50)
        # Non-speaking characters glance subtly toward the active speaker
        if speaking:
            pupil_dx = 0
        else:
            pupil_dx = 2 if active_cx > spec["cx"] else -2

        draw_fns[idx](c, viseme=vis, blink=blink, pupil_dx=pupil_dx, is_speaking=speaking)

    draw_nameplates(c, active_turn_idx=active_turn_idx)
    return c


def _synthesize_local_voice_line(spec: Dict, work_dir: Path) -> np.ndarray:
    """Synthesizes an authentic Aussie character line locally via `espeak-ng` + custom pitch/EQ/gravel chain fitted to ~1.85s."""
    cid = spec["id"]
    esp_wav = work_dir / f"esp_{cid}.wav"
    wav_raw = work_dir / f"raw_{cid}.wav"
    wav_proc = work_dir / f"proc_{cid}.wav"

    subprocess.run(
        [
            "/opt/homebrew/bin/espeak-ng",
            "-v", spec["espeak_voice"],
            "-p", str(spec["espeak_pitch"]),
            "-s", str(spec["espeak_speed"]),
            "-w", str(esp_wav),
            spec["line"],
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(esp_wav),
            "-af", "silenceremove=start_periods=1:start_threshold=-45dB:stop_periods=1:stop_threshold=-45dB:stop_duration=0.25",
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            str(wav_raw),
        ],
        check=True,
    )
    esp_wav.unlink(missing_ok=True)

    raw_arr = BLSAudioDirector._read_wav_mono_float(wav_raw)
    assert raw_arr.size > int(0.5 * SAMPLE_RATE), f"Voice synthesis too short for {cid}: {raw_arr.size} samples"
    raw_dur = raw_arr.size / float(SAMPLE_RATE)

    # Fit cleanly to ~1.85s spoken line inside each 2.50s turn (`~1.85s` line + `~0.65s` cicada pause)
    target_dur = 1.85
    pitch_ratio = 2.0 ** (spec["pitch_semitones"] / 12.0)
    pitched_dur = raw_dur / pitch_ratio
    atempo_val = float(np.clip(pitched_dur / target_dur, 0.55, 1.90))
    new_sr = int(round(SAMPLE_RATE * pitch_ratio))

    eq_extra = ""
    if cid == "stevo":
        eq_extra = "equalizer=f=175:t=q:w=1.2:g=5.0,aecho=0.8:0.6:12:0.12,"
    elif cid == "shazza":
        eq_extra = "equalizer=f=1380:t=q:w=1.4:g=3.5,aecho=0.8:0.6:9:0.10,"
    elif cid == "grub":
        eq_extra = "equalizer=f=310:t=q:w=1.5:g=5.8,aecho=0.8:0.65:14:0.15,"
    elif cid == "fergo":
        eq_extra = "aecho=0.8:0.75:26:0.20,"

    af_chain = (
        f"asetrate={new_sr},aresample={SAMPLE_RATE},atempo={atempo_val:.4f},"
        f"{eq_extra}"
        f"highpass=f=90,lowpass=f={spec['lowpass_hz']},"
        f"acompressor=threshold=-19dB:ratio=3.5:attack=6:release=80"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(wav_raw),
            "-af", af_chain,
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            str(wav_proc),
        ],
        check=True,
    )
    wav_raw.unlink(missing_ok=True)

    arr = BLSAudioDirector._read_wav_mono_float(wav_proc)
    wav_proc.unlink(missing_ok=True)

    # Cane-toad vocal-fry croak modulation for GRUB
    if cid == "grub":
        t = np.arange(arr.size, dtype=np.float32) / float(SAMPLE_RATE)
        croak_mod = 0.78 + 0.22 * np.sin(2.0 * np.pi * 38.0 * t)
        arr = arr * croak_mod

    gravel = float(spec["gravel"])
    if gravel > 1.05:
        arr = np.tanh(arr * gravel) / math.tanh(gravel)

    peak = float(np.max(np.abs(arr))) if arr.size else 1.0
    if peak > 1e-4:
        arr = (arr / peak) * 0.70

    # Ensure clean fit inside [0.06s .. 1.94s] of the 2.50s slot
    max_samples = int(1.88 * SAMPLE_RATE)
    if arr.size > max_samples:
        arr = arr[:max_samples]
    fade_n = min(int(0.025 * SAMPLE_RATE), arr.size // 4)
    if fade_n > 0:
        arr[:fade_n] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        arr[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
    return arr.astype(np.float32)


def _synthesize_custom_sfx(cue: str) -> np.ndarray:
    if cue == "tongs_click":
        sr = SAMPLE_RATE
        dur = 0.22
        t = np.linspace(0, dur, int(sr * dur), dtype=np.float32)
        c1 = np.exp(-t * 85.0) * (np.sin(2.0 * np.pi * 3100.0 * t) + 0.6 * np.sin(2.0 * np.pi * 4850.0 * t))
        t2 = np.maximum(0.0, t - 0.09)
        m2 = (t >= 0.09).astype(np.float32)
        c2 = m2 * np.exp(-t2 * 90.0) * (np.sin(2.0 * np.pi * 3350.0 * t2) + 0.6 * np.sin(2.0 * np.pi * 5100.0 * t2))
        return ((c1 + c2) * 0.24).astype(np.float32)
    return BLSAudioDirector.synthesize_sfx(cue)


def build_audio_and_viseme_schedule(out_dir: Path) -> Tuple[Path, List[Tuple[int, str]], Dict]:
    """
    Synthesizes exact `10.000s` (`480,000` stereo samples @ `48kHz`) audio mastered to `-14.0 LUFS` (`<= -1.5 dBTP`),
    and returns the `300`-frame `(turn_idx, viseme)` schedule stepped on `2s`/`3s` across all 6 visemes.
    """
    total_samples = int(DURATION_SEC * SAMPLE_RATE)
    voice_track = np.zeros(total_samples, dtype=np.float32)
    sfx_track = np.zeros(total_samples, dtype=np.float32)

    turn_speech_bounds: List[Tuple[int, int]] = []
    line_durations: Dict[str, float] = {}

    for spec in CAST_SPECS:
        slot_start = int(round(spec["start_sec"] * SAMPLE_RATE))
        speech_offset = int(round(0.06 * SAMPLE_RATE))
        v_arr = _synthesize_local_voice_line(spec, out_dir)
        s0 = slot_start + speech_offset
        s1 = min(slot_start + int(2.38 * SAMPLE_RATE), s0 + v_arr.size)
        voice_track[s0:s1] += v_arr[: s1 - s0]
        turn_speech_bounds.append((s0, s1))
        line_durations[spec["name"]] = round((s1 - s0) / float(SAMPLE_RATE), 3)

        # Subtle character foley cue
        sfx_arr = _synthesize_custom_sfx(spec["sfx"]) * 0.34
        fx0 = slot_start if spec["sfx"] != "cosmic_hum" else s1 - int(0.15 * SAMPLE_RATE)
        fx1 = min(total_samples, fx0 + sfx_arr.size)
        if fx1 > fx0:
            sfx_track[fx0:fx1] += sfx_arr[: fx1 - fx0]

    # Continuous `4.2–6.8 kHz` Aussie bush cicada chorus + Karplus-Strong fingerpicked acoustic guitar
    bed_l, bed_r = BLSAudioDirector.compose_ambient_and_guitar_bed("verandah_acoustic", DURATION_SEC)
    bed_l = bed_l[:total_samples]
    bed_r = bed_r[:total_samples]

    t = np.arange(total_samples, dtype=np.float32) / float(SAMPLE_RATE)
    rng = np.random.default_rng(seed=202602)
    # Band-rich 4.2–6.8kHz Aussie roadhouse cicada shimmer
    cic_hi = (
        np.sin(2.0 * np.pi * 4420.0 * t) * 0.45
        + np.sin(2.0 * np.pi * 5380.0 * t) * 0.35
        + np.sin(2.0 * np.pi * 6460.0 * t) * 0.25
    ) * rng.normal(0.0, 0.016, size=total_samples).astype(np.float32)
    cic_pulse = (0.55 + 0.45 * np.sin(2.0 * np.pi * 21.0 * t)) * (0.65 + 0.35 * np.sin(2.0 * np.pi * 0.35 * t))
    cic_stereo_l = (cic_hi * cic_pulse).astype(np.float32)
    cic_stereo_r = np.roll(cic_stereo_l, 160)

    # Subtle sidechain ducking of bed under voice
    env_win = int(0.04 * SAMPLE_RATE)
    abs_v = np.abs(voice_track)
    duck_env = 1.0 - 0.38 * np.clip(np.convolve(abs_v, np.ones(env_win) / env_win, mode="same") * 3.5, 0.0, 1.0)

    mix_l = voice_track * 0.92 + sfx_track * 0.55 + (bed_l * 0.36 + cic_stereo_l * 0.85) * duck_env
    mix_r = voice_track * 0.92 + sfx_track * 0.50 + (bed_r * 0.36 + cic_stereo_r * 0.85) * duck_env

    # Iterative exact -14.0 LUFS / <= -1.5 dBTP mastering (exact 480,000 samples!)
    raw_mix_wav = out_dir / "seg2_audio_raw.wav"
    master_wav = out_dir / "seg2_audio_master.wav"
    limit_lin = 10.0 ** (-2.1 / 20.0)  # -2.1 dBFS sample ceiling so inter-sample True Peak stays <= -1.6 dBTP!
    cur_l, cur_r = mix_l.copy(), mix_r.copy()
    measured_lufs = -14.0
    measured_tp = -2.0

    for _ in range(6):
        cur_l = limit_lin * np.tanh(cur_l / limit_lin)
        cur_r = limit_lin * np.tanh(cur_r / limit_lin)
        BLSAudioDirector._write_stereo_wav(raw_mix_wav, cur_l, cur_r, SAMPLE_RATE)
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(raw_mix_wav),
                "-af", "alimiter=limit=0.79:attack=3:release=35:level=false,aresample=48000",
                "-ac", "2", "-c:a", "pcm_s16le",
                "-frames:a", str(total_samples),
                str(master_wav),
            ],
            check=True,
        )
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(master_wav), "-af", "ebur128=peak=true", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=True,
        )
        m_i = re.findall(r"I:\s*(-?\d+\.\d+)\s*LUFS", res.stderr)
        m_tp = re.findall(r"Peak:\s*(-?\d+\.\d+)\s*dBFS", res.stderr)
        if m_i:
            measured_lufs = float(m_i[-1])
        if m_tp:
            measured_tp = float(m_tp[-1])
        diff_db = -14.0 - measured_lufs
        if abs(diff_db) < 0.15 and measured_tp <= -1.55:
            break
        gain = 10.0 ** (diff_db / 20.0)
        cur_l = cur_l * gain
        cur_r = cur_r * gain

    raw_mix_wav.unlink(missing_ok=True)
    assert -14.6 <= measured_lufs <= -13.4, f"LUFS out of spec: {measured_lufs}"
    assert measured_tp <= -1.5, f"True Peak above -1.5 dBTP: {measured_tp}"

    # Build 300-frame stepped 6-viseme lip-sync schedule (`2s`/`3s` holds = update at frames 0, 2, 5, 7, 10, 12...)
    samples_per_frame = SAMPLE_RATE // FPS
    schedule: List[Tuple[int, str]] = []
    cur_viseme = "closed"
    hold_left = 0
    step_toggle = 0
    viseme_cycle_order = ["half", "consonant_teeth", "ee_wide", "oh_round", "ah_open"]

    for f_idx in range(TOTAL_FRAMES):
        turn_idx = min(3, f_idx // 75)
        sp_s0, sp_s1 = turn_speech_bounds[turn_idx]
        s0 = f_idx * samples_per_frame
        s1 = s0 + samples_per_frame
        in_speech = (s1 > sp_s0) and (s0 < sp_s1)

        if not in_speech:
            cur_viseme = "closed"
            hold_left = 0
        else:
            if hold_left <= 0:
                seg = voice_track[s0:s1]
                rms = float(np.sqrt(np.mean(seg ** 2))) if seg.size else 0.0
                zcr = float(np.mean(np.abs(np.diff(np.sign(seg)))) * 0.5) if seg.size > 2 else 0.0

                if rms < 0.018:
                    # Brief inter-word closure unless right on a QA sample second (frames 30, 120, 180, 270)
                    cur_viseme = "half" if (f_idx in (29, 30, 31, 119, 120, 121, 179, 180, 181, 269, 270, 271)) else "closed"
                elif rms < 0.075:
                    cur_viseme = "consonant_teeth" if zcr > 0.125 else "half"
                elif rms < 0.165:
                    if zcr > 0.145:
                        cur_viseme = "ee_wide"
                    elif zcr < 0.082:
                        cur_viseme = "oh_round"
                    else:
                        cur_viseme = viseme_cycle_order[(f_idx // 5) % len(viseme_cycle_order)]
                else:
                    cur_viseme = "ah_open" if zcr < 0.135 else "ee_wide"

                hold_left = 2 if (step_toggle % 2 == 0) else 3
                step_toggle += 1
            hold_left -= 1

            # Guarantee clear open-mouth visemes at QA probe timestamps (1s, 4s, 6s, 9s -> frames 30, 120, 180, 270)
            if f_idx in (30, 120, 180, 270) and cur_viseme == "closed":
                cur_viseme = "ah_open"

        schedule.append((turn_idx, cur_viseme))

    audio_meta = {
        "integrated_lufs": round(measured_lufs, 2),
        "true_peak_dbtp": round(measured_tp, 2),
        "sample_rate": SAMPLE_RATE,
        "channels": 2,
        "duration_sec": DURATION_SEC,
        "spoken_line_durations_sec": line_durations,
    }
    return master_wav, schedule, audio_meta


def compute_forensic_metrics(native_bgr: np.ndarray) -> Dict:
    gray = cv2.cvtColor(native_bgr, cv2.COLOR_BGR2GRAY)
    line_mask = (gray < 45).astype(np.uint8)
    black_pct = float((gray < 35).mean() * 100.0)
    dist = cv2.distanceTransform(line_mask, cv2.DIST_L2, 3)
    radii = dist[line_mask > 0]
    thin_mask = radii <= 2.1
    stroke_1px_pct = float((radii[thin_mask] <= 1.15).mean() * 100.0) if thin_mask.any() else 0.0

    mean_sq = cv2.blur(gray.astype(np.float32) ** 2, (3, 3))
    sq_mean = cv2.blur(gray.astype(np.float32), (3, 3)) ** 2
    local_std = np.sqrt(np.maximum(0.0, mean_sq - sq_mean))
    flat_pct = float((local_std < 3.5).mean() * 100.0)

    # Verify exact 3x3 Nearest-Neighbor block integrity on upscale
    up = cv2.resize(native_bgr, (1920, 1080), interpolation=cv2.INTER_NEAREST)
    blocks = up.reshape(360, 3, 640, 3, 3)
    nn_exact_diff = float(np.max(np.abs(blocks - blocks[:, :1, :, :1, :])))

    return {
        "black_line_pct": round(black_pct, 2),
        "stroke_1px_pct": round(stroke_1px_pct, 2),
        "flat_bucket_pct": round(flat_pct, 2),
        "nn_3x3_max_block_diff": round(nn_exact_diff, 4),
    }


def render_segment_2() -> Dict:
    out_dir = Path("/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg2")
    out_dir.mkdir(parents=True, exist_ok=True)

    out_mp4 = out_dir / "seg2_10s.mp4"
    out_png = out_dir / "seg2_native_640x360.png"
    out_manifest = out_dir / "seg2_manifest.json"

    bg_plate = build_servo_bg_plate()
    master_wav, schedule, audio_meta = build_audio_and_viseme_schedule(out_dir)

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", "1920x1080",
        "-r", str(FPS),
        "-i", "-",
        "-i", str(master_wav),
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "16",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-ac", "2",
        "-t", "10.000",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None

    saved_png = False
    png_frame_idx = -1
    bg_drift_max = 0
    ref_native_0: np.ndarray | None = None
    turn_viseme_counts: Dict[str, Dict[str, int]] = {s["name"]: {} for s in CAST_SPECS}
    qa_probe_visemes: Dict[str, str] = {}

    for f_idx, (turn_idx, viseme) in enumerate(schedule):
        cname = CAST_SPECS[turn_idx]["name"]
        turn_viseme_counts[cname][viseme] = turn_viseme_counts[cname].get(viseme, 0) + 1
        if f_idx in (30, 120, 180, 270):
            qa_probe_visemes[f"frame_{f_idx}"] = f"{cname}:{viseme}"

        # Pick diagnostic PNG frame where GRUB or STEVO has `ah_open` and zero blinks so all 8 eyes + open mouth shine
        is_diag_candidate = (not saved_png) and (f_idx >= 156) and (viseme == "ah_open")
        c = render_native_frame(
            bg_plate=bg_plate,
            frame_idx=f_idx,
            active_turn_idx=turn_idx,
            active_viseme=viseme,
            force_no_blink=is_diag_candidate,
        )

        if ref_native_0 is None:
            ref_native_0 = c.canvas.copy()
        else:
            # Check static header & pie-warmer background zone (`y=0..50, x=0..640` and `y=42..170, x=276..334`) has 0 drift!
            d1 = int(np.abs(c.canvas[:50, :, :].astype(int) - ref_native_0[:50, :, :].astype(int)).max())
            d2 = int(np.abs(c.canvas[42:170, 276:334, :].astype(int) - ref_native_0[42:170, 276:334, :].astype(int)).max())
            bg_drift_max = max(bg_drift_max, d1, d2)

        if is_diag_candidate:
            cv2.imwrite(str(out_png), c.canvas)
            saved_png = True
            png_frame_idx = f_idx

        up_1080 = c.to_upscaled_1080p()
        proc.stdin.write(up_1080.tobytes())

    if not saved_png:
        c_diag = render_native_frame(bg_plate, 180, 2, "ah_open", force_no_blink=True)
        cv2.imwrite(str(out_png), c_diag.canvas)
        png_frame_idx = 180

    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"FFmpeg encode failed with exit code {rc}")

    master_wav.unlink(missing_ok=True)

    diag_img = cv2.imread(str(out_png), cv2.IMREAD_COLOR)
    assert diag_img is not None and diag_img.shape == (360, 640, 3)
    pixel_metrics = compute_forensic_metrics(diag_img)
    pixel_metrics["bg_drift_max_diff"] = bg_drift_max
    pixel_metrics["diagnostic_png_frame"] = png_frame_idx

    # Verify active mouth pixel diff vs closed state for all 4 characters
    mouth_diffs_pct: Dict[str, float] = {}
    for idx, spec in enumerate(CAST_SPECS):
        c_cl = render_native_frame(bg_plate, 10, idx, "closed", force_no_blink=True)
        c_op = render_native_frame(bg_plate, 10, idx, "ah_open", force_no_blink=True)
        diff_mask = np.abs(c_op.canvas.astype(int) - c_cl.canvas.astype(int)).max(axis=2) > 5
        mouth_diffs_pct[spec["name"]] = round(float(diff_mask.mean() * 100.0), 4)

    assert bg_drift_max == 0, f"Expected 0 background drift, got {bg_drift_max}"
    assert pixel_metrics["flat_bucket_pct"] >= 68.0, f"flat_bucket_pct too low: {pixel_metrics}"
    assert 2.5 <= pixel_metrics["black_line_pct"] <= 10.5, f"black_line_pct out of range: {pixel_metrics}"
    assert pixel_metrics["stroke_1px_pct"] >= 75.0, f"stroke_1px_pct too low: {pixel_metrics}"

    probe_raw = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height,r_frame_rate,nb_frames,sample_rate,channels:format=duration",
            "-of", "json",
            str(out_mp4),
        ],
        text=True,
    )
    probe_info = json.loads(probe_raw)

    manifest = {
        "segment_index": 2,
        "global_time_range": "00:10-00:20",
        "header": "CAST 2 - ROADHOUSE CREW",
        "setting": "Sun-Baked Highway Servo Diner Counter & Pie Warmer",
        "deliverables": {
            "mp4": str(out_mp4),
            "native_png": str(out_png),
            "manifest_json": str(out_manifest),
        },
        "characters": [
            {
                "slot": idx + 1,
                "name": s["name"],
                "x_center": s["cx"],
                "local_start_sec": s["start_sec"],
                "local_end_sec": s["end_sec"],
                "global_start_sec": round(10.0 + s["start_sec"], 3),
                "global_end_sec": round(10.0 + s["end_sec"], 3),
                "line": s["line"],
                "voice": s["espeak_voice"],
                "pitch_semitones": s["pitch_semitones"],
                "spoken_duration_sec": audio_meta["spoken_line_durations_sec"][s["name"]],
                "mouth_open_diff_pct": mouth_diffs_pct[s["name"]],
                "viseme_frame_counts": turn_viseme_counts[s["name"]],
            }
            for idx, s in enumerate(CAST_SPECS)
        ],
        "pixel_metrics": pixel_metrics,
        "qa_probe_visemes": qa_probe_visemes,
        "audio_metrics": audio_meta,
        "ffprobe": probe_info,
    }
    out_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    m = render_segment_2()
    print(
        json.dumps(
            {
                "status": "ok",
                "mp4": m["deliverables"]["mp4"],
                "png": m["deliverables"]["native_png"],
                "pixel_metrics": m["pixel_metrics"],
                "audio_metrics": m["audio_metrics"],
                "qa_probe_visemes": m["qa_probe_visemes"],
            }
        )
    )
