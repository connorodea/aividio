"""
Segment 3 (`00:20–00:30`) Character Rig & Lineup Renderer (`lineup_seg3.py`)
Header: `CAST 3 - SHED INVENTORS`
Setting: Corrugated-Tin Backyard Shed with pegboard tools & glowing lawnmower core.
Characters (`x_centers = [86, 232, 392, 544]`):
  1. BRUCEY — Grizzled bush welder with bushy beard, brass welding goggles on forehead & leather apron over red flannel.
  2. ZAPPA  — Frazzled white cockatoo-mutant inventor with spiky yellow sulphur crest, cracked spectacles & lab coat.
  3. CHOOK  — Burly square-jawed ex-footy brickie with cauliflower ears, flat-top buzzcut & green-gold hoops jersey.
  4. TAZZA  — Compact scruffy black Tasmanian devil critter with white chest slash, jagged underbite fang & red beanie.
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import cv2
import numpy as np
from scipy import signal

from bls_engine.audio_director import BLSAudioDirector, SAMPLE_RATE
from bls_engine.mspaint_canvas import HAND_LETTER_STROKES, MSPaintCanvas

WIDTH = 640
HEIGHT = 360
OUT_W = 1920
OUT_H = 1080
FPS = 30
TOTAL_FRAMES = 300
DURATION_SEC = 10.0

X_CENTERS = [86, 232, 392, 544]

EXTRA_STROKES: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.5, 0.0), (0.05, 0.25), (0.05, 0.75), (0.5, 1.0), (0.95, 0.75), (0.95, 0.25), (0.5, 0.0)]],
    "1": [[(0.2, 0.2), (0.5, 0.0), (0.5, 1.0)], [(0.15, 1.0), (0.85, 1.0)]],
    "2": [[(0.1, 0.22), (0.5, 0.0), (0.9, 0.22), (0.85, 0.48), (0.1, 1.0), (0.95, 1.0)]],
    "3": [[(0.1, 0.15), (0.55, 0.0), (0.9, 0.22), (0.45, 0.48), (0.92, 0.75), (0.55, 1.0), (0.08, 0.85)]],
    "4": [[(0.75, 1.0), (0.75, 0.0), (0.08, 0.65), (0.95, 0.65)]],
    "-": [[(0.12, 0.5), (0.88, 0.5)]],
}

# BGR Palette (all flat fills strictly keep gray >= 50 so gray < 45 is pure 1px black pencil outlines)
PAL = {
    "black": (0, 0, 0),
    "white": (244, 246, 246),
    "eye_pink": (158, 152, 242),
    "tooth_white": (236, 244, 246),
    "mouth_dark": (48, 44, 72),       # Deep maroon mouth interior (gray ~52 to preserve 1px stroke metric)
    "tongue_red": (96, 92, 206),
    "amber_hi": (42, 202, 244),       # Active speaker nameplate border `(42, 202, 244)` BGR
    "plaque_bg": (204, 226, 236),
    "plaque_bevel": (128, 146, 158),
    "header_bg": (168, 214, 238),
    # Corrugated-Tin Backyard Shed
    "roof_tin": (162, 148, 134),
    "rafter_wood": (72, 112, 164),
    "shed_tin": (176, 196, 182),      # Pale Eucalypt Aussie shed tin
    "shed_rib": (148, 168, 154),
    "sky_blue": (244, 208, 136),
    "bush_ochre": (108, 166, 212),
    "bush_gum": (104, 148, 112),
    "pegboard": (102, 148, 194),
    "bench_top": (78, 122, 174),
    "bench_front": (66, 98, 142),
    "floor_concrete": (132, 142, 148),
    "steel_tool": (182, 178, 172),
    "handle_red": (54, 62, 208),
    "cord_orange": (46, 126, 238),
    "victa_red": (52, 58, 206),
    "micro_beige": (194, 216, 224),
    "core_cyan": (218, 248, 86),
    "core_lime": (108, 252, 186),
    # 1. BRUCEY (Grizzled Bush Welder)
    "brucey_skin": (118, 152, 208),
    "brucey_nose": (102, 126, 212),
    "brucey_beard": (118, 122, 126),
    "brucey_hair": (136, 140, 144),
    "flannel_red": (56, 62, 198),
    "flannel_stripe": (78, 86, 146),
    "apron_leather": (58, 98, 156),
    "apron_strap": (52, 82, 132),
    "brass_gold": (58, 174, 226),
    "lens_teal": (108, 116, 56),
    # 2. ZAPPA (Cockatoo-Mutant Inventor)
    "zappa_feather": (232, 240, 244),
    "zappa_cheek": (146, 228, 248),
    "zappa_crest": (46, 218, 248),
    "zappa_crest_base": (44, 162, 242),
    "zappa_beak": (144, 138, 132),
    "zappa_spec_glass": (242, 232, 198),
    "lab_coat": (236, 234, 228),
    "lab_lapel": (214, 212, 204),
    "nerd_tee": (84, 194, 112),
    "scorch_tan": (122, 148, 168),
    # 3. CHOOK (Ex-Footy Brickie)
    "chook_skin": (114, 156, 214),
    "chook_ear": (106, 138, 208),
    "chook_buzz": (72, 108, 144),
    "jersey_green": (74, 146, 52),
    "jersey_gold": (46, 196, 244),
    "collar_white": (236, 242, 242),
    # 4. TAZZA (Tasmanian Devil Critter)
    "tazza_fur": (66, 60, 62),        # Dark soot-slate devil fur (`gray=62`, crisp contrast for 1px black lines)
    "tazza_muzzle": (82, 74, 84),
    "tazza_nose": (102, 92, 188),
    "tazza_ear_in": (118, 112, 214),
    "tazza_slash": (234, 242, 244),
    "beanie_red": (48, 52, 214),
    "beanie_rib": (44, 48, 182),
}


CAST_SPECS = [
    {
        "id": "brucey",
        "name": "BRUCEY",
        "cx": 86,
        "turn_idx": 0,
        "start_sec": 0.0,
        "end_sec": 2.5,
        "line": "Bolted a microwave to the Victa.",
        "say_voice": "Reed (English (UK))",
        "f0_hz": 84.0,
        "formant_scale": 0.86,
        "gravel": 2.15,
        "nasal": 0.15,
        "jitter_amt": 0.03,
        # Phoneme sequence: (vowel_or_cons, rel_dur, pitch_mult)
        "phonemes": [
            ("B", 0.06, 0.96), ("OH", 0.16, 1.04), ("L", 0.07, 1.00), ("T", 0.06, 0.98), ("IH", 0.10, 0.95), ("D", 0.05, 0.94),
            ("UH", 0.09, 0.96),
            ("M", 0.07, 1.00), ("AH", 0.15, 1.08), ("EE", 0.08, 1.05), ("K", 0.06, 1.00), ("R", 0.06, 0.98), ("OH", 0.12, 0.99),
            ("W", 0.06, 1.02), ("EH", 0.12, 1.04), ("EE", 0.07, 1.00), ("V", 0.06, 0.96),
            ("T", 0.05, 0.95), ("UH", 0.08, 0.94), ("DH", 0.05, 0.93), ("UH", 0.08, 0.92),
            ("V", 0.07, 0.98), ("IH", 0.13, 1.03), ("K", 0.06, 0.95), ("T", 0.06, 0.90), ("AH", 0.16, 0.85),
        ],
    },
    {
        "id": "zappa",
        "name": "ZAPPA",
        "cx": 232,
        "turn_idx": 1,
        "start_sec": 2.5,
        "end_sec": 5.0,
        "line": "Technically it cuts grass yesterday.",
        "say_voice": "Karen",
        "f0_hz": 212.0,
        "formant_scale": 1.22,
        "gravel": 1.35,
        "nasal": 0.65,
        "jitter_amt": 0.08,
        "phonemes": [
            ("T", 0.06, 1.08), ("EH", 0.13, 1.16), ("K", 0.06, 1.04), ("N", 0.06, 1.06), ("IH", 0.09, 1.12), ("K", 0.05, 1.02), ("L", 0.06, 1.05), ("EE", 0.12, 1.18),
            ("IH", 0.08, 1.02), ("T", 0.06, 0.98),
            ("K", 0.06, 1.05), ("AH", 0.14, 1.14), ("T", 0.05, 1.04), ("S", 0.09, 1.00),
            ("G", 0.06, 0.98), ("R", 0.07, 1.04), ("AH", 0.18, 1.12), ("S", 0.10, 1.02),
            ("Y", 0.07, 1.10), ("EH", 0.12, 1.18), ("S", 0.08, 1.06), ("T", 0.05, 1.00), ("UH", 0.09, 0.96), ("D", 0.05, 0.98), ("EH", 0.11, 1.08), ("EE", 0.13, 0.94),
        ],
    },
    {
        "id": "chook",
        "name": "CHOOK",
        "cx": 392,
        "turn_idx": 2,
        "start_sec": 5.0,
        "end_sec": 7.5,
        "line": "Long as it chills a six-pack.",
        "say_voice": "Daniel",
        "f0_hz": 103.0,
        "formant_scale": 0.93,
        "gravel": 1.28,
        "nasal": 0.18,
        "jitter_amt": 0.015,
        "phonemes": [
            ("L", 0.08, 1.00), ("OH", 0.19, 1.02), ("NG", 0.10, 0.99),
            ("AE", 0.11, 0.98), ("Z", 0.07, 0.97),
            ("IH", 0.09, 0.98), ("T", 0.06, 0.97),
            ("CH", 0.09, 1.01), ("IH", 0.14, 1.03), ("L", 0.09, 0.99), ("Z", 0.08, 0.97),
            ("UH", 0.09, 0.96),
            ("S", 0.10, 1.00), ("IH", 0.13, 1.02), ("K", 0.06, 0.98), ("S", 0.09, 0.96),
            ("P", 0.07, 0.98), ("AE", 0.18, 0.95), ("K", 0.09, 0.90),
        ],
    },
    {
        "id": "tazza",
        "name": "TAZZA",
        "cx": 544,
        "turn_idx": 3,
        "start_sec": 7.5,
        "end_sec": 10.0,
        "line": "Stand back I'm pulling the cord.",
        "say_voice": "Rocko (English (UK))",
        "f0_hz": 134.0,
        "formant_scale": 1.04,
        "gravel": 2.65,
        "nasal": 0.35,
        "jitter_amt": 0.065,
        "phonemes": [
            ("S", 0.09, 1.04), ("T", 0.06, 1.06), ("AE", 0.16, 1.12), ("N", 0.07, 1.05), ("D", 0.05, 1.00),
            ("B", 0.06, 1.04), ("AE", 0.16, 1.14), ("K", 0.07, 1.02),
            ("AH", 0.12, 1.08), ("EE", 0.07, 1.06), ("M", 0.08, 1.02),
            ("P", 0.06, 1.05), ("UH", 0.12, 1.10), ("L", 0.07, 1.04), ("IH", 0.10, 1.02), ("NG", 0.08, 0.98),
            ("DH", 0.05, 0.96), ("UH", 0.08, 0.95),
            ("K", 0.07, 1.02), ("OH", 0.22, 0.96), ("R", 0.09, 0.90), ("D", 0.07, 0.86),
        ],
    },
]

# Vowel/Sonorant Formant Targets (F1, F2, F3 in Hz, voiced_gain, noise_gain, noise_freq_hz)
FORMANT_TABLE: Dict[str, Tuple[float, float, float, float, float, float]] = {
    "AH": (740.0, 1180.0, 2450.0, 1.00, 0.03, 1800.0),
    "AE": (680.0, 1680.0, 2480.0, 0.96, 0.03, 2100.0),
    "EH": (530.0, 1840.0, 2520.0, 0.92, 0.03, 2200.0),
    "IH": (400.0, 1980.0, 2580.0, 0.86, 0.03, 2400.0),
    "EE": (290.0, 2280.0, 3050.0, 0.88, 0.05, 3100.0),
    "OH": (460.0, 860.0, 2380.0, 0.98, 0.02, 1200.0),
    "UH": (520.0, 1180.0, 2390.0, 0.84, 0.03, 1600.0),
    "L":  (380.0, 1080.0, 2580.0, 0.68, 0.03, 1800.0),
    "R":  (420.0, 1320.0, 1690.0, 0.72, 0.04, 1700.0),
    "W":  (320.0, 760.0, 2250.0, 0.74, 0.02, 1000.0),
    "Y":  (300.0, 2180.0, 2950.0, 0.76, 0.04, 2800.0),
    "M":  (280.0, 980.0, 2200.0, 0.62, 0.02, 1100.0),
    "N":  (300.0, 1420.0, 2450.0, 0.62, 0.02, 1500.0),
    "NG": (290.0, 1880.0, 2550.0, 0.60, 0.02, 1900.0),
    "V":  (340.0, 1350.0, 2400.0, 0.45, 0.24, 3400.0),
    "DH": (360.0, 1480.0, 2480.0, 0.46, 0.20, 3200.0),
    "Z":  (340.0, 1680.0, 2650.0, 0.44, 0.42, 4800.0),
    "S":  (400.0, 1850.0, 2850.0, 0.00, 0.56, 5400.0),
    "CH": (420.0, 1950.0, 2750.0, 0.00, 0.60, 3600.0),
    "B":  (320.0, 1020.0, 2250.0, 0.34, 0.28, 1200.0),
    "D":  (340.0, 1580.0, 2550.0, 0.32, 0.30, 2600.0),
    "G":  (330.0, 1780.0, 2350.0, 0.32, 0.30, 2100.0),
    "P":  (400.0, 1100.0, 2300.0, 0.00, 0.42, 1450.0),
    "T":  (420.0, 1750.0, 2650.0, 0.00, 0.48, 3900.0),
    "K":  (420.0, 1650.0, 2400.0, 0.00, 0.46, 2450.0),
}


def hand_text_ext(
    c: MSPaintCanvas,
    text: str,
    x: int,
    y: int,
    char_w: int = 7,
    char_h: int = 11,
    spacing: int = 2,
    bgr: Tuple[int, int, int] = (0, 0, 0),
    seed: int = 1,
) -> None:
    """Hand-letters A-Z via MSPaintCanvas.hand_text and digits/hyphens via matching 1px strokes."""
    rng = np.random.default_rng(seed=seed)
    cur_x = x
    for idx, ch in enumerate(text.upper()):
        if ch in HAND_LETTER_STROKES:
            c.hand_text(ch, cur_x, y, char_w=char_w, char_h=char_h, spacing=spacing, bgr=bgr, thickness=1, seed=seed + idx * 7)
        elif ch in EXTRA_STROKES:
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
                    cv2.line(c.canvas, pts[i], pts[i + 1], bgr, thickness=1, lineType=8)
        cur_x += char_w + spacing


def text_pixel_width(text: str, char_w: int, spacing: int) -> int:
    return max(0, len(text) * (char_w + spacing) - spacing)


def build_shed_background_plate() -> np.ndarray:
    """
    Pre-renders ONE static 640x360 MS Paint plate for CAST 3 - SHED INVENTORS:
    Corrugated-Tin Backyard Shed, dusty bush window, tool pegboards, glowing microwave-bolted
    Victa lawnmower core, heavy jarrah workbench, and top hand-lettered header plaque.
    """
    c = MSPaintCanvas(WIDTH, HEIGHT)
    c.canvas[:, :] = PAL["shed_tin"]

    # 1. Slanted Corrugated Tin Roof & Timber Rafter (`y=0..46`)
    c.poly_filled([(0, 0), (639, 0), (639, 42), (0, 46)], PAL["roof_tin"], PAL["black"], thickness=1, jitter=0.2, seed=11)
    c.poly_filled([(0, 42), (639, 38), (639, 48), (0, 52)], PAL["rafter_wood"], PAL["black"], thickness=1, jitter=0.2, seed=12)

    # Sparse corrugated vertical ribs on the Pale Eucalypt tin wall (`y=52..232`, wide flat bucket bands)
    for rx in range(28, 635, 36):
        c.line(rx, 52, rx, 232, PAL["black"], thickness=1, jitter=0.25, seed=100 + rx)

    # 2. Dusty Shed Window on Left (`x=12..126, y=58..134`) showing sunny Aussie outback bush
    c.rect_filled(12, 58, 126, 134, PAL["sky_blue"], PAL["black"], thickness=1, seed=21)
    c.poly_filled([(13, 108), (48, 98), (92, 104), (125, 96), (125, 133), (13, 133)], PAL["bush_ochre"], PAL["black"], thickness=1, seed=22)
    c.poly_filled([(18, 108), (34, 86), (52, 92), (62, 108)], PAL["bush_gum"], PAL["black"], thickness=1, smooth_curve=True, seed=23)
    c.line(69, 58, 69, 134, PAL["black"], thickness=1, jitter=0.2, seed=24)
    c.line(12, 96, 126, 96, PAL["black"], thickness=1, jitter=0.2, seed=25)

    # 3. Left-Center & Right Masonite Tool Pegboards (`x=148..284, y=58..148` & `x=456..626, y=56..148`)
    c.rect_filled(148, 58, 284, 148, PAL["pegboard"], PAL["black"], thickness=1, seed=31)
    # Hand-drawn Wrench & Hacksaw on left pegboard
    c.poly_filled([(164, 72), (174, 72), (172, 128), (166, 128)], PAL["steel_tool"], PAL["black"], thickness=1, seed=32)
    c.jaggies_blob(169, 72, 8, 6, PAL["steel_tool"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.5, seed=33)
    # Hacksaw frame
    c.line(254, 70, 274, 70, PAL["black"], thickness=1, jitter=0.2, seed=34)
    c.line(274, 70, 274, 122, PAL["black"], thickness=1, jitter=0.2, seed=35)
    c.rect_filled(252, 66, 262, 82, PAL["handle_red"], PAL["black"], thickness=1, seed=36)
    c.line(256, 82, 256, 122, PAL["steel_tool"], thickness=1, jitter=0.0, seed=37)

    c.rect_filled(456, 56, 626, 148, PAL["pegboard"], PAL["black"], thickness=1, seed=41)
    # Hammer, Spanner & Coiled Orange Extension Lead on right pegboard
    c.rect_filled(474, 76, 480, 130, PAL["rafter_wood"], PAL["black"], thickness=1, seed=42)
    c.rect_filled(464, 68, 492, 78, PAL["steel_tool"], PAL["black"], thickness=1, seed=43)
    # Coiled orange lead loop
    c.jaggies_blob(596, 98, 18, 24, PAL["cord_orange"], PAL["black"], thickness=1, num_pts=20, jaggedness=0.7, seed=44)
    c.jaggies_blob(596, 98, 9, 13, PAL["pegboard"], PAL["black"], thickness=1, num_pts=16, jaggedness=0.5, seed=45)

    # 4. CENTERPIECE PROP (`x=286..348, y=118..234` cleanly visible between ZAPPA & CHOOK):
    #    Glowing Microwave-Bolted Victa Lawnmower Core sitting on rear bench riser!
    # Beige Microwave bolted on top
    c.rect_filled(288, 124, 344, 174, PAL["micro_beige"], PAL["black"], thickness=1, seed=51)
    # Glowing Cherenkov cyan/lime microwave window
    c.rect_filled(293, 131, 329, 166, PAL["core_cyan"], PAL["black"], thickness=1, seed=52)
    c.jaggies_blob(311, 149, 9, 8, PAL["core_lime"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.6, seed=53)
    # Microwave dial panel
    c.line(333, 130, 333, 168, PAL["black"], thickness=1, jitter=0.1, seed=54)
    cv2.circle(c.canvas, (338, 140), 3, PAL["black"], thickness=1, lineType=8)
    cv2.circle(c.canvas, (338, 152), 3, PAL["black"], thickness=1, lineType=8)
    # Red Victa Lawnmower Deck underneath microwave + jumper leads + handle bar
    c.poly_filled([(282, 174), (350, 174), (356, 206), (278, 206)], PAL["victa_red"], PAL["black"], thickness=1, seed=55)
    c.rect_filled(302, 168, 330, 176, PAL["steel_tool"], PAL["black"], thickness=1, seed=56)
    c.curve([(294, 124), (298, 98), (316, 94), (332, 124)], PAL["black"], thickness=1, seed=57)
    c.curve([(311, 131), (316, 112), (326, 118)], PAL["cord_orange"], thickness=1, seed=58)

    # 5. Heavy Jarrah Shed Workbench (`y=206..318`) & Concrete Kickstrip (`y=318..360`)
    c.rect_filled(0, 206, 639, 232, PAL["bench_top"], PAL["black"], thickness=1, seed=61)
    c.rect_filled(0, 232, 639, 318, PAL["bench_front"], PAL["black"], thickness=1, seed=62)
    c.line(0, 274, 639, 274, PAL["black"], thickness=1, jitter=0.25, seed=63)
    c.rect_filled(0, 318, 639, 359, PAL["floor_concrete"], PAL["black"], thickness=1, seed=64)

    # 6. Top Header Plaque (`y=6..24`): `CAST 3 - SHED INVENTORS`
    header_str = "CAST 3 - SHED INVENTORS"
    tw = text_pixel_width(header_str, char_w=6, spacing=2)
    px1 = (WIDTH - tw) // 2 - 14
    px2 = (WIDTH + tw) // 2 + 14
    c.rect_filled(px1, 5, px2, 25, PAL["header_bg"], PAL["black"], thickness=1, seed=71)
    for bx, by in [(px1 + 4, 9), (px2 - 4, 9), (px1 + 4, 21), (px2 - 4, 21)]:
        cv2.circle(c.canvas, (bx, by), 1, PAL["black"], thickness=-1, lineType=8)
    hand_text_ext(c, header_str, (WIDTH - tw) // 2, 9, char_w=6, char_h=11, spacing=2, bgr=PAL["black"], seed=72)

    return c.canvas.copy()


def _draw_eye(
    c: MSPaintCanvas,
    ex: int,
    ey: int,
    rx: int,
    ry: int,
    blink: bool,
    gaze_dx: int,
    seed: int,
    squint_top: bool = False,
) -> None:
    """Authentic Jarrad Wright asymmetric pink-rimmed `(158,152,242)` BGR eye + bag crease."""
    if blink:
        c.curve([(ex - rx, ey), (ex, ey + 2), (ex + rx, ey)], PAL["black"], thickness=1, seed=seed)
        c.curve([(ex - rx + 1, ey + 4), (ex, ey + 6), (ex + rx - 1, ey + 4)], PAL["black"], thickness=1, seed=seed + 1)
        return
    c.jaggies_blob(ex, ey, rx, ry, PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.45, seed=seed)
    px = int(np.clip(ex + gaze_dx, ex - max(1, rx - 3), ex + max(1, rx - 3)))
    cv2.circle(c.canvas, (px, ey), 2, PAL["black"], thickness=-1, lineType=8)
    if squint_top:
        c.line(ex - rx, ey - ry + 2, ex + rx, ey - ry + 3, PAL["black"], thickness=1, jitter=0.2, seed=seed + 2)
    # Tired Aussie under-eye bag
    c.curve([(ex - rx, ey + ry + 3), (ex, ey + ry + 5), (ex + rx, ey + ry + 2)], PAL["black"], thickness=1, seed=seed + 3)


def _draw_mouth_viseme(
    c: MSPaintCanvas,
    mx: int,
    my: int,
    viseme: str,
    w_scale: float = 1.0,
    fang_underbite: bool = False,
    seed: int = 100,
) -> int:
    """
    Draws all 6 whole-expression MS Paint visemes (`closed`, `half`, `consonant_teeth`,
    `ee_wide`, `oh_round`, `ah_open`) with 1px tooth dividers, cheek folds & chin drop offset.
    Returns vertical chin-drop pixels (`0..4`) so beard/chin shifts organically with jaw!
    """
    ws = w_scale
    if viseme == "closed":
        chin_drop = 0
        w = int(round(9 * ws))
        c.curve([(mx - w - 4, my - 3), (mx - w - 6, my + 3), (mx - w - 3, my + 8)], PAL["black"], thickness=1, seed=seed + 1)
        c.curve([(mx + w + 4, my - 3), (mx + w + 6, my + 3), (mx + w + 3, my + 8)], PAL["black"], thickness=1, seed=seed + 2)
        c.curve([(mx - w, my), (mx - 2, my + 2), (mx + 3, my + 1), (mx + w, my - 1)], PAL["black"], thickness=1, seed=seed + 3)
        if fang_underbite:
            c.poly_filled([(mx - 6, my + 1), (mx - 3, my - 6), (mx, my + 1)], PAL["tooth_white"], PAL["black"], thickness=1, jitter=0.0, seed=seed + 4)
    elif viseme == "oh_round":
        chin_drop = 3
        rx = max(4, int(round(5 * ws)))
        ry = 6
        c.curve([(mx - rx - 6, my - 2), (mx - rx - 8, my + 5), (mx - rx - 5, my + 11)], PAL["black"], thickness=1, seed=seed + 11)
        c.curve([(mx + rx + 6, my - 2), (mx + rx + 8, my + 5), (mx + rx + 5, my + 11)], PAL["black"], thickness=1, seed=seed + 12)
        c.jaggies_blob(mx, my + 3, rx, ry, PAL["mouth_dark"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.35, seed=seed + 13)
        cv2.rectangle(c.canvas, (mx - rx + 2, my - 2), (mx + rx - 2, my), PAL["tooth_white"], thickness=-1, lineType=8)
    elif viseme == "ah_open":
        chin_drop = 4
        rx = max(6, int(round(8 * ws)))
        ry = 7
        c.curve([(mx - rx - 5, my - 3), (mx - rx - 8, my + 5), (mx - rx - 4, my + 12)], PAL["black"], thickness=1, seed=seed + 21)
        c.curve([(mx + rx + 5, my - 3), (mx + rx + 8, my + 5), (mx + rx + 4, my + 12)], PAL["black"], thickness=1, seed=seed + 22)
        c.jaggies_blob(mx, my + 3, rx, ry, PAL["mouth_dark"], PAL["black"], thickness=1, num_pts=16, jaggedness=0.4, seed=seed + 23)
        # Tongue hint
        c.poly_filled([(mx - rx + 3, my + 6), (mx, my + 4), (mx + rx - 3, my + 6), (mx, my + 9)], PAL["tongue_red"], None, thickness=1, seed=seed + 24)
        # Upper teeth row + 1px dividers
        cv2.rectangle(c.canvas, (mx - rx + 2, my - 3), (mx + rx - 2, my), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - rx + 2, my - 3), (mx + rx - 2, my), PAL["black"], thickness=1, lineType=8)
        for tx in range(mx - rx + 5, mx + rx - 2, 3):
            c.line(tx, my - 3, tx, my, PAL["black"], thickness=1, jitter=0.0)
        if fang_underbite:
            c.poly_filled([(mx - rx + 2, my + 9), (mx - rx + 5, my + 3), (mx - rx + 8, my + 9)], PAL["tooth_white"], PAL["black"], thickness=1, jitter=0.0, seed=seed + 25)
    elif viseme in ("consonant_teeth", "ee_wide"):
        chin_drop = 2 if viseme == "ee_wide" else 1
        rx = max(7, int(round((11 if viseme == "ee_wide" else 9) * ws)))
        ry = 4
        c.curve([(mx - rx - 4, my - 3), (mx - rx - 7, my + 4), (mx - rx - 4, my + 9)], PAL["black"], thickness=1, seed=seed + 31)
        c.curve([(mx + rx + 4, my - 3), (mx + rx + 7, my + 4), (mx + rx + 4, my + 9)], PAL["black"], thickness=1, seed=seed + 32)
        c.poly_filled(
            [(mx - rx, my - 1), (mx + rx, my - 1), (mx + rx - 1, my + 6), (mx - rx + 1, my + 6)],
            PAL["tooth_white"] if viseme == "consonant_teeth" else PAL["mouth_dark"],
            PAL["black"],
            thickness=1,
            jitter=0.2,
            seed=seed + 33,
        )
        if viseme == "ee_wide":
            cv2.rectangle(c.canvas, (mx - rx + 2, my - 1), (mx + rx - 2, my + 2), PAL["tooth_white"], thickness=-1, lineType=8)
            c.line(mx - rx + 2, my + 2, mx + rx - 2, my + 2, PAL["black"], thickness=1, jitter=0.0)
        else:
            c.line(mx - rx + 1, my + 2, mx + rx - 1, my + 2, PAL["black"], thickness=1, jitter=0.0)
        for tx in range(mx - rx + 4, mx + rx - 2, 3):
            c.line(tx, my - 1, tx, my + 5, PAL["black"], thickness=1, jitter=0.0)
    else:  # "half"
        chin_drop = 2
        rx = max(6, int(round(7 * ws)))
        c.curve([(mx - rx - 4, my - 2), (mx - rx - 6, my + 4), (mx - rx - 3, my + 9)], PAL["black"], thickness=1, seed=seed + 41)
        c.curve([(mx + rx + 4, my - 2), (mx + rx + 6, my + 4), (mx + rx + 3, my + 9)], PAL["black"], thickness=1, seed=seed + 42)
        c.poly_filled(
            [(mx - rx, my), (mx + rx, my), (mx + rx - 2, my + 5), (mx - rx + 2, my + 5)],
            PAL["mouth_dark"],
            PAL["black"],
            thickness=1,
            jitter=0.2,
            seed=seed + 43,
        )
        cv2.rectangle(c.canvas, (mx - rx + 2, my), (mx + rx - 2, my + 2), PAL["tooth_white"], thickness=-1, lineType=8)
    c.curve([(mx - 6, my + 9 + chin_drop), (mx, my + 11 + chin_drop), (mx + 6, my + 9 + chin_drop)], PAL["black"], thickness=1, seed=seed + 50)
    return chin_drop


def draw_brucey(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    1. BRUCEY (`cx=86`, `x=22..150`): Grizzled bush welder with bushy beard, brass welding goggles
       on forehead & scarred leather apron over red flannel shirt.
    """
    cx = 86
    # Red flannel torso (`y=196..318`)
    flannel_pts = [
        (22, 318), (26, 238), (40, 206), (62, 194),
        (110, 194), (132, 206), (146, 238), (150, 318),
    ]
    c.poly_filled(flannel_pts, PAL["flannel_red"], PAL["black"], thickness=1, smooth_curve=True, seed=101)
    # Flannel plaid shoulder/sleeve lines (1px MS Paint lines)
    for sy in [224, 252, 282, 306]:
        c.line(25, sy, 50, sy, PAL["black"], thickness=1, jitter=0.3, seed=110 + sy)
        c.line(122, sy, 147, sy, PAL["black"], thickness=1, jitter=0.3, seed=120 + sy)
    c.line(36, 212, 32, 316, PAL["black"], thickness=1, jitter=0.3, seed=131)
    c.line(136, 212, 140, 316, PAL["black"], thickness=1, jitter=0.3, seed=132)
    # Flannel collar flaps
    c.poly_filled([(56, 192), (72, 214), (60, 222), (48, 202)], PAL["flannel_red"], PAL["black"], thickness=1, seed=133)
    c.poly_filled([(116, 192), (100, 214), (112, 222), (124, 202)], PAL["flannel_red"], PAL["black"], thickness=1, seed=134)

    # Heavy Leather Welding Apron + Shoulder Straps (`x=46..126, y=202..318`)
    c.poly_filled([(52, 198), (62, 198), (64, 232), (54, 232)], PAL["apron_strap"], PAL["black"], thickness=1, seed=135)
    c.poly_filled([(110, 198), (120, 198), (118, 232), (108, 232)], PAL["apron_strap"], PAL["black"], thickness=1, seed=136)
    c.poly_filled([(46, 228), (126, 228), (130, 318), (42, 318)], PAL["apron_leather"], PAL["black"], thickness=1, seed=137)
    # Brass rivets & chest pocket with welding electrode rod
    for rx in [54, 118]:
        cv2.circle(c.canvas, (rx, 234), 2, PAL["brass_gold"], thickness=-1, lineType=8)
        cv2.circle(c.canvas, (rx, 234), 2, PAL["black"], thickness=1, lineType=8)
    c.rect_filled(66, 258, 106, 294, PAL["apron_strap"], PAL["black"], thickness=1, seed=138)
    c.line(96, 240, 102, 258, PAL["steel_tool"], thickness=1, jitter=0.1, seed=139)
    c.line(95, 240, 101, 258, PAL["black"], thickness=1, jitter=0.1, seed=140)

    # Grizzled Head & Sun-Weathered Scalp (`y=60..168`)
    # Side hair tufts
    c.shaggy_poly_filled([(44, 92), (54, 84), (56, 116), (44, 112)], PAL["brucey_hair"], PAL["black"], tuft_amp=3.5, tuft_step_px=7, thickness=1, seed=141)
    c.shaggy_poly_filled([(118, 84), (128, 92), (128, 112), (116, 116)], PAL["brucey_hair"], PAL["black"], tuft_amp=3.5, tuft_step_px=7, thickness=1, seed=142)
    head_pts = [(52, 74), (68, 60), (104, 60), (120, 74), (122, 146), (86, 166), (50, 146)]
    c.poly_filled(head_pts, PAL["brucey_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=143)
    # Ears
    c.poly_filled([(46, 108), (52, 104), (53, 126), (46, 122)], PAL["brucey_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=144)
    c.poly_filled([(120, 104), (126, 108), (126, 122), (119, 126)], PAL["brucey_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=145)

    # Brass Welding Goggles Pushed Up on Forehead (`y=66..94`)
    c.rect_filled(49, 75, 123, 83, PAL["apron_strap"], PAL["black"], thickness=1, seed=146)
    c.rect_filled(80, 76, 92, 82, PAL["brass_gold"], PAL["black"], thickness=1, seed=147)
    for gx in [68, 104]:
        c.jaggies_blob(gx, 79, 12, 11, PAL["brass_gold"], PAL["black"], thickness=1, num_pts=16, jaggedness=0.45, seed=150 + gx)
        c.jaggies_blob(gx, 79, 8, 7, PAL["lens_teal"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.35, seed=160 + gx)
        c.line(gx - 4, 76, gx + 2, 74, PAL["white"], thickness=1, jitter=0.0, seed=170 + gx)

    # Bushy Beard (`shaggy_poly_filled` shifts slightly with jaw on open visemes!)
    jaw_drop = 3 if (speaking and viseme in ("ah_open", "oh_round")) else (1 if speaking and viseme != "closed" else 0)
    beard_pts = [
        (48, 128), (62, 136), (86, 134), (110, 136), (124, 128),
        (128, 168 + jaw_drop), (116, 206 + jaw_drop), (98, 226 + jaw_drop),
        (74, 226 + jaw_drop), (56, 206 + jaw_drop), (44, 168 + jaw_drop),
    ]
    c.shaggy_poly_filled(beard_pts, PAL["brucey_beard"], PAL["black"], tuft_amp=4.2, tuft_step_px=8, thickness=1, seed=180)
    # 1px internal beard hair straggle lines
    for bx, by in [(64, 174), (78, 184), (94, 182), (108, 172), (84, 202)]:
        c.curve([(bx, by + jaw_drop), (bx - 2, by + 10 + jaw_drop), (bx + 2, by + 18 + jaw_drop)], PAL["black"], thickness=1, seed=185 + bx)

    # Mouth clearing in beard + bushy moustache + bulbous sunburned nose
    c.poly_filled([(68, 144), (104, 144), (102, 164 + jaw_drop), (70, 164 + jaw_drop)], PAL["brucey_skin"], None, thickness=1, seed=190)
    _draw_mouth_viseme(c, cx, 151, viseme if speaking else "closed", w_scale=0.95, seed=191)
    # Grizzled walrus moustache arching above mouth
    c.shaggy_poly_filled([(64, 144), (86, 137), (108, 144), (102, 149), (86, 146), (70, 149)], PAL["brucey_hair"], PAL["black"], tuft_amp=2.2, tuft_step_px=6, thickness=1, seed=192)

    # Eyes, Thick Bushy Brows & Bulbous Welder Nose
    _draw_eye(c, 71, 111, 7, 6, blink, gaze_dx, seed=193, squint_top=True)
    _draw_eye(c, 102, 110, 7, 7, blink, gaze_dx, seed=194, squint_top=False)
    brow_lift = -2 if (speaking and viseme in ("ah_open", "ee_wide")) else 0
    c.poly_filled([(60, 100 + brow_lift), (80, 103 + brow_lift), (79, 107 + brow_lift), (59, 105 + brow_lift)], PAL["brucey_beard"], PAL["black"], thickness=1, seed=195)
    c.poly_filled([(93, 103 + brow_lift), (113, 99 + brow_lift), (114, 104 + brow_lift), (94, 107 + brow_lift)], PAL["brucey_beard"], PAL["black"], thickness=1, seed=196)
    # Bulbous nose drawn after eye rims so bridge sits in front
    c.poly_filled([(82, 112), (92, 114), (96, 131), (86, 137), (76, 132)], PAL["brucey_nose"], PAL["black"], thickness=1, smooth_curve=True, seed=197)
    c.curve([(81, 132), (84, 130), (86, 133)], PAL["black"], thickness=1, seed=198)


def draw_zappa(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    2. ZAPPA (`cx=232`, `x=166..298`): Frazzled white cockatoo-mutant inventor with spiky yellow
       sulphur crest, cracked wire spectacles, hooked beak-nose & singed lab coat.
    """
    cx = 232
    # Singed White Inventor's Lab Coat over Lime Nerd Tee (`y=194..318`)
    coat_pts = [
        (168, 318), (172, 236), (186, 204), (210, 194),
        (254, 194), (278, 204), (292, 236), (296, 318),
    ]
    c.poly_filled(coat_pts, PAL["lab_coat"], PAL["black"], thickness=1, smooth_curve=True, seed=201)
    # Inner lime shirt V-insert
    c.poly_filled([(214, 194), (250, 194), (242, 256), (222, 256)], PAL["nerd_tee"], PAL["black"], thickness=1, seed=202)
    # Lab coat lapels & center seam
    c.poly_filled([(204, 196), (216, 194), (224, 254), (206, 240)], PAL["lab_lapel"], PAL["black"], thickness=1, seed=203)
    c.poly_filled([(260, 196), (248, 194), (240, 254), (258, 240)], PAL["lab_lapel"], PAL["black"], thickness=1, seed=204)
    c.line(232, 256, 232, 318, PAL["black"], thickness=1, jitter=0.25, seed=205)
    c.line(188, 224, 184, 316, PAL["black"], thickness=1, jitter=0.3, seed=206)
    c.line(276, 224, 280, 316, PAL["black"], thickness=1, jitter=0.3, seed=207)
    # Pocket protector with screwdrivers + singe mark on shoulder
    c.rect_filled(252, 258, 276, 288, PAL["lab_lapel"], PAL["black"], thickness=1, seed=208)
    c.rect_filled(256, 244, 261, 258, PAL["handle_red"], PAL["black"], thickness=1, seed=209)
    c.rect_filled(265, 247, 270, 258, PAL["amber_hi"], PAL["black"], thickness=1, seed=210)
    c.jaggies_blob(186, 222, 7, 5, PAL["scorch_tan"], PAL["black"], thickness=1, num_pts=10, jaggedness=1.1, seed=211)

    # Feathered Neck & Spiky Yellow Sulphur Crest (`y=42..90`)
    c.poly_filled([(218, 174), (246, 174), (250, 198), (214, 198)], PAL["zappa_feather"], PAL["black"], thickness=1, seed=212)
    crest_twitch = -2 if (speaking and viseme in ("ah_open", "ee_wide")) else 0
    crest_pts = [
        (210, 84), (192, 66 + crest_twitch), (214, 72),
        (206, 48 + crest_twitch), (225, 66),
        (230, 42 + crest_twitch), (240, 66),
        (258, 47 + crest_twitch), (248, 72),
        (272, 64 + crest_twitch), (254, 84),
    ]
    c.poly_filled(crest_pts, PAL["zappa_crest"], PAL["black"], thickness=1, jitter=0.25, seed=213)
    c.poly_filled([(214, 82), (224, 68), (232, 78), (242, 68), (250, 82)], PAL["zappa_crest_base"], PAL["black"], thickness=1, seed=214)

    # Ruffled White Cockatoo-Mutant Head (`y=76..182`)
    jaw_drop = 3 if (speaking and viseme in ("ah_open", "oh_round")) else 0
    head_pts = [
        (196, 94), (208, 76), (256, 76), (268, 94),
        (274, 134), (260, 168 + jaw_drop), (232, 180 + jaw_drop),
        (204, 168 + jaw_drop), (190, 134),
    ]
    c.shaggy_poly_filled(head_pts, PAL["zappa_feather"], PAL["black"], tuft_amp=3.0, tuft_step_px=9, thickness=1, seed=215)
    # Pale sulphur cheek patches
    c.jaggies_blob(204, 140, 8, 7, PAL["zappa_cheek"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.6, seed=216)
    c.jaggies_blob(260, 140, 8, 7, PAL["zappa_cheek"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.6, seed=217)

    # Oversized Asymmetric Wire Spectacles (`left lens cracked!`) + Manic Pink Eyes
    # Spectacle lenses fill
    c.jaggies_blob(214, 112, 14, 13, PAL["zappa_spec_glass"], PAL["black"], thickness=1, num_pts=18, jaggedness=0.35, seed=220)
    c.jaggies_blob(250, 111, 13, 12, PAL["zappa_spec_glass"], PAL["black"], thickness=1, num_pts=18, jaggedness=0.35, seed=221)
    c.line(228, 111, 237, 111, PAL["black"], thickness=1, jitter=0.0, seed=222)
    c.line(192, 108, 200, 112, PAL["black"], thickness=1, jitter=0.0, seed=223)
    c.line(263, 111, 272, 107, PAL["black"], thickness=1, jitter=0.0, seed=224)
    # Eyes inside glasses
    _draw_eye(c, 215, 113, 7, 7, blink, gaze_dx, seed=225)
    _draw_eye(c, 249, 112, 6, 6, blink, gaze_dx, seed=226)
    # Spiderweb crack on left spectacle lens!
    c.line(205, 103, 212, 110, PAL["black"], thickness=1, jitter=0.0)
    c.line(212, 110, 207, 120, PAL["black"], thickness=1, jitter=0.0)
    c.line(212, 110, 222, 106, PAL["black"], thickness=1, jitter=0.0)
    # Frazzled twitchy eyebrows above frames
    c.curve([(200, 96), (214, 91), (226, 97)], PAL["black"], thickness=1, seed=227)
    c.curve([(238, 96), (251, 89), (263, 95)], PAL["black"], thickness=1, seed=228)

    # Expressive Mutant Mouth + Hooked Grey Cockatoo Upper Beak-Nose Bridge
    _draw_mouth_viseme(c, cx, 155, viseme if speaking else "closed", w_scale=0.95, seed=230)
    beak_pts = [(222, 118), (242, 118), (245, 135), (233, 147), (221, 135)]
    c.poly_filled(beak_pts, PAL["zappa_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=231)
    cv2.circle(c.canvas, (228, 126), 1, PAL["black"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (236, 126), 1, PAL["black"], thickness=-1, lineType=8)


def draw_chook(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    3. CHOOK (`cx=392`, `x=320..462`): Burly square-jawed ex-footy brickie with cauliflower ears,
       military flat-top buzzcut & green-and-gold horizontal hoops footy jersey.
    """
    cx = 392
    # Massive Barrel-Chested Footy Jersey Torso (`y=194..318`)
    jersey_pts = [
        (320, 318), (324, 232), (340, 200), (366, 190),
        (418, 190), (444, 200), (460, 232), (462, 318),
    ]
    c.poly_filled(jersey_pts, PAL["jersey_green"], PAL["black"], thickness=1, smooth_curve=True, seed=301)
    # Aussie Gold Horizontal Hoops across chest & sleeves (`flat_bucket` friendly wide stripes!)
    c.poly_filled([(325, 224), (459, 224), (460, 246), (324, 246)], PAL["jersey_gold"], PAL["black"], thickness=1, jitter=0.2, seed=302)
    c.poly_filled([(322, 272), (461, 272), (462, 294), (321, 294)], PAL["jersey_gold"], PAL["black"], thickness=1, jitter=0.2, seed=303)
    # Sleeve seam lines
    c.line(344, 208, 338, 316, PAL["black"], thickness=1, jitter=0.25, seed=304)
    c.line(440, 208, 446, 316, PAL["black"], thickness=1, jitter=0.25, seed=305)
    # Thick bull neck & white V-neck footy collar
    c.poly_filled([(368, 172), (416, 172), (422, 202), (392, 216), (362, 202)], PAL["chook_skin"], PAL["black"], thickness=1, seed=306)
    c.poly_filled([(358, 190), (370, 188), (392, 218), (414, 188), (426, 190), (392, 228)], PAL["collar_white"], PAL["black"], thickness=1, seed=307)

    # Lumpy Swollen Cauliflower Ears (`x=335..352` & `x=432..449`)
    c.jaggies_blob(345, 118, 9, 14, PAL["chook_ear"], PAL["black"], thickness=1, num_pts=14, jaggedness=1.3, seed=310)
    c.curve([(342, 112), (347, 118), (341, 124)], PAL["black"], thickness=1, seed=311)
    c.jaggies_blob(439, 118, 9, 14, PAL["chook_ear"], PAL["black"], thickness=1, num_pts=14, jaggedness=1.3, seed=312)
    c.curve([(442, 112), (437, 118), (443, 124)], PAL["black"], thickness=1, seed=313)

    # Giant Square Slab Jaw Head (`x=348..436, y=68..182`)
    jaw_drop = 3 if (speaking and viseme in ("ah_open", "oh_round")) else (1 if speaking and viseme != "closed" else 0)
    head_pts = [
        (350, 74), (434, 74), (436, 134),
        (432, 168 + jaw_drop), (412, 180 + jaw_drop),
        (372, 180 + jaw_drop), (352, 168 + jaw_drop), (348, 134),
    ]
    c.poly_filled(head_pts, PAL["chook_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=314)

    # Flat-Top Buzzcut (`y=56..78`)
    buzz_pts = [(348, 78), (346, 58), (368, 56), (416, 56), (438, 58), (436, 78), (392, 75)]
    c.poly_filled(buzz_pts, PAL["chook_buzz"], PAL["black"], thickness=1, jitter=0.25, seed=315)
    for hx in range(354, 432, 9):
        c.line(hx, 57, hx, 63, PAL["black"], thickness=1, jitter=0.0, seed=320 + hx)

    # Heavy Caveman Brow, Half-Lidded Deadpan Footy Eyes & Taped Broken Nose
    _draw_eye(c, 373, 108, 7, 6, blink, gaze_dx, seed=330, squint_top=True)
    _draw_eye(c, 411, 108, 7, 6, blink, gaze_dx, seed=331, squint_top=True)
    c.curve([(358, 97), (375, 99), (386, 101)], PAL["black"], thickness=1, seed=332)
    c.curve([(398, 101), (409, 99), (426, 97)], PAL["black"], thickness=1, seed=333)
    # Crooked broken footy nose + white strapping tape across bridge
    c.curve([(390, 106), (386, 118), (396, 129), (388, 134)], PAL["black"], thickness=1, seed=334)
    c.rect_filled(383, 113, 399, 119, PAL["collar_white"], PAL["black"], thickness=1, seed=335)

    # Mouth + Square Cleft Chin + Sparse Brickie Stubble Ticks
    _draw_mouth_viseme(c, cx, 150, viseme if speaking else "closed", w_scale=1.05, seed=340)
    c.curve([(390, 169 + jaw_drop), (392, 176 + jaw_drop), (395, 169 + jaw_drop)], PAL["black"], thickness=1, seed=341)
    for sx, sy in [(360, 164), (366, 171), (418, 171), (424, 164)]:
        cv2.circle(c.canvas, (sx, sy + jaw_drop), 1, PAL["black"], thickness=-1, lineType=8)


def draw_tazza(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    4. TAZZA (`cx=544`, `x=478..614`): Compact scruffy black Tasmanian devil critter with
       jagged white chest slash, prominent underbite fang, red beanie & Victa pull-cord grip.
    """
    cx = 544
    # Stocky Scruffy Black-Slate Tasmanian Devil Neck, Shoulders & Torso (`y=174..318`)
    c.poly_filled([(518, 172), (570, 172), (578, 204), (510, 204)], PAL["tazza_fur"], PAL["black"], thickness=1, seed=400)
    body_pts = [
        (480, 318), (484, 244), (496, 202), (518, 184),
        (570, 184), (592, 202), (606, 244), (610, 318),
    ]
    c.shaggy_poly_filled(body_pts, PAL["tazza_fur"], PAL["black"], tuft_amp=4.0, tuft_step_px=9, thickness=1, seed=401)

    # Iconic Jagged White Tasmanian Devil Chest Slash (`y=214..262`)
    slash_pts = [
        (506, 220), (526, 232), (544, 226), (562, 232), (582, 218),
        (574, 242), (554, 248), (544, 258), (532, 248), (514, 242),
    ]
    c.poly_filled(slash_pts, PAL["tazza_slash"], PAL["black"], thickness=1, jitter=0.35, seed=402)

    # Furry Devil Paw raised at `y=268..316` gripping the Victa Lawnmower Pull-Cord T-Handle!
    cord_tug = -3 if (speaking and viseme in ("ah_open", "ee_wide")) else 0
    c.line(482, 294, 514, 276 + cord_tug, PAL["white"], thickness=1, jitter=0.2, seed=403)
    c.line(482, 295, 514, 277 + cord_tug, PAL["black"], thickness=1, jitter=0.2, seed=404)
    c.rect_filled(502, 266 + cord_tug, 530, 274 + cord_tug, PAL["handle_red"], PAL["black"], thickness=1, seed=405)
    c.jaggies_blob(516, 282 + cord_tug, 12, 9, PAL["tazza_fur"], PAL["black"], thickness=1, num_pts=12, jaggedness=1.2, seed=406)

    # Pinkish Devil Ears peeking beside Red Beanie (`y=84..112`)
    c.poly_filled([(494, 112), (488, 86), (510, 94)], PAL["tazza_fur"], PAL["black"], thickness=1, seed=410)
    c.poly_filled([(496, 108), (493, 92), (506, 97)], PAL["tazza_ear_in"], PAL["black"], thickness=1, seed=411)
    c.poly_filled([(578, 94), (600, 86), (594, 112)], PAL["tazza_fur"], PAL["black"], thickness=1, seed=412)
    c.poly_filled([(582, 97), (595, 92), (592, 108)], PAL["tazza_ear_in"], PAL["black"], thickness=1, seed=413)

    # Wide Scruffy Devil Head (`x=492..596, y=92..188`)
    jaw_drop = 4 if (speaking and viseme in ("ah_open", "oh_round")) else (1 if speaking and viseme != "closed" else 0)
    head_pts = [
        (502, 96), (586, 96), (598, 134),
        (590, 172 + jaw_drop), (544, 186 + jaw_drop),
        (498, 172 + jaw_drop), (490, 134),
    ]
    c.shaggy_poly_filled(head_pts, PAL["tazza_fur"], PAL["black"], tuft_amp=3.8, tuft_step_px=8, thickness=1, seed=414)

    # Crooked Knitted Red Beanie (`y=68..106`)
    c.poly_filled([(502, 98), (508, 74), (546, 68), (582, 76), (588, 98)], PAL["beanie_red"], PAL["black"], thickness=1, smooth_curve=True, seed=415)
    c.jaggies_blob(548, 67, 7, 6, PAL["beanie_red"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.9, seed=416)
    c.rect_filled(499, 92, 589, 105, PAL["beanie_rib"], PAL["black"], thickness=1, seed=417)
    for rx in range(507, 585, 9):
        c.line(rx, 93, rx, 104, PAL["black"], thickness=1, jitter=0.0, seed=420 + rx)

    # Muzzle Patch, Wild Devil Eyes, Broad Snout & Jagged Underbite Fang
    c.poly_filled([(516, 134), (572, 134), (576, 174 + jaw_drop), (544, 181 + jaw_drop), (512, 174 + jaw_drop)], PAL["tazza_muzzle"], PAL["black"], thickness=1, smooth_curve=True, seed=430)
    _draw_eye(c, 524, 120, 7, 7, blink, gaze_dx, seed=431)
    _draw_eye(c, 565, 119, 8, 7, blink, gaze_dx, seed=432)
    # Scowling V-brows
    c.line(512, 108, 534, 114, PAL["black"], thickness=1, jitter=0.2, seed=433)
    c.line(576, 108, 554, 114, PAL["black"], thickness=1, jitter=0.2, seed=434)

    # Wide Pink-Dark Devil Nose Pad + Whisker Ticks
    c.poly_filled([(533, 130), (555, 130), (551, 143), (537, 143)], PAL["tazza_nose"], PAL["black"], thickness=1, smooth_curve=True, seed=435)
    cv2.circle(c.canvas, (540, 137), 2, PAL["black"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (548, 137), 2, PAL["black"], thickness=-1, lineType=8)
    c.line(494, 144, 512, 147, PAL["black"], thickness=1, jitter=0.2, seed=436)
    c.line(594, 144, 576, 147, PAL["black"], thickness=1, jitter=0.2, seed=437)

    # Critter Mouth with signature Jagged Underbite Fang!
    _draw_mouth_viseme(c, cx, 158, viseme if speaking else "closed", w_scale=1.10, fang_underbite=True, seed=440)


def draw_nameplates(c: MSPaintCanvas, active_turn_idx: int) -> None:
    """
    Draws the 4 framed nameplate plaques (`y=321..352`) under `X_CENTERS = [86, 232, 392, 544]`,
    highlighting the active speaker's plaque border in amber/yellow `(42, 202, 244)` BGR.
    """
    for idx, spec in enumerate(CAST_SPECS):
        cx = spec["cx"]
        name = spec["name"]
        x1, y1, x2, y2 = cx - 58, 322, cx + 58, 351
        if idx == active_turn_idx:
            # Crisp 3px flat amber border enclosed in 1px black pencil outlines
            c.rect_filled(x1 - 3, y1 - 2, x2 + 3, y2 + 2, PAL["amber_hi"], PAL["black"], thickness=1, seed=500 + idx)
            c.rect_filled(x1 + 1, y1 + 2, x2 - 1, y2 - 2, PAL["plaque_bg"], PAL["black"], thickness=1, seed=510 + idx)
        else:
            c.rect_filled(x1, y1, x2, y2, PAL["plaque_bevel"], PAL["black"], thickness=1, seed=520 + idx)
            c.rect_filled(x1 + 2, y1 + 2, x2 - 2, y2 - 2, PAL["plaque_bg"], PAL["black"], thickness=1, seed=530 + idx)

        tw = text_pixel_width(name, char_w=6, spacing=2)
        hand_text_ext(c, name, cx - tw // 2, 331, char_w=6, char_h=11, spacing=2, bgr=PAL["black"], seed=540 + idx)


def render_character_frame(
    bg_plate: np.ndarray,
    frame_idx: int,
    active_turn_idx: int,
    speaking_char_id: str | None,
    viseme: str,
) -> np.ndarray:
    """Renders a single native 640x360 frame starting from an exact copy of `bg_plate` (`0` drift)."""
    c = MSPaintCanvas(WIDTH, HEIGHT)
    c.canvas[:, :] = bg_plate

    draw_fns = [draw_brucey, draw_zappa, draw_chook, draw_tazza]
    active_cx = X_CENTERS[active_turn_idx]

    for idx, (spec, fn) in enumerate(zip(CAST_SPECS, draw_fns)):
        is_speaking = speaking_char_id == spec["id"]
        # Staggered 3-frame blink every ~105 frames when idle (or single mid-turn blink)
        blink = ((frame_idx + idx * 29) % 105) in (0, 1, 2) and not (is_speaking and viseme in ("ah_open", "ee_wide"))
        if is_speaking:
            gaze_dx = 0
        else:
            diff_x = active_cx - spec["cx"]
            gaze_dx = 2 if diff_x > 40 else (-2 if diff_x < -40 else 0)

        fn(c, viseme if is_speaking else "closed", blink, gaze_dx, is_speaking)

    draw_nameplates(c, active_turn_idx)
    return c.canvas


def _synthesize_klatt_character_line(spec: Dict, target_dur_sec: float = 1.84) -> np.ndarray:
    """
    Synthesizes an expressive, phoneme-accurate Aussie character voice at 48kHz mono using
    cascade/parallel Klatt vowel-consonant formants, Rosenberg glottal pulses, nasal resonance,
    and character-specific pitch/gravel saturation.
    """
    sr = SAMPLE_RATE
    rng = np.random.default_rng(seed=abs(hash(spec["id"] + spec["line"])) % (2**31 - 1))
    phonemes: List[Tuple[str, float, float]] = spec["phonemes"]
    raw_total = sum(p[1] for p in phonemes)
    scale_t = target_dur_sec / max(0.2, raw_total)

    chunks: List[np.ndarray] = []
    phase = 0.0
    f0_base = float(spec["f0_hz"])
    f_scale = float(spec["formant_scale"])
    jitter_amt = float(spec["jitter_amt"])
    nasal = float(spec["nasal"])

    for p_idx, (ph, rel_d, p_mult) in enumerate(phonemes):
        dur = max(0.032, rel_d * scale_t)
        n = int(round(dur * sr))
        t = np.arange(n, dtype=np.float32) / float(sr)
        f1, f2, f3, v_gain, n_gain, n_freq = FORMANT_TABLE[ph]

        # Pitch contour with subtle human micro-vibrato & character jitter
        vib = 1.0 + 0.014 * np.sin(2.0 * np.pi * 5.4 * t + p_idx)
        jit = 1.0 + jitter_amt * np.sin(2.0 * np.pi * 23.0 * t + p_idx * 1.7)
        f0_t = f0_base * p_mult * vib * jit
        inst_phase = phase + 2.0 * np.pi * np.cumsum(f0_t) / float(sr)
        phase = float(inst_phase[-1] % (2.0 * np.pi))

        # Rich glottal harmonic pulse train (harmonics 1..14 with natural -12dB/oct spectral tilt)
        glottal = np.zeros(n, dtype=np.float32)
        if v_gain > 0.0:
            max_h = min(18, int((sr * 0.42) // max(60.0, f0_base)))
            for h in range(1, max_h + 1):
                amp = 1.0 / (h ** 1.12)
                glottal += amp * np.sin(h * inst_phase)
            # Sub-octave chest rumble for Brucey / Tazza
            if spec["gravel"] > 1.8:
                glottal += 0.32 * np.sin(0.5 * inst_phase)

        # Pass glottal source through 3 parallel vocal-tract formant resonators (F1, F2, F3)
        voiced_out = np.zeros(n, dtype=np.float32)
        if v_gain > 0.0:
            for f_hz, bw_hz, fg in [
                (f1 * f_scale, 95.0, 1.00),
                (f2 * f_scale, 130.0, 0.72),
                (f3 * f_scale, 190.0, 0.36),
            ]:
                fc = float(np.clip(f_hz, 160.0, sr * 0.44))
                q = max(2.0, fc / bw_hz)
                b, a = signal.iirpeak(fc / (sr * 0.5), q)
                voiced_out += fg * signal.lfilter(b, a, glottal).astype(np.float32)

            if nasal > 0.2:
                b_n, a_n = signal.iirpeak(min(0.42, (1650.0 * f_scale) / (sr * 0.5)), 5.5)
                voiced_out += nasal * 0.55 * signal.lfilter(b_n, a_n, glottal).astype(np.float32)

        # Unvoiced consonant / sibilant / plosive burst source
        noise_out = np.zeros(n, dtype=np.float32)
        if n_gain > 0.0:
            wn = rng.normal(0.0, 0.55, size=n).astype(np.float32)
            fc_n = float(np.clip(n_freq * f_scale, 500.0, sr * 0.45))
            b_f, a_f = signal.iirpeak(fc_n / (sr * 0.5), 2.8)
            noise_out = signal.lfilter(b_f, a_f, wn).astype(np.float32)
            if ph in ("P", "T", "K", "B", "D", "G"):
                # Crisp plosive stop gap + release burst
                burst_env = np.ones(n, dtype=np.float32) * 0.08
                rel_i = min(n - 1, int(n * 0.35))
                decay_t = np.arange(n - rel_i, dtype=np.float32) / float(sr)
                burst_env[rel_i:] = np.exp(-decay_t * 36.0)
                noise_out *= burst_env * 2.2

        # Smooth syllable/phoneme articulation envelope (prevents clicks & gives crisp syllable peaks)
        env = np.ones(n, dtype=np.float32)
        fade = min(n // 3, int(0.014 * sr))
        if fade > 2:
            ramp = 0.5 - 0.5 * np.cos(np.linspace(0.0, math.pi, fade, dtype=np.float32))
            env[:fade] *= ramp
            env[-fade:] *= ramp[::-1]
        if ph in ("P", "T", "K"):
            env *= 0.65

        seg = (v_gain * voiced_out + n_gain * noise_out) * env
        chunks.append(seg.astype(np.float32))

        # Tiny inter-word articulation dip on selected word boundaries for authentic lip-sync stepping
        if p_idx in (5, 6, 16, 20):
            chunks.append(np.zeros(int(0.022 * sr), dtype=np.float32))

    raw = np.concatenate(chunks)
    peak = float(np.max(np.abs(raw))) if raw.size else 1.0
    if peak > 1e-6:
        raw = raw / peak * 0.78

    # Character gravel saturation + bedroom mic bandpass filter
    gravel = float(spec["gravel"])
    if gravel > 1.05:
        raw = (np.tanh(raw * gravel) / math.tanh(gravel)).astype(np.float32)

    sos_hp = signal.butter(2, 95.0 / (sr * 0.5), btype="highpass", output="sos")
    sos_lp = signal.butter(2, 4600.0 / (sr * 0.5), btype="lowpass", output="sos")
    shaped = signal.sosfilt(sos_lp, signal.sosfilt(sos_hp, raw)).astype(np.float32)
    peak2 = float(np.max(np.abs(shaped))) if shaped.size else 1.0
    if peak2 > 1e-6:
        shaped = shaped / peak2 * 0.82
    return shaped


def synthesize_character_voice(spec: Dict, work_dir: Path) -> np.ndarray:
    """
    Attempts macOS `/usr/bin/say` first; verifies non-empty audio (`>0.5s` & `rms > 0.008`),
    and falls back cleanly to our multi-formant Aussie character voice synthesizer in sandbox.
    """
    aiff_path = work_dir / f"tmp_{spec['id']}.aiff"
    wav_path = work_dir / f"tmp_{spec['id']}.wav"
    try:
        subprocess.run(
            ["/usr/bin/say", "-v", spec["say_voice"], "-o", str(aiff_path), spec["line"]],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if aiff_path.exists() and aiff_path.stat().st_size > 16384:
            pitch_semi = -3.5 if spec["id"] == "brucey" else (3.2 if spec["id"] == "zappa" else (-1.8 if spec["id"] == "chook" else 0.8))
            pr = 2.0 ** (pitch_semi / 12.0)
            new_sr = int(round(SAMPLE_RATE * pr))
            tempo = max(0.65, min(1.65, 1.08 / pr))
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(aiff_path),
                    "-af", f"asetrate={new_sr},aresample={SAMPLE_RATE},atempo={tempo:.4f},highpass=f=95,lowpass=f=4500",
                    "-ac", "1", "-ar", str(SAMPLE_RATE),
                    str(wav_path),
                ],
                check=True,
            )
            arr = BLSAudioDirector._read_wav_mono_float(wav_path)
            aiff_path.unlink(missing_ok=True)
            wav_path.unlink(missing_ok=True)
            rms = float(np.sqrt(np.mean(arr ** 2))) if arr.size else 0.0
            if arr.size > int(SAMPLE_RATE * 0.55) and rms > 0.008:
                max_len = int(SAMPLE_RATE * 1.92)
                if arr.size > max_len:
                    arr = arr[:max_len]
                gravel = float(spec["gravel"])
                if gravel > 1.1:
                    arr = (np.tanh(arr * gravel) / math.tanh(gravel)).astype(np.float32)
                return arr
    except Exception:
        pass
    finally:
        aiff_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)

    return _synthesize_klatt_character_line(spec, target_dur_sec=1.85)


def build_segment_audio_and_visemes(out_dir: Path) -> Tuple[Path, List[Dict], Dict]:
    """
    Builds exact 10.000s (`480,000` samples @ 48kHz stereo) mastered WAV (`-14.0 LUFS`, `<= -1.5 dBTP`)
    mixing the 4 character turns (`0..2.5s`, `2.5..5.0s`, `5.0..7.5s`, `7.5..10.0s`) over continuous
    `4.2–6.8kHz` Aussie bush cicadas + Karplus-Strong fingerpicked acoustic guitar + shed foley,
    and returns the 300-frame stepped (`2s`/`3s`) 6-viseme lip-sync schedule.
    """
    n_total = int(DURATION_SEC * SAMPLE_RATE)
    voice_track = np.zeros(n_total, dtype=np.float32)
    foley_track = np.zeros(n_total, dtype=np.float32)
    frame_speaker: List[str | None] = [None] * TOTAL_FRAMES

    turn_Diagnostics = []
    for idx, spec in enumerate(CAST_SPECS):
        turn_s0 = int(round(spec["start_sec"] * SAMPLE_RATE))
        line_offset = int(round(0.06 * SAMPLE_RATE))
        line_audio = synthesize_character_voice(spec, out_dir)
        max_line_samples = int(round(1.88 * SAMPLE_RATE))
        if line_audio.size > max_line_samples:
            line_audio = line_audio[:max_line_samples]

        s_start = turn_s0 + line_offset
        s_end = min(n_total, s_start + line_audio.size)
        voice_track[s_start:s_end] += line_audio[: s_end - s_start]

        f_start = int(round(s_start / (SAMPLE_RATE / FPS)))
        f_end = min(idx * 75 + 74, int(round(s_end / (SAMPLE_RATE / FPS))))
        for f in range(f_start, f_end):
            frame_speaker[f] = spec["id"]

        turn_Diagnostics.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "turn_window_sec": [spec["start_sec"], spec["end_sec"]],
                "speech_window_sec": [round(s_start / SAMPLE_RATE, 3), round(s_end / SAMPLE_RATE, 3)],
                "line": spec["line"],
            }
        )

    # Subtle Aussie Shed Foley (`lighter_flick` welder spark, `sniff`, `stubbie_crack`, mower cord `thud`)
    for cue, sec_pos, gain in [
        ("lighter_flick", 0.01, 0.32),
        ("sniff", 2.22, 0.36),
        ("stubbie_crack", 4.66, 0.38),
        ("thud", 9.48, 0.42),
    ]:
        sfx = BLSAudioDirector.synthesize_sfx(cue)
        p0 = int(round(sec_pos * SAMPLE_RATE))
        p1 = min(n_total, p0 + sfx.size)
        foley_track[p0:p1] += sfx[: p1 - p0] * gain

    # Continuous Karplus-Strong acoustic guitar + 4.2–6.8kHz Aussie bush cicada bed
    bed_l, bed_r = BLSAudioDirector.compose_ambient_and_guitar_bed("verandah_acoustic", DURATION_SEC)
    t = np.arange(n_total, dtype=np.float32) / float(SAMPLE_RATE)
    rng = np.random.default_rng(seed=3033)
    cicada_hi = (
        np.sin(2.0 * np.pi * 4850.0 * t) * rng.normal(0.0, 0.014, size=n_total).astype(np.float32)
        + np.sin(2.0 * np.pi * 6150.0 * t) * rng.normal(0.0, 0.010, size=n_total).astype(np.float32)
    ) * (0.55 + 0.45 * np.sin(2.0 * np.pi * 16.5 * t))

    # Sidechain duck music/cicadas slightly under dialogue so every line cuts through clearly
    duck = np.where(np.abs(voice_track) > 0.015, 0.65, 1.0).astype(np.float32)
    duck_smooth = np.convolve(duck, np.ones(960, dtype=np.float32) / 960.0, mode="same")

    # Stereo pan characters gently across the lineup (`left -> center-left -> center-right -> right`)
    pan_l = np.ones(n_total, dtype=np.float32) * 0.72
    pan_r = np.ones(n_total, dtype=np.float32) * 0.72
    for idx, (pl, pr) in enumerate([(0.84, 0.56), (0.76, 0.66), (0.66, 0.76), (0.56, 0.84)]):
        a0, a1 = idx * (n_total // 4), (idx + 1) * (n_total // 4)
        pan_l[a0:a1] = pl
        pan_r[a0:a1] = pr

    mix_l = voice_track * pan_l * 0.92 + foley_track * 0.55 + (bed_l[:n_total] * 0.40 + cicada_hi * 0.55) * duck_smooth
    mix_r = voice_track * pan_r * 0.92 + foley_track * 0.55 + (bed_r[:n_total] * 0.40 + np.roll(cicada_hi, 150) * 0.55) * duck_smooth

    raw_wav = out_dir / "seg3_raw.wav"
    norm_wav = out_dir / "seg3_norm_tmp.wav"
    master_wav = out_dir / "seg3_master_48k.wav"
    BLSAudioDirector._write_stereo_wav(raw_wav, mix_l, mix_r, SAMPLE_RATE)

    # Two-step exact loudness mastering to -14.0 LUFS / <= -1.5 dBTP at exact 10.000s (480,000 samples)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(raw_wav),
            "-af", "loudnorm=I=-14.0:TP=-1.8:LRA=9:linear=true,aresample=48000,apad=whole_dur=10.0,atrim=0:10.0",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
            str(norm_wav),
        ],
        check=True,
    )
    # Verify exact LUFS via ebur128 and apply exact trim gain if needed so integrated LUFS is dead-on -14.0
    probe_ebur = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats", "-i", str(norm_wav),
            "-af", "ebur128=peak=true", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    measured_i = -14.0
    for line in reversed(probe_ebur.stderr.splitlines()):
        if "I:" in line and "LUFS" in line:
            try:
                measured_i = float(line.split("I:")[1].split("LUFS")[0].strip())
                break
            except ValueError:
                pass

    delta_db = float(np.clip(-14.0 - measured_i, -6.0, 6.0))
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(norm_wav),
            "-af", f"volume={delta_db:.3f}dB,alimiter=limit=0.81:level=false,apad=whole_dur=10.0,atrim=0:10.0",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
            str(master_wav),
        ],
        check=True,
    )
    raw_wav.unlink(missing_ok=True)
    norm_wav.unlink(missing_ok=True)

    # Final ebur128 measurement on master_wav
    final_ebur = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(master_wav), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    final_lufs = -14.0
    final_tp = -2.0
    for line in reversed(final_ebur.stderr.splitlines()):
        if "I:" in line and "LUFS" in line and final_lufs == -14.0:
            try:
                final_lufs = float(line.split("I:")[1].split("LUFS")[0].strip())
            except ValueError:
                pass
        if "Peak:" in line and "dBFS" in line:
            try:
                final_tp = float(line.split("Peak:")[1].split("dBFS")[0].strip())
            except ValueError:
                pass

    # Build 300-frame stepped 6-viseme schedule (`hold each viseme 2–3 frames`)
    samples_per_frame = SAMPLE_RATE // FPS
    timeline: List[Dict] = []
    held_viseme = "closed"
    hold_remaining = 0

    for f_idx in range(TOTAL_FRAMES):
        turn_idx = min(3, f_idx // 75)
        spk = frame_speaker[f_idx]
        s0 = f_idx * samples_per_frame
        s1 = min(n_total, (f_idx + 1) * samples_per_frame)

        if spk is None:
            held_viseme = "closed"
            hold_remaining = 0
        else:
            if hold_remaining <= 0:
                sl = voice_track[s0:s1]
                rms = float(np.sqrt(np.mean(sl ** 2))) if sl.size else 0.0
                zcr = float(np.mean(np.abs(np.diff(np.sign(sl)))) * 0.5) if sl.size > 2 else 0.0
                if rms < 0.045:
                    held_viseme = "closed"
                elif rms < 0.13:
                    held_viseme = "consonant_teeth" if zcr > 0.11 else "half"
                elif rms < 0.27:
                    if zcr > 0.082:
                        held_viseme = "ee_wide"
                    elif zcr < 0.052:
                        held_viseme = "oh_round"
                    else:
                        held_viseme = "half"
                else:
                    held_viseme = "ah_open" if zcr < 0.088 else "ee_wide"
                # Alternate holding 2 frames and 3 frames (`on 2s and 3s`)
                hold_remaining = 2 if ((f_idx // 2) % 3 != 0) else 3
            hold_remaining -= 1

        timeline.append(
            {
                "frame_idx": f_idx,
                "active_turn_idx": turn_idx,
                "speaking_char_id": spk,
                "viseme": held_viseme,
            }
        )

    audio_stats = {
        "sample_rate": SAMPLE_RATE,
        "channels": 2,
        "duration_sec": DURATION_SEC,
        "integrated_lufs": round(final_lufs, 2),
        "true_peak_dbtp": round(final_tp, 2),
        "turns": turn_Diagnostics,
    }
    return master_wav, timeline, audio_stats


def compute_forensic_metrics(native_img: np.ndarray, closed_img: np.ndarray, bg_plate: np.ndarray) -> Dict:
    """Computes Jarrad Wright MS Paint forensic gates on native 640x360 and 3x 1920x1080 frames."""
    gray = cv2.cvtColor(native_img, cv2.COLOR_BGR2GRAY)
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

    bg_gray = cv2.cvtColor(bg_plate, cv2.COLOR_BGR2GRAY)
    bg_msq = cv2.blur(bg_gray.astype(np.float32) ** 2, (3, 3))
    bg_sqm = cv2.blur(bg_gray.astype(np.float32), (3, 3)) ** 2
    bg_flat_pct = float((np.sqrt(np.maximum(0.0, bg_msq - bg_sqm)) < 3.5).mean() * 100.0)

    # Verify 0 drift on background header/ceiling/window band (`y=0..40, x=0..640`)
    bg_drift_px = int((np.abs(native_img[:40, :].astype(int) - closed_img[:40, :].astype(int)).max(axis=2) > 0).sum())
    mouth_diff_px = int((np.abs(native_img.astype(int) - closed_img.astype(int)).max(axis=2) > 5).sum())

    # Exact 3x3 nearest-neighbor block check
    up = cv2.resize(native_img, (OUT_W, OUT_H), interpolation=cv2.INTER_NEAREST)
    reshaped = up.reshape(HEIGHT, 3, WIDTH, 3, 3)
    nn_block_max_diff = int(np.max(reshaped.max(axis=(1, 3)) - reshaped.min(axis=(1, 3))))

    return {
        "native_resolution": [WIDTH, HEIGHT],
        "output_resolution": [OUT_W, OUT_H],
        "bg_flat_bucket_pct": round(bg_flat_pct, 2),
        "flat_bucket_pct": round(flat_pct, 2),
        "black_line_pct": round(black_pct, 2),
        "stroke_1px_pencil_pct": round(stroke_1px_pct, 2),
        "background_drift_pixels": bg_drift_px,
        "viseme_mouth_diff_pixels": mouth_diff_px,
        "nearest_neighbor_3x3_max_diff": nn_block_max_diff,
    }


def render_segment_3() -> Dict:
    out_dir = Path("/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg3")
    out_dir.mkdir(parents=True, exist_ok=True)

    mp4_path = out_dir / "seg3_10s.mp4"
    png_path = out_dir / "seg3_native_640x360.png"
    manifest_path = out_dir / "seg3_manifest.json"

    bg_plate = build_shed_background_plate()
    master_wav, timeline, audio_stats = build_segment_audio_and_visemes(out_dir)

    # Stream 300 exact 1920x1080 frames (`cv2.INTER_NEAREST` from 640x360) directly into ffmpeg H.264 + 48kHz AAC
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{OUT_W}x{OUT_H}", "-r", str(FPS),
        "-i", "pipe:0",
        "-i", str(master_wav),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-crf", "16", "-preset", "fast",
        "-pix_fmt", "yuv420p", "-r", str(FPS), "-frames:v", str(TOTAL_FRAMES),
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-shortest",
        str(mp4_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None

    diag_native: np.ndarray | None = None
    diag_frame_idx = -1
    viseme_counts: Dict[str, int] = {}

    for item in timeline:
        f_idx = item["frame_idx"]
        v = item["viseme"]
        viseme_counts[v] = viseme_counts.get(v, 0) + 1
        native = render_character_frame(
            bg_plate=bg_plate,
            frame_idx=f_idx,
            active_turn_idx=item["active_turn_idx"],
            speaking_char_id=item["speaking_char_id"],
            viseme=v,
        )
        # Capture diagnostic PNG when ZAPPA or BRUCEY hits `ah_open` (wide open mouth viseme)
        if diag_native is None and f_idx >= 85 and v == "ah_open":
            diag_native = native.copy()
            diag_frame_idx = f_idx
        elif diag_native is None and v == "ah_open":
            diag_native = native.copy()
            diag_frame_idx = f_idx

        up_1080 = cv2.resize(native, (OUT_W, OUT_H), interpolation=cv2.INTER_NEAREST)
        proc.stdin.write(up_1080.tobytes())

    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed with exit code {rc}")

    if diag_native is None:
        diag_frame_idx = 90
        diag_native = render_character_frame(bg_plate, 90, 1, "zappa", "ah_open")

    cv2.imwrite(str(png_path), diag_native)
    closed_ref = render_character_frame(
        bg_plate,
        diag_frame_idx,
        timeline[diag_frame_idx]["active_turn_idx"],
        timeline[diag_frame_idx]["speaking_char_id"],
        "closed",
    )
    pixel_metrics = compute_forensic_metrics(diag_native, closed_ref, bg_plate)

    # Clean up intermediate WAV so output dir stays tidy (or keep if useful; keep only requested deliverables)
    master_wav.unlink(missing_ok=True)

    manifest = {
        "segment": 3,
        "segment_id": "seg3",
        "header": "CAST 3 - SHED INVENTORS",
        "setting": "Corrugated-Tin Backyard Shed with pegboard tools & glowing lawnmower core",
        "global_time_range_sec": [20.0, 30.0],
        "duration_sec": DURATION_SEC,
        "fps": FPS,
        "frames": TOTAL_FRAMES,
        "x_centers": X_CENTERS,
        "diagnostic_png_frame_idx": diag_frame_idx,
        "viseme_frame_counts": viseme_counts,
        "characters": [
            {
                "slot": i + 1,
                "id": s["id"],
                "name": s["name"],
                "x_center": s["cx"],
                "local_turn_sec": [s["start_sec"], s["end_sec"]],
                "global_turn_sec": [20.0 + s["start_sec"], 20.0 + s["end_sec"]],
                "line": s["line"],
            }
            for i, s in enumerate(CAST_SPECS)
        ],
        "audio_metrics": audio_stats,
        "pixel_metrics": pixel_metrics,
        "deliverables": {
            "mp4": str(mp4_path),
            "native_png": str(png_path),
            "manifest_json": str(manifest_path),
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    res = render_segment_3()
    print(
        json.dumps(
            {
                "status": "ok",
                "segment": res["segment_id"],
                "mp4": res["deliverables"]["mp4"],
                "png": res["deliverables"]["native_png"],
                "audio": {
                    "lufs": res["audio_metrics"]["integrated_lufs"],
                    "dbtp": res["audio_metrics"]["true_peak_dbtp"],
                },
                "pixel_metrics": res["pixel_metrics"],
            }
        )
    )
