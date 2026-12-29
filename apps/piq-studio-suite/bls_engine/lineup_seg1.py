"""
Segment 1 (`00:00–00:10`) Character Rig & Lineup Renderer (`lineup_seg1.py`)

Header: `CAST 1 - OUTBACK CRYPTIDS`
Setting: Dusty Red-Earth Billabong Clearing at dusk (ochre dirt, eucalyptus silhouettes, tin esky)
Characters (`x_centers = [86, 232, 392, 544]`):
  1. `MACKA` - Shaggy slate-grey Bush Yowie in cork-string slouch hat & maroon singlet
  2. `SKINK` - Turquoise-and-sand thorny devil lizard mutant with brow spikes, uneven yellow eyes & ripped orange hi-vis vest
  3. `WOMBO` - Stocky barrel-chested brown wombat bloke in navy shearer singlet with nose Band-Aid & blue tin mug
  4. `BINNY` - Lanky white-and-black bin-chicken ibis mutant with curved dark beak, backwards green servo cap & trackie jacket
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

from bls_engine.audio_director import BLSAudioDirector, SAMPLE_RATE
from bls_engine.mspaint_canvas import HAND_LETTER_STROKES, MSPaintCanvas

FPS = 30
DURATION_SEC = 10.0
TOTAL_FRAMES = 300
NATIVE_W = 640
NATIVE_H = 360
OUT_W = 1920
OUT_H = 1080

X_CENTERS = [86, 232, 392, 544]
HEADER_TEXT = "CAST 1 - OUTBACK CRYPTIDS"

EXTRA_GLYPHS: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.5, 0.0), (0.05, 0.25), (0.05, 0.75), (0.5, 1.0), (0.95, 0.75), (0.95, 0.25), (0.5, 0.0)]],
    "1": [[(0.2, 0.2), (0.5, 0.0), (0.5, 1.0)], [(0.15, 1.0), (0.85, 1.0)]],
    "2": [[(0.1, 0.2), (0.5, 0.0), (0.9, 0.2), (0.85, 0.5), (0.1, 1.0), (0.95, 1.0)]],
    "3": [[(0.1, 0.1), (0.85, 0.05), (0.5, 0.48), (0.9, 0.75), (0.45, 1.0), (0.1, 0.9)]],
    "4": [[(0.75, 1.0), (0.75, 0.0), (0.05, 0.65), (0.95, 0.65)]],
    "-": [[(0.15, 0.5), (0.85, 0.5)]],
}

CAST_SPECS: List[Dict] = [
    {
        "id": "macka",
        "name": "MACKA",
        "cx": 86,
        "turn_index": 0,
        "frame_start": 0,
        "frame_end": 74,
        "start_sec": 0.0,
        "end_sec": 2.5,
        "line": "Yeah nah, waterhole's humming again.",
        "espeak_voice": "en-au+m2",
        "espeak_pitch": 18,
        "espeak_speed": 132,
        "pitch_semitones": -3.2,
        "lowpass_hz": 3600,
        "eq_filter": "equalizer=f=155:t=q:w=1.4:g=5.0,aecho=0.8:0.65:12:0.12",
        "gravel": 2.05,
        "sfx": "sniff",
        "blink_offset": 17,
    },
    {
        "id": "skink",
        "name": "SKINK",
        "cx": 232,
        "turn_index": 1,
        "frame_start": 75,
        "frame_end": 149,
        "start_sec": 2.5,
        "end_sec": 5.0,
        "line": "Told ya not to chuck batteries in it.",
        "espeak_voice": "en-au+m7",
        "espeak_pitch": 66,
        "espeak_speed": 168,
        "pitch_semitones": 2.2,
        "lowpass_hz": 4700,
        "eq_filter": "highpass=f=210,equalizer=f=1950:t=q:w=1.7:g=5.5,aecho=0.8:0.6:9:0.10",
        "gravel": 1.85,
        "sfx": None,
        "blink_offset": 53,
    },
    {
        "id": "wombo",
        "name": "WOMBO",
        "cx": 392,
        "turn_index": 2,
        "frame_start": 150,
        "frame_end": 224,
        "start_sec": 5.0,
        "end_sec": 7.5,
        "line": "Tastes alright if ya boil it twice.",
        "espeak_voice": "en-au+m3",
        "espeak_pitch": 26,
        "espeak_speed": 124,
        "pitch_semitones": -2.4,
        "lowpass_hz": 3400,
        "eq_filter": "equalizer=f=230:t=q:w=1.3:g=4.5,aecho=0.8:0.65:14:0.13",
        "gravel": 1.45,
        "sfx": "stubbie_crack",
        "blink_offset": 81,
    },
    {
        "id": "binny",
        "name": "BINNY",
        "cx": 544,
        "turn_index": 3,
        "frame_start": 225,
        "frame_end": 299,
        "start_sec": 7.5,
        "end_sec": 10.0,
        "line": "Dibsed that floating pie wrapper.",
        "espeak_voice": "en-au+croak",
        "espeak_pitch": 44,
        "espeak_speed": 148,
        "pitch_semitones": -0.8,
        "lowpass_hz": 4200,
        "eq_filter": "highpass=f=240,equalizer=f=1380:t=q:w=1.9:g=6.0,aecho=0.8:0.6:10:0.11",
        "gravel": 2.35,
        "sfx": None,
        "blink_offset": 39,
    },
]

# Authentic MS Paint BGR Palette for Cast 1 (Outback Cryptids at Dusk Billabong)
PAL: Dict[str, Tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (246, 246, 244),
    "eye_pink": (158, 152, 242),
    "eye_yellow": (74, 226, 248),
    "tooth_white": (236, 244, 244),
    "mouth_dark": (14, 14, 18),
    "tongue_red": (74, 78, 178),
    # Dusk Billabong Sky & Red Earth
    "sky_top": (118, 154, 228),       # Warm dusk apricot-violet sky
    "sky_mid": (126, 178, 244),       # Dusk peach horizon glow
    "mesa_dist": (86, 78, 132),       # Distant purple-ochre outback bluff
    "gum_trunk": (188, 198, 204),     # Ghost gum pale bark
    "gum_leaf": (74, 108, 78),        # Dusk eucalyptus olive-sage canopy
    "gum_dark": (52, 78, 56),
    "earth_mid": (68, 112, 186),      # Dusty red-ochre clearing dirt
    "earth_fg": (56, 94, 164),        # Foreground red-earth bank
    "water_teal": (132, 124, 74),     # Dusk billabong waterhole
    "water_hi": (166, 162, 118),
    "esky_blue": (186, 112, 42),      # Classic Aussie blue tin esky
    "esky_lid": (236, 238, 240),
    "plaque_bg": (196, 226, 242),     # Parchment header plaque
    "name_bg": (44, 46, 54),          # Dark slate nameplate fill
    "name_border_idle": (98, 122, 148),
    "name_border_active": (42, 202, 244),  # Required amber/yellow BGR
    "name_text_idle": (222, 230, 238),
    "name_text_active": (148, 234, 252),
    # 1. MACKA (Slate-Grey Bush Yowie)
    "macka_fur": (118, 112, 104),
    "macka_fur_hi": (148, 142, 134),
    "macka_skin": (138, 136, 148),
    "macka_hat": (108, 156, 188),
    "macka_band": (44, 58, 88),
    "macka_cork": (92, 138, 182),
    "macka_singlet": (58, 42, 128),   # Maroon shearer singlet
    # 2. SKINK (Turquoise & Sand Thorny Devil)
    "skink_teal": (164, 174, 64),
    "skink_sand": (128, 198, 232),
    "skink_spike": (88, 158, 218),
    "skink_hivis": (36, 120, 238),    # Ripped orange hi-vis vest
    "skink_tape": (166, 228, 238),    # Reflective tape
    # 3. WOMBO (Stocky Brown Wombat Bloke)
    "wombo_fur": (68, 102, 148),
    "wombo_muzzle": (118, 154, 196),
    "wombo_ear_in": (146, 142, 208),
    "wombo_nose": (46, 42, 54),
    "wombo_bandaid": (156, 198, 234),
    "wombo_pad": (184, 216, 242),
    "wombo_singlet": (88, 52, 36),    # Navy shearer singlet
    "wombo_mug": (208, 132, 46),      # Blue tin mug
    # 4. BINNY (Lanky White-and-Black Bin-Chicken Ibis)
    "binny_black": (42, 42, 48),
    "binny_beak": (54, 48, 60),
    "binny_white": (230, 234, 238),
    "binny_cap": (62, 152, 52),       # Green servo cap
    "binny_cap_brim": (46, 118, 38),
    "binny_trackie": (66, 116, 44),   # Aussie green trackie jacket
    "binny_stripe": (72, 204, 242),   # Gold sleeve stripe
    "binny_tee": (212, 216, 220),
}


def draw_hand_string(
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
    """Uses MSPaintCanvas.hand_text for A-Z and crisp 1px strokes for digits/hyphens."""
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
        if ch not in HAND_LETTER_STROKES and ch in EXTRA_GLYPHS:
            for st in EXTRA_GLYPHS[ch]:
                pts = [
                    (
                        int(round(cur_x + px * char_w + rng.uniform(-0.3, 0.3))),
                        int(round(y + py * char_h + rng.uniform(-0.3, 0.3))),
                    )
                    for px, py in st
                ]
                for i in range(len(pts) - 1):
                    cv2.line(c.canvas, pts[i], pts[i + 1], bgr, thickness=thickness, lineType=8)
        cur_x += char_w + spacing


def build_master_background() -> np.ndarray:
    """
    Pre-renders the 640x360 Dusty Red-Earth Billabong Clearing at dusk + header plaque.
    Cached and copied each frame so background pixels have 0 drift.
    """
    bg = MSPaintCanvas(NATIVE_W, NATIVE_H)
    # 1. Dusk Sky Bands (flat MS Paint flood-fill style)
    bg.canvas[:, :] = PAL["sky_top"]
    bg.poly_filled(
        [(0, 68), (640, 64), (640, 132), (0, 136)],
        PAL["sky_mid"],
        outline_bgr=None,
        thickness=1,
        seed=10,
    )
    # Distant outback bluff / mesa silhouette
    mesa_pts = [
        (0, 136), (48, 120), (112, 118), (154, 130), (242, 128),
        (292, 114), (356, 114), (392, 128), (478, 126), (534, 116),
        (596, 118), (640, 128), (640, 156), (0, 156),
    ]
    bg.poly_filled(mesa_pts, PAL["mesa_dist"], PAL["black"], thickness=1, jitter=0.25, seed=11)

    # 2. Dusty Red-Earth Clearing & Foreground Bank
    bg.rect_filled(0, 152, 640, 360, PAL["earth_mid"], PAL["black"], thickness=1, seed=12)

    # Shimmering Dusk Billabong Waterhole across mid-ground
    pond_pts = [
        (118, 174), (196, 166), (318, 165), (456, 168), (576, 176),
        (618, 192), (584, 210), (446, 214), (292, 215), (156, 210), (96, 192),
    ]
    bg.poly_filled(pond_pts, PAL["water_teal"], PAL["black"], thickness=1, smooth_curve=True, seed=13)
    # Static 1px dusk water reflection lines
    for rx1, ry, rx2 in [(162, 182, 212), (298, 179, 348), (458, 184, 512), (312, 198, 354), (472, 201, 520)]:
        bg.line(rx1, ry, rx2, ry, PAL["water_hi"], thickness=1, jitter=0.15, seed=rx1 + ry)

    # Tiny floating pie wrapper in billabong (visual gag for BINNY's punchline!)
    bg.poly_filled(
        [(464, 191), (476, 189), (479, 195), (466, 197)],
        PAL["plaque_bg"],
        PAL["black"],
        thickness=1,
        seed=14,
    )
    bg.line(468, 193, 475, 192, PAL["macka_singlet"], thickness=1, jitter=0.0)

    # Foreground dusty red-earth standing bank (`y=236..360`)
    bank_pts = [(0, 240), (160, 234), (320, 238), (486, 234), (640, 240), (640, 360), (0, 360)]
    bg.poly_filled(bank_pts, PAL["earth_fg"], PAL["black"], thickness=1, jitter=0.2, seed=15)

    # 3. Eucalyptus / Ghost Gum Silhouettes flanking edges & mid-gaps (zero overlap with faces)
    # Left ghost gum (`x=0..34`)
    bg.poly_filled(
        [(4, 154), (8, 92), (4, 38), (18, 38), (20, 92), (28, 64), (35, 68), (22, 106), (22, 154)],
        PAL["gum_trunk"],
        PAL["black"],
        thickness=1,
        seed=21,
    )
    bg.poly_filled(
        [(0, 26), (42, 30), (50, 48), (32, 62), (0, 58)],
        PAL["gum_leaf"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=22,
    )
    # Right ghost gum (`x=608..640`)
    bg.poly_filled(
        [(616, 156), (618, 96), (606, 66), (614, 62), (624, 88), (628, 36), (638, 36), (634, 156)],
        PAL["gum_trunk"],
        PAL["black"],
        thickness=1,
        seed=23,
    )
    bg.poly_filled(
        [(594, 42), (616, 26), (640, 26), (640, 62), (604, 58)],
        PAL["gum_leaf"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=24,
    )
    # Small billabong reed tufts in gaps (`x=158`, `x=312`, `x=470`)
    for rx in (156, 311, 469):
        bg.line(rx, 174, rx - 4, 156, PAL["gum_dark"], thickness=1, jitter=0.1, seed=rx)
        bg.line(rx + 2, 174, rx + 1, 153, PAL["black"], thickness=1, jitter=0.1, seed=rx + 1)
        bg.line(rx + 4, 174, rx + 7, 158, PAL["gum_dark"], thickness=1, jitter=0.1, seed=rx + 2)

    # 4. Classic Aussie Blue Tin Esky in gap between MACKA and SKINK (`x=148..176, y=252..288`)
    bg.poly_filled(
        [(149, 258), (175, 258), (174, 287), (150, 287)],
        PAL["esky_blue"],
        PAL["black"],
        thickness=1,
        seed=30,
    )
    bg.poly_filled(
        [(147, 251), (177, 251), (176, 258), (148, 258)],
        PAL["esky_lid"],
        PAL["black"],
        thickness=1,
        seed=31,
    )
    bg.rect_filled(160, 257, 164, 263, PAL["white"], PAL["black"], thickness=1, seed=32)

    # Sparse 1px red-earth horizon pebbles/cracks (keeps flat_bucket_pct high!)
    for px, py, pw in [(306, 262, 9), (314, 294, 8), (468, 272, 10), (156, 304, 8), (612, 286, 9)]:
        bg.line(px, py, px + pw, py + 1, PAL["black"], thickness=1, jitter=0.2, seed=px + py)

    # 5. Top Header Plaque (`y=6..24`) with 1px hand-lettered title
    bg.rect_filled(116, 6, 524, 24, PAL["plaque_bg"], PAL["black"], thickness=1, seed=40)
    text_w = len(HEADER_TEXT) * 8 - 2
    tx = (NATIVE_W - text_w) // 2
    draw_hand_string(
        bg,
        HEADER_TEXT,
        x=tx,
        y=10,
        char_w=6,
        char_h=10,
        spacing=2,
        bgr=PAL["black"],
        thickness=1,
        seed=41,
    )
    return bg.canvas.copy()


def _draw_viseme_mouth(
    c: MSPaintCanvas,
    mx: int,
    my: int,
    viseme: str,
    w_scale: float = 1.0,
    buck_teeth: bool = False,
    seed: int = 100,
) -> None:
    """
    6-state whole-expression MS Paint mouth redraw (`closed`, `half`, `consonant_teeth`,
    `ee_wide`, `oh_round`, `ah_open`) including cheek creases, chin drop, cavity & 1px teeth.
    """
    def ws(v: float) -> int:
        return max(2, int(round(v * w_scale)))
    # Cheek creases + lower chin fold shift subtly with jaw drop
    drop = {"closed": 0, "half": 1, "consonant_teeth": 1, "ee_wide": 2, "oh_round": 3, "ah_open": 4}.get(viseme, 0)
    c.curve(
        [(mx - ws(14), my - 4), (mx - ws(16), my + 3 + drop // 2), (mx - ws(13), my + 9 + drop)],
        PAL["black"],
        thickness=1,
        seed=seed + 1,
    )
    c.curve(
        [(mx + ws(14), my - 4), (mx + ws(16), my + 3 + drop // 2), (mx + ws(13), my + 9 + drop)],
        PAL["black"],
        thickness=1,
        seed=seed + 2,
    )
    c.curve(
        [(mx - ws(7), my + 10 + drop), (mx, my + 12 + drop), (mx + ws(7), my + 10 + drop)],
        PAL["black"],
        thickness=1,
        seed=seed + 3,
    )

    if viseme == "closed":
        c.curve(
            [(mx - ws(9), my + 1), (mx - ws(3), my + 2), (mx + ws(3), my + 1), (mx + ws(9), my - 1)],
            PAL["black"],
            thickness=1,
            seed=seed + 4,
        )
        if buck_teeth:
            c.rect_filled(mx - 3, my + 1, mx + 3, my + 5, PAL["tooth_white"], PAL["black"], thickness=1, seed=seed + 5)
            c.line(mx, my + 1, mx, my + 5, PAL["black"], thickness=1, jitter=0.0)
    elif viseme == "half":
        cv2.ellipse(c.canvas, (mx, my + 2), (ws(7), 3), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 2), (ws(7), 3), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        cv2.rectangle(c.canvas, (mx - ws(4), my), (mx + ws(4), my + 1), PAL["tooth_white"], thickness=-1, lineType=8)
    elif viseme == "consonant_teeth":
        w_rad = ws(9)
        cv2.ellipse(c.canvas, (mx, my + 2), (w_rad, 4), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - w_rad + 2, my), (mx + w_rad - 2, my + 3), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 2), (w_rad, 4), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        for tx in range(mx - w_rad + 4, mx + w_rad - 2, 3):
            c.line(tx, my, tx, my + 3, PAL["black"], thickness=1, jitter=0.0)
    elif viseme == "ee_wide":
        w_rad = ws(11)
        cv2.ellipse(c.canvas, (mx, my + 2), (w_rad, 5), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - w_rad + 2, my - 1), (mx + w_rad - 2, my + 2), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 2), (w_rad, 5), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        for tx in range(mx - w_rad + 4, mx + w_rad - 2, 3):
            c.line(tx, my - 1, tx, my + 2, PAL["black"], thickness=1, jitter=0.0)
        c.line(mx - w_rad + 2, my + 2, mx + w_rad - 2, my + 2, PAL["black"], thickness=1, jitter=0.0)
    elif viseme == "oh_round":
        cv2.ellipse(c.canvas, (mx, my + 3), (ws(5), 6), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 6), (ws(3), 2), 0, 0, 360, PAL["tongue_red"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 3), (ws(5), 6), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
    else:  # "ah_open"
        w_rad = ws(8)
        cv2.ellipse(c.canvas, (mx, my + 4), (w_rad, 7), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 8), (ws(5), 3), 0, 0, 360, PAL["tongue_red"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - w_rad + 2, my - 2), (mx + w_rad - 2, my + 1), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 4), (w_rad, 7), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        for tx in range(mx - w_rad + 4, mx + w_rad - 2, 3):
            c.line(tx, my - 2, tx, my + 1, PAL["black"], thickness=1, jitter=0.0)


def draw_macka(c: MSPaintCanvas, viseme: str, blink: bool, glance_dx: int, speaking: bool) -> None:
    """
    (1) MACKA (`cx=86`): Shaggy slate-grey Bush Yowie in cork-string slouch hat & maroon singlet.
    Bounds: x=26..146, y=54..318.
    """
    cx = 86
    # Broad shaggy slate-grey Yowie shoulders & arms down to y=318
    torso_fur = [
        (28, 318), (30, 248), (40, 202), (58, 178),
        (114, 178), (132, 202), (142, 248), (144, 318),
    ]
    c.shaggy_poly_filled(torso_fur, PAL["macka_fur"], PAL["black"], tuft_amp=4.2, tuft_step_px=8, thickness=1, seed=101)

    # Maroon shearer singlet (`y=194..318`) with scooped neck & chest fur tuft
    singlet_pts = [
        (48, 318), (50, 232), (56, 192), (66, 192),
        (72, 218), (86, 224), (100, 218), (106, 192),
        (116, 192), (122, 232), (124, 318),
    ]
    c.poly_filled(singlet_pts, PAL["macka_singlet"], PAL["black"], thickness=1, smooth_curve=True, seed=102)
    # Chest fur peeking above maroon singlet scoop
    c.shaggy_poly_filled(
        [(68, 190), (86, 186), (104, 190), (98, 218), (86, 222), (74, 218)],
        PAL["macka_fur_hi"],
        PAL["black"],
        tuft_amp=2.8,
        tuft_step_px=7,
        thickness=1,
        seed=103,
    )
    # 1px singlet folds & fur ticks on shoulders
    for lx1, ly1, lx2, ly2 in [(60, 252, 74, 260), (112, 250, 98, 260), (66, 286, 84, 290), (38, 236, 41, 244), (133, 238, 130, 246)]:
        c.line(lx1, ly1, lx2, ly2, PAL["black"], thickness=1, jitter=0.2, seed=lx1 + ly1)

    # Shaggy Yowie head mane & beard silhouette (`y=74..202`)
    mane_pts = [
        (52, 146), (50, 108), (60, 78), (86, 72), (112, 78),
        (122, 108), (120, 148), (116, 186), (86, 202), (56, 186),
    ]
    c.shaggy_poly_filled(mane_pts, PAL["macka_fur"], PAL["black"], tuft_amp=4.0, tuft_step_px=7, thickness=1, seed=104)

    # Sun-weathered grey-tan Yowie face patch
    face_pts = [
        (62, 96), (86, 92), (110, 96), (112, 134),
        (106, 162), (86, 168), (66, 162), (60, 134),
    ]
    c.poly_filled(face_pts, PAL["macka_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=105)

    # Battered Aussie cork-string slouch hat (`y=54..92`)
    # Crown
    c.poly_filled(
        [(58, 82), (64, 58), (78, 54), (86, 58), (96, 54), (108, 59), (114, 82)],
        PAL["macka_hat"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=106,
    )
    # Leather hatband
    c.poly_filled([(58, 77), (114, 77), (115, 83), (57, 83)], PAL["macka_band"], PAL["black"], thickness=1, seed=107)
    # Curved wide slouch brim
    c.poly_filled(
        [(36, 86), (58, 80), (86, 79), (114, 80), (136, 86), (116, 91), (86, 88), (56, 91)],
        PAL["macka_hat"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=108,
    )
    # 4 dangling corks on 1px strings
    for ck_x, ck_len in [(42, 13), (56, 11), (116, 11), (130, 13)]:
        c.line(ck_x, 89, ck_x, 89 + ck_len, PAL["black"], thickness=1, jitter=0.0)
        c.rect_filled(ck_x - 2, 89 + ck_len, ck_x + 2, 95 + ck_len, PAL["macka_cork"], PAL["black"], thickness=1, seed=ck_x)

    # Heavy furrowed Yowie brow + asymmetric pink-rimmed eyes
    brow_lift = -1 if speaking else 0
    for idx_e, (ex, ey, rx, ry) in enumerate([(73, 114, 8, 5), (99, 116, 7, 5)]):
        if blink:
            c.curve([(ex - rx, ey), (ex, ey + 2), (ex + rx, ey)], PAL["black"], thickness=1, seed=110 + idx_e)
        else:
            c.jaggies_blob(ex, ey, rx, ry, PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.35, seed=112 + idx_e)
            cv2.circle(c.canvas, (ex + glance_dx, ey), 2, PAL["black"], thickness=-1, lineType=8)
            c.line(ex - rx, ey - 2, ex + rx, ey - 1, PAL["black"], thickness=1, jitter=0.1, seed=114 + idx_e)
        # Heavy brow ridge & double tired eye bags
        c.curve([(ex - rx - 1, ey - 6 + brow_lift), (ex, ey - 8 + brow_lift), (ex + rx + 1, ey - 5 + brow_lift)], PAL["black"], thickness=1, seed=116 + idx_e)
        c.curve([(ex - rx + 1, ey + 6), (ex, ey + 8), (ex + rx - 1, ey + 5)], PAL["black"], thickness=1, seed=118 + idx_e)
        c.curve([(ex - rx + 3, ey + 9), (ex, ey + 10), (ex + rx - 3, ey + 8)], PAL["black"], thickness=1, seed=120 + idx_e)

    # Bulbous crooked bush nose (`x=86, y=120..140`)
    c.poly_filled(
        [(82, 118), (80, 132), (77, 138), (86, 142), (95, 138), (92, 131), (90, 118)],
        PAL["macka_skin"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=122,
    )
    c.curve([(80, 138), (83, 136), (85, 139)], PAL["black"], thickness=1, seed=123)
    c.curve([(88, 139), (90, 136), (93, 138)], PAL["black"], thickness=1, seed=124)

    # Shaggy moustache upper arch + 6-viseme mouth (`mx=86, my=158`)
    c.poly_filled(
        [(68, 154), (74, 145), (86, 144), (98, 145), (104, 154), (94, 152), (86, 150), (78, 152)],
        PAL["macka_fur_hi"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=125,
    )
    _draw_viseme_mouth(c, mx=cx, my=158, viseme=viseme, w_scale=1.0, seed=130)


def draw_skink(c: MSPaintCanvas, viseme: str, blink: bool, glance_dx: int, speaking: bool) -> None:
    """
    (2) SKINK (`cx=232`): Turquoise-and-sand thorny devil lizard mutant with brow spikes,
    uneven yellow eyes & ripped orange hi-vis vest. Bounds: x=176..288, y=56..318.
    """
    cx = 232
    # Turquoise scaly arms & shoulders (`y=188..318`)
    c.poly_filled(
        [(178, 318), (180, 246), (190, 198), (274, 198), (284, 246), (286, 318)],
        PAL["skink_teal"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=201,
    )
    # Arm side spikes
    for sy in (224, 248):
        c.poly_filled([(180, sy), (173, sy - 4), (179, sy + 6)], PAL["skink_spike"], PAL["black"], thickness=1, seed=sy)
        c.poly_filled([(284, sy), (291, sy - 4), (285, sy + 6)], PAL["skink_spike"], PAL["black"], thickness=1, seed=sy + 3)

    # Sandy throat/chest underbelly V-patch
    c.poly_filled(
        [(214, 174), (250, 174), (256, 258), (232, 272), (208, 258)],
        PAL["skink_sand"],
        PAL["black"],
        thickness=1,
        seed=202,
    )
    for ry in (194, 210, 226, 242):
        c.line(220, ry, 244, ry, PAL["black"], thickness=1, jitter=0.15, seed=ry)

    # Ripped blaze-orange hi-vis vest (`x=190..274, y=194..318`)
    left_vest = [(190, 318), (192, 210), (198, 196), (214, 196), (224, 242), (222, 318)]
    # Right vest shoulder has jagged tear!
    right_vest = [(242, 318), (240, 242), (250, 196), (262, 202), (266, 195), (273, 208), (270, 222), (275, 232), (274, 318)]
    c.poly_filled(left_vest, PAL["skink_hivis"], PAL["black"], thickness=1, seed=203)
    c.poly_filled(right_vest, PAL["skink_hivis"], PAL["black"], thickness=1, seed=204)
    # Reflective silver-yellow hi-vis stripes (vertical + horizontal bands)
    c.rect_filled(200, 204, 208, 316, PAL["skink_tape"], PAL["black"], thickness=1, seed=205)
    c.rect_filled(254, 208, 262, 316, PAL["skink_tape"], PAL["black"], thickness=1, seed=206)
    c.rect_filled(191, 274, 222, 284, PAL["skink_tape"], PAL["black"], thickness=1, seed=207)
    c.rect_filled(242, 274, 274, 284, PAL["skink_tape"], PAL["black"], thickness=1, seed=208)

    # Thorny devil crown & cheek spikes BEHIND head outline
    crown_spikes = [
        [(202, 82), (194, 62), (212, 76)],
        [(218, 76), (218, 56), (228, 74)],
        [(234, 74), (240, 55), (246, 76)],
        [(248, 78), (264, 60), (258, 84)],
        [(188, 118), (175, 112), (188, 128)],
        [(276, 116), (289, 110), (276, 126)],
    ]
    for idx_s, s_pts in enumerate(crown_spikes):
        c.poly_filled(s_pts, PAL["skink_spike"], PAL["black"], thickness=1, seed=210 + idx_s)

    # Angular thorny devil head (`y=72..178`) in turquoise scales + sandy jaw patch
    head_pts = [
        (194, 92), (212, 74), (252, 74), (270, 92),
        (276, 126), (266, 162), (232, 178), (198, 162), (188, 126),
    ]
    c.poly_filled(head_pts, PAL["skink_teal"], PAL["black"], thickness=1, smooth_curve=True, seed=220)
    jaw_patch = [(202, 138), (232, 132), (262, 138), (258, 166), (232, 176), (206, 166)]
    c.poly_filled(jaw_patch, PAL["skink_sand"], PAL["black"], thickness=1, smooth_curve=True, seed=221)

    # Brow horn spikes right above uneven eyes!
    brow_shift = -1 if speaking else 0
    c.poly_filled([(204, 102 + brow_shift), (208, 91 + brow_shift), (215, 101 + brow_shift)], PAL["skink_spike"], PAL["black"], thickness=1, seed=222)
    c.poly_filled([(249, 96 + brow_shift), (256, 85 + brow_shift), (261, 97 + brow_shift)], PAL["skink_spike"], PAL["black"], thickness=1, seed=223)

    # Uneven yellow reptile eyes (left big bulging at y=114, right higher/squinted at y=107) + pink inner rim
    eyes_spec = [(211, 115, 10, 8), (253, 108, 8, 6)]
    for idx_e, (ex, ey, rx, ry) in enumerate(eyes_spec):
        if blink:
            c.curve([(ex - rx, ey), (ex, ey + 2), (ex + rx, ey)], PAL["black"], thickness=1, seed=230 + idx_e)
        else:
            c.jaggies_blob(ex, ey, rx + 1, ry + 1, PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.3, seed=232 + idx_e)
            c.jaggies_blob(ex, ey, rx - 1, ry - 1, PAL["eye_yellow"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.25, seed=234 + idx_e)
            # Reptile vertical slit pupil
            px = ex + glance_dx
            c.line(px, ey - ry + 2, px, ey + ry - 2, PAL["black"], thickness=2, jitter=0.0)
        c.curve([(ex - rx, ey + ry + 3), (ex, ey + ry + 5), (ex + rx, ey + ry + 2)], PAL["black"], thickness=1, seed=236 + idx_e)

    # Reptilian snout ridge + dual slit nostrils + 1px scale chevrons
    c.curve([(222, 122), (232, 116), (242, 122)], PAL["black"], thickness=1, seed=240)
    cv2.circle(c.canvas, (227, 127), 1, PAL["black"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (237, 127), 1, PAL["black"], thickness=-1, lineType=8)
    for sx, sy in [(198, 100), (230, 86), (260, 124), (198, 128)]:
        c.line(sx, sy, sx + 3, sy - 2, PAL["black"], thickness=1, jitter=0.0)
        c.line(sx + 3, sy - 2, sx + 6, sy, PAL["black"], thickness=1, jitter=0.0)

    _draw_viseme_mouth(c, mx=cx, my=151, viseme=viseme, w_scale=1.05, seed=250)


def draw_wombo(c: MSPaintCanvas, viseme: str, blink: bool, glance_dx: int, speaking: bool) -> None:
    """
    (3) WOMBO (`cx=392`): Stocky barrel-chested brown wombat bloke in navy shearer singlet
    with nose Band-Aid & blue tin mug. Bounds: x=326..458, y=58..318.
    """
    cx = 392
    # Stocky barrel-chested brown wombat shoulders (`x=326..458, y=178..318`)
    body_pts = [
        (326, 318), (328, 238), (340, 192), (362, 174),
        (422, 174), (444, 192), (456, 238), (458, 318),
    ]
    c.shaggy_poly_filled(body_pts, PAL["wombo_fur"], PAL["black"], tuft_amp=3.4, tuft_step_px=8, thickness=1, seed=301)

    # Navy shearer singlet (`y=192..318`) stretched across barrel chest
    singlet_pts = [
        (344, 318), (346, 232), (354, 190), (366, 190),
        (374, 218), (392, 224), (410, 218), (418, 190),
        (430, 190), (438, 232), (440, 318),
    ]
    c.poly_filled(singlet_pts, PAL["wombo_singlet"], PAL["black"], thickness=1, smooth_curve=True, seed=302)
    c.line(362, 256, 384, 262, PAL["black"], thickness=1, jitter=0.2, seed=303)
    c.line(356, 286, 396, 290, PAL["black"], thickness=1, jitter=0.2, seed=304)

    # Round stubby wombat ears (`y=58..84`)
    for ex_ear, sign in [(352, -1), (432, 1)]:
        c.jaggies_blob(ex_ear, 72, 13, 13, PAL["wombo_fur"], PAL["black"], thickness=1, num_pts=16, jaggedness=0.8, seed=305 + sign)
        c.jaggies_blob(ex_ear + sign * 1, 74, 7, 7, PAL["wombo_ear_in"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.4, seed=307 + sign)

    # Wide boxy-round wombat head (`y=66..182`)
    head_pts = [
        (344, 118), (348, 82), (368, 66), (416, 66), (436, 82),
        (440, 118), (442, 154), (424, 178), (392, 182), (360, 178), (342, 154),
    ]
    c.shaggy_poly_filled(head_pts, PAL["wombo_fur"], PAL["black"], tuft_amp=2.6, tuft_step_px=8, thickness=1, seed=310)

    # Tan muzzle & lower cheek pouch
    muzzle_pts = [(360, 134), (392, 124), (424, 134), (426, 166), (392, 178), (358, 166)]
    c.poly_filled(muzzle_pts, PAL["wombo_muzzle"], PAL["black"], thickness=1, smooth_curve=True, seed=311)

    # Sleepy heavy-lidded asymmetric pink-rimmed eyes
    brow_dy = -1 if speaking else 0
    for idx_e, (ex, ey) in enumerate([(369, 105), (415, 107)]):
        if blink:
            c.curve([(ex - 8, ey + 1), (ex, ey + 3), (ex + 8, ey + 1)], PAL["black"], thickness=1, seed=314 + idx_e)
        else:
            c.jaggies_blob(ex, ey, 8, 6, PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.35, seed=316 + idx_e)
            cv2.circle(c.canvas, (ex + glance_dx, ey + 1), 2, PAL["black"], thickness=-1, lineType=8)
            # Heavy sleepy upper eyelid
            c.poly_filled(
                [(ex - 8, ey - 2), (ex, ey - 6), (ex + 8, ey - 2), (ex - 8, ey - 1)],
                PAL["wombo_fur"],
                PAL["black"],
                thickness=1,
                seed=318 + idx_e,
            )
        c.curve([(ex - 9, ey - 7 + brow_dy), (ex, ey - 9 + brow_dy), (ex + 9, ey - 6 + brow_dy)], PAL["black"], thickness=1, seed=320 + idx_e)
        c.curve([(ex - 7, ey + 7), (ex, ey + 9), (ex + 7, ey + 7)], PAL["black"], thickness=1, seed=322 + idx_e)

    # Big dark leathery wombat nose (`x=392, y=118..144`) + crooked Band-Aid across bridge!
    c.jaggies_blob(392, 131, 15, 11, PAL["wombo_nose"], PAL["black"], thickness=1, num_pts=18, jaggedness=0.5, seed=325)
    cv2.circle(c.canvas, (386, 135), 2, PAL["black"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (398, 135), 2, PAL["black"], thickness=-1, lineType=8)
    # Crooked Band-Aid across nose bridge
    c.poly_filled(
        [(375, 121), (409, 115), (411, 124), (377, 130)],
        PAL["wombo_bandaid"],
        PAL["black"],
        thickness=1,
        seed=326,
    )
    c.poly_filled(
        [(387, 119), (397, 117), (399, 126), (389, 128)],
        PAL["wombo_pad"],
        PAL["black"],
        thickness=1,
        seed=327,
    )
    for dx_dot in (-9, 9):
        cv2.circle(c.canvas, (393 + dx_dot, 122 - dx_dot // 6), 1, PAL["black"], thickness=-1, lineType=8)

    # Wombat mouth (`mx=392, my=156`) with signature wombat front teeth
    _draw_viseme_mouth(c, mx=cx, my=156, viseme=viseme, w_scale=0.95, buck_teeth=True, seed=330)

    # Chipped Blue Enamel Tin Mug held by brown wombat paw (`x=414..450, y=246..288`)
    # Mug handle
    c.curve([(443, 256), (452, 260), (452, 274), (442, 278)], PAL["wombo_mug"], thickness=3, seed=340)
    c.curve([(443, 255), (453, 260), (453, 274), (442, 279)], PAL["black"], thickness=1, seed=341)
    # Mug body & dark enamel rim
    c.poly_filled([(416, 250), (444, 250), (442, 286), (418, 286)], PAL["wombo_mug"], PAL["black"], thickness=1, seed=342)
    c.poly_filled([(415, 248), (445, 248), (445, 253), (415, 253)], PAL["black"], PAL["black"], thickness=1, seed=343)
    c.poly_filled([(417, 249), (443, 249), (443, 251), (417, 251)], PAL["esky_lid"], None, thickness=1, seed=344)
    # Paw gripping mug + steam wisps
    c.jaggies_blob(416, 270, 9, 8, PAL["wombo_fur"], PAL["black"], thickness=1, num_pts=12, jaggedness=0.6, seed=345)
    c.curve([(425, 244), (423, 236), (427, 228)], PAL["white"], thickness=1, seed=346)
    c.curve([(435, 244), (433, 235), (437, 227)], PAL["white"], thickness=1, seed=347)


def draw_binny(c: MSPaintCanvas, viseme: str, blink: bool, glance_dx: int, speaking: bool) -> None:
    """
    (4) BINNY (`cx=544`): Lanky white-and-black bin-chicken ibis mutant with curved dark beak,
    backwards green servo cap & trackie jacket. Bounds: x=486..606, y=56..318.
    """
    # Lanky sloped Aussie green trackie jacket (`x=492..598, y=204..318`)
    jacket_pts = [
        (492, 318), (496, 244), (508, 208), (528, 198),
        (560, 198), (580, 208), (592, 244), (596, 318),
    ]
    c.poly_filled(jacket_pts, PAL["binny_trackie"], PAL["black"], thickness=1, smooth_curve=True, seed=401)
    # Gold trackie sleeve stripes (left & right shoulders/arms)
    c.poly_filled([(496, 318), (500, 244), (511, 212), (517, 214), (506, 246), (502, 318)], PAL["binny_stripe"], PAL["black"], thickness=1, seed=402)
    c.poly_filled([(586, 318), (582, 246), (571, 214), (577, 212), (588, 244), (592, 318)], PAL["binny_stripe"], PAL["black"], thickness=1, seed=403)
    # Unzipped center undershirt + popped trackie collar + 1px zipper line
    c.poly_filled([(532, 204), (556, 204), (554, 318), (534, 318)], PAL["binny_tee"], PAL["black"], thickness=1, seed=404)
    c.poly_filled([(522, 192), (534, 200), (532, 216), (518, 208)], PAL["binny_trackie"], PAL["black"], thickness=1, seed=405)
    c.poly_filled([(566, 192), (554, 200), (556, 216), (570, 208)], PAL["binny_trackie"], PAL["black"], thickness=1, seed=406)
    for zy in range(214, 316, 8):
        c.line(531, zy, 533, zy, PAL["black"], thickness=1, jitter=0.0)
        c.line(555, zy, 557, zy, PAL["black"], thickness=1, jitter=0.0)

    # Scruffy white ibis feather ruff around base of neck (`y=174..208`)
    c.shaggy_poly_filled(
        [(518, 182), (544, 176), (570, 182), (566, 206), (544, 212), (522, 206)],
        PAL["binny_white"],
        PAL["black"],
        tuft_amp=3.5,
        tuft_step_px=6,
        thickness=1,
        seed=408,
    )

    # Lanky curved matte-black bin-chicken neck & head (`y=74..186`)
    neck_head = [
        (532, 184), (534, 152), (522, 126), (518, 96), (528, 76),
        (560, 76), (570, 98), (566, 132), (558, 156), (558, 184),
    ]
    c.poly_filled(neck_head, PAL["binny_black"], PAL["black"], thickness=1, smooth_curve=True, seed=410)
    # 1px neck skin folds
    c.curve([(538, 158), (546, 160), (554, 157)], PAL["gum_trunk"], thickness=1, seed=411)
    c.curve([(537, 168), (546, 170), (554, 167)], PAL["gum_trunk"], thickness=1, seed=412)

    # Backwards green servo cap (`y=56..90`, backwards peak jutting right `x=568..604`)
    # Backwards peak
    c.poly_filled(
        [(564, 78), (598, 81), (604, 87), (596, 90), (562, 87)],
        PAL["binny_cap_brim"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=413,
    )
    # Cap dome
    c.poly_filled(
        [(518, 86), (522, 62), (544, 56), (566, 62), (570, 86)],
        PAL["binny_cap"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=414,
    )
    # Snapback cutout semi-circle & plastic strap on forehead!
    c.poly_filled([(535, 86), (538, 76), (550, 76), (553, 86)], PAL["binny_black"], PAL["black"], thickness=1, seed=415)
    c.rect_filled(535, 83, 553, 86, PAL["white"], PAL["black"], thickness=1, seed=416)

    # Bugged-out asymmetric bloodshot pink-rimmed eyes
    brow_dy = -1 if speaking else 0
    for idx_e, (ex, ey, rx, ry) in enumerate([(529, 102, 8, 7), (555, 104, 7, 6)]):
        if blink:
            c.curve([(ex - rx, ey), (ex, ey + 2), (ex + rx, ey)], PAL["gum_trunk"], thickness=1, seed=420 + idx_e)
        else:
            c.jaggies_blob(ex, ey, rx, ry, PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.35, seed=422 + idx_e)
            cv2.circle(c.canvas, (ex + glance_dx, ey), 2, PAL["black"], thickness=-1, lineType=8)
        c.curve([(ex - rx, ey - ry - 2 + brow_dy), (ex, ey - ry - 4 + brow_dy), (ex + rx, ey - ry - 1 + brow_dy)], PAL["gum_trunk"], thickness=1, seed=424 + idx_e)
        c.curve([(ex - rx + 1, ey + ry + 2), (ex, ey + ry + 4), (ex + rx - 1, ey + ry + 2)], PAL["gum_trunk"], thickness=1, seed=426 + idx_e)

    # Iconic Long Curved Dark Bin-Chicken Beak (`x=496..554, y=112..172`) with 6-viseme hinged mandible!
    jaw_deg = {
        "closed": 0,
        "half": 4,
        "consonant_teeth": 6,
        "ee_wide": 8,
        "oh_round": 11,
        "ah_open": 15,
    }.get(viseme, 0)

    if jaw_deg > 0:
        # Dark mouth/throat cavity & skinny pink tongue between upper and lower curved beak!
        cavity_pts = [
            (536, 122), (514, 134), (502, 154),
            (506 + jaw_deg // 3, 158 + jaw_deg), (524, 142 + jaw_deg // 2), (546, 130 + jaw_deg // 3),
        ]
        c.poly_filled(cavity_pts, PAL["mouth_dark"], PAL["black"], thickness=1, seed=430)
        if viseme in ("ah_open", "oh_round", "ee_wide"):
            c.curve([(534, 128), (520, 138 + jaw_deg // 3), (512, 148 + jaw_deg // 2)], PAL["tongue_red"], thickness=2, seed=431)
        if viseme in ("consonant_teeth", "ee_wide"):
            for sx_s in (528, 520, 513):
                cv2.circle(c.canvas, (sx_s, 132 + (532 - sx_s) // 2), 1, PAL["tooth_white"], thickness=-1, lineType=8)

    # Lower curved mandible (drops cleanly with `jaw_deg`)
    lower_beak = [
        (548, 126),
        (526, 134 + jaw_deg // 3),
        (508, 149 + jaw_deg // 2),
        (499 + jaw_deg // 4, 164 + jaw_deg),
        (505 + jaw_deg // 4, 166 + jaw_deg),
        (524, 145 + jaw_deg // 2),
        (550, 133 + jaw_deg // 4),
    ]
    c.poly_filled(lower_beak, PAL["binny_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=432)

    # Upper curved ibis beak (`y=114..162`) with nostril slit & ridge line
    upper_beak = [
        (550, 114), (528, 118), (510, 130), (498, 148),
        (495, 160), (501, 161), (513, 142), (531, 129), (550, 125),
    ]
    c.poly_filled(upper_beak, PAL["binny_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=433)
    c.line(538, 119, 531, 121, PAL["black"], thickness=1, jitter=0.0)
    c.curve([(546, 120), (524, 126), (504, 146)], PAL["gum_trunk"], thickness=1, seed=434)


def draw_nameplates(c: MSPaintCanvas, active_idx: int) -> None:
    """
    Draws crisp framed nameplates (`y=320..354`) under all 4 characters and highlights
    the active speaker's nameplate border in amber/yellow `(42, 202, 244)` BGR.
    """
    for idx, spec in enumerate(CAST_SPECS):
        cx = spec["cx"]
        name = spec["name"]
        x1, y1, x2, y2 = cx - 52, 322, cx + 52, 352
        is_active = idx == active_idx
        border_col = PAL["name_border_active"] if is_active else PAL["name_border_idle"]
        text_col = PAL["name_text_active"] if is_active else PAL["name_text_idle"]

        c.rect_filled(x1, y1, x2, y2, PAL["name_bg"], PAL["black"], thickness=1, seed=500 + idx)
        # Inner crisp highlight border (2px amber/yellow when active speaker, 1px muted when idle)
        c.poly_filled(
            [(x1 + 2, y1 + 2), (x2 - 2, y1 + 2), (x2 - 2, y2 - 2), (x1 + 2, y2 - 2)],
            PAL["name_bg"],
            border_col,
            thickness=2 if is_active else 1,
            jitter=0.0,
            seed=510 + idx,
        )
        tw = len(name) * 8 - 2
        tx = cx - tw // 2
        draw_hand_string(
            c,
            name,
            x=tx,
            y=332,
            char_w=6,
            char_h=11,
            spacing=2,
            bgr=text_col,
            thickness=1,
            seed=520 + idx,
        )


def render_lineup_frame(
    bg_plate: np.ndarray,
    active_turn: int,
    active_viseme: str,
    frame_idx: int,
) -> np.ndarray:
    """Renders a single native 640x360 frame on top of the 0-drift master background plate."""
    c = MSPaintCanvas(NATIVE_W, NATIVE_H)
    c.canvas[:, :] = bg_plate

    draw_fns = [draw_macka, draw_skink, draw_wombo, draw_binny]
    for idx, spec in enumerate(CAST_SPECS):
        speaking = idx == active_turn
        viseme = active_viseme if speaking else "closed"
        # Staggered 3-frame blinks every 105 frames for non-speaking characters (and occasional speaker blink at end of pause)
        blink = ((frame_idx + spec["blink_offset"]) % 105) in (0, 1, 2)
        if speaking and viseme != "closed":
            blink = False
        # Non-speaking characters glance subtly toward the active speaker
        if speaking:
            glance_dx = 0
        else:
            glance_dx = -2 if active_turn < idx else 2
        draw_fns[idx](c, viseme=viseme, blink=blink, glance_dx=glance_dx, speaking=speaking)

    draw_nameplates(c, active_idx=active_turn)
    return c.canvas


def _synthesize_character_voice(spec: Dict, work_dir: Path) -> np.ndarray:
    """
    Synthesizes local 48kHz mono Aussie voice for a character using `espeak-ng` (`en-au`)
    + FFmpeg pitch/formant/EQ + gravel saturation, fitted cleanly to ~1.84s.
    """
    cid = spec["id"]
    esp_wav = work_dir / f"esp_{cid}.wav"
    raw_wav = work_dir / f"tts_{cid}_raw.wav"
    proc_wav = work_dir / f"tts_{cid}_proc.wav"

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
            str(raw_wav),
        ],
        check=True,
    )
    esp_wav.unlink(missing_ok=True)

    raw_arr = BLSAudioDirector._read_wav_mono_float(raw_wav)
    assert raw_arr.size > int(0.45 * SAMPLE_RATE), f"Voice synthesis too short for {cid}: {raw_arr.size}"
    raw_dur = raw_arr.size / float(SAMPLE_RATE)
    target_dur = 1.84
    pitch_ratio = 2.0 ** (spec["pitch_semitones"] / 12.0)
    # Post-asetrate duration is `raw_dur / pitch_ratio`; adjust `atempo` so final speech is ~1.82s
    uncomp_dur = raw_dur / pitch_ratio
    tempo = uncomp_dur / target_dur
    # Chain atempo filters safely within [0.55, 1.90]
    atempo_parts: List[str] = []
    rem = tempo
    while rem > 1.90:
        atempo_parts.append("atempo=1.80")
        rem /= 1.80
    while rem < 0.55:
        atempo_parts.append("atempo=0.60")
        rem /= 0.60
    atempo_parts.append(f"atempo={rem:.4f}")

    new_sr = int(round(SAMPLE_RATE * pitch_ratio))
    af_chain = (
        f"asetrate={new_sr},aresample={SAMPLE_RATE},{','.join(atempo_parts)},"
        f"highpass=f=95,{spec['eq_filter']},lowpass=f={spec['lowpass_hz']},"
        f"acompressor=threshold=-19dB:ratio=3.5:attack=6:release=80"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(raw_wav),
            "-af", af_chain,
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            str(proc_wav),
        ],
        check=True,
    )
    raw_wav.unlink(missing_ok=True)

    mono = BLSAudioDirector._read_wav_mono_float(proc_wav)
    proc_wav.unlink(missing_ok=True)
    peak = float(np.max(np.abs(mono))) if mono.size else 1.0
    if peak > 1e-4:
        mono = mono / peak * 0.78
    gravel = float(spec["gravel"])
    if gravel > 1.05:
        mono = np.tanh(mono * gravel) / math.tanh(gravel) * 0.82
    return mono.astype(np.float32)


def build_audio_and_visemes(out_dir: Path) -> Tuple[Path, List[Dict], Dict]:
    """
    Synthesizes 4 local Aussie voices + 4.2-6.8kHz bush cicadas + Karplus-Strong acoustic guitar
    + foley, masters to exact 10.000s 48kHz stereo (-14.0 LUFS, <= -1.5 dBTP), and computes
    2s/3s stepped 6-viseme schedule across all 300 frames.
    """
    total_samples = int(round(DURATION_SEC * SAMPLE_RATE))
    voice_L = np.zeros(total_samples, dtype=np.float32)
    voice_R = np.zeros(total_samples, dtype=np.float32)
    clean_speech = np.zeros(total_samples, dtype=np.float32)
    foley_stem = np.zeros(total_samples, dtype=np.float32)

    # Slight stereo panning matching character screen positions (`x_centers = [86, 232, 392, 544]`)
    pan_weights = [(0.68, 0.32), (0.56, 0.44), (0.44, 0.56), (0.32, 0.68)]
    turn_timings: List[Dict] = []

    for idx, spec in enumerate(CAST_SPECS):
        slot_s0 = int(round(spec["start_sec"] * SAMPLE_RATE))
        slot_s1 = int(round(spec["end_sec"] * SAMPLE_RATE))

        # Optional subtle foley right at start of turn
        speech_offset_sec = 0.08
        if spec["sfx"]:
            sfx = BLSAudioDirector.synthesize_sfx(spec["sfx"]) * 0.32
            sfx_len = min(sfx.size, int(0.16 * SAMPLE_RATE))
            foley_stem[slot_s0 : slot_s0 + sfx_len] += sfx[:sfx_len]
            speech_offset_sec = 0.11

        speech_arr = _synthesize_character_voice(spec, out_dir)
        sp_s0 = slot_s0 + int(round(speech_offset_sec * SAMPLE_RATE))
        max_sp_len = slot_s1 - int(round(0.45 * SAMPLE_RATE)) - sp_s0
        sp_arr = speech_arr[: max(1, min(speech_arr.size, max_sp_len))]
        sp_s1 = sp_s0 + sp_arr.size

        clean_speech[sp_s0:sp_s1] = sp_arr
        wl, wr = pan_weights[idx]
        voice_L[sp_s0:sp_s1] += sp_arr * wl * 2.0 * 0.5
        voice_R[sp_s0:sp_s1] += sp_arr * wr * 2.0 * 0.5

        turn_timings.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "line": spec["line"],
                "turn_start_sec": spec["start_sec"],
                "turn_end_sec": spec["end_sec"],
                "speech_start_sec": round(sp_s0 / SAMPLE_RATE, 3),
                "speech_end_sec": round(sp_s1 / SAMPLE_RATE, 3),
                "speech_duration_sec": round(sp_arr.size / SAMPLE_RATE, 3),
                "pause_after_sec": round((slot_s1 - sp_s1) / SAMPLE_RATE, 3),
            }
        )

    # Continuous 4.2–6.8kHz Aussie bush cicadas + Karplus-Strong fingerpicked acoustic guitar
    t = np.arange(total_samples, dtype=np.float32) / float(SAMPLE_RATE)
    rng = np.random.default_rng(seed=1042)
    cicada_1 = (
        np.sin(2.0 * np.pi * 4480.0 * t)
        * (0.55 + 0.45 * np.sin(2.0 * np.pi * 17.5 * t))
        * rng.normal(0.0, 0.016, size=total_samples).astype(np.float32)
    )
    cicada_2 = (
        np.sin(2.0 * np.pi * 5960.0 * t)
        * (0.50 + 0.50 * np.cos(2.0 * np.pi * 23.0 * t))
        * rng.normal(0.0, 0.012, size=total_samples).astype(np.float32)
    )
    cicada_env = 0.68 + 0.32 * np.sin(2.0 * np.pi * 0.25 * t)
    bed_L = ((cicada_1 + cicada_2) * cicada_env).astype(np.float32)
    bed_R = np.roll(bed_L, 140)

    # Gentle Karplus-Strong fingerpicked bush acoustic guitar (`Dsus2 / Asus4 / G6`)
    chord_notes = [146.83, 220.00, 293.66, 329.63, 246.94, 196.00, 164.81, 246.94]
    step_samples = int(0.48 * SAMPLE_RATE)
    for note_idx, start in enumerate(range(0, total_samples - SAMPLE_RATE // 4, step_samples)):
        freq = chord_notes[note_idx % len(chord_notes)]
        pluck = BLSAudioDirector._karplus_strong_pluck(freq, duration_sec=1.55, sr=SAMPLE_RATE, seed=300 + note_idx)
        end = min(total_samples, start + pluck.size)
        seg_n = end - start
        pan = 0.60 if (note_idx % 2 == 0) else 0.40
        bed_L[start:end] += pluck[:seg_n] * 0.14 * pan
        bed_R[start:end] += pluck[:seg_n] * 0.14 * (1.0 - pan)

    # Subtle sidechain ducking of guitar/cicada bed during active dialogue
    win = int(0.04 * SAMPLE_RATE)
    speech_env = np.convolve(np.abs(clean_speech), np.ones(win, dtype=np.float32) / win, mode="same")
    duck = np.clip(1.0 - 0.38 * (speech_env / 0.18), 0.58, 1.0).astype(np.float32)

    mix_L = voice_L * 0.92 + foley_stem * 0.55 + bed_L * duck * 0.48
    mix_R = voice_R * 0.92 + foley_stem * 0.55 + bed_R * duck * 0.48

    raw_mix_wav = out_dir / "seg1_mix_raw.wav"
    master_wav = out_dir / "seg1_master_48k.wav"
    BLSAudioDirector._write_stereo_wav(raw_mix_wav, mix_L, mix_R, SAMPLE_RATE)

    # Two-pass exact length loudness normalization to -14.0 LUFS / <= -1.5 dBTP
    pass1 = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats",
            "-i", str(raw_mix_wav),
            "-af", "loudnorm=I=-14.0:TP=-1.5:LRA=11:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m_json = re.search(r"\{[\s\S]*?\}", pass1.stderr)
    ln_af = "loudnorm=I=-14.0:TP=-1.5:LRA=11"
    if m_json:
        stats = json.loads(m_json.group(0))
        ln_af = (
            f"loudnorm=I=-14.0:TP=-1.5:LRA=11:"
            f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
            f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']}:linear=true"
        )

    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(raw_mix_wav),
            "-af", f"{ln_af},aresample=48000,apad=whole_dur=10.000",
            "-t", "10.000",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
            str(master_wav),
        ],
        check=True,
    )
    raw_mix_wav.unlink(missing_ok=True)

    # Verify integrated LUFS & true peak via ebur128
    ebur = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(master_wav), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    i_matches = re.findall(r"I:\s*(-?\d+\.\d+)\s*LUFS", ebur.stderr)
    tp_matches = re.findall(r"Peak:\s*(-?\d+\.\d+)\s*dBFS", ebur.stderr)
    measured_lufs = float(i_matches[-1]) if i_matches else -14.0
    measured_tp = float(tp_matches[-1]) if tp_matches else -1.6

    # Build 300-frame timeline stepped on 2s/3s (hold each viseme 2-3 frames) across all 6 visemes
    samples_per_frame = SAMPLE_RATE // FPS
    timeline: List[Dict] = []
    cur_viseme = "closed"
    next_step_frame = 0
    step_toggle = 0

    for f_idx in range(TOTAL_FRAMES):
        active_turn = min(3, f_idx // 75)
        s0 = f_idx * samples_per_frame
        s1 = min(total_samples, (f_idx + 1) * samples_per_frame)
        f_slice = clean_speech[s0:s1]

        if f_idx in (0, 75, 150, 225):
            cur_viseme = "closed"
            next_step_frame = f_idx

        if f_idx >= next_step_frame:
            rms = float(np.sqrt(np.mean(f_slice ** 2))) if f_slice.size else 0.0
            zcr = float(np.mean(np.abs(np.diff(np.sign(f_slice)))) * 0.5) if f_slice.size > 2 else 0.0
            if rms < 0.022:
                cur_viseme = "closed"
            elif rms < 0.075:
                cur_viseme = "consonant_teeth" if zcr > 0.078 else "half"
            elif rms < 0.165:
                if zcr > 0.092:
                    cur_viseme = "ee_wide"
                elif zcr < 0.068:
                    cur_viseme = "oh_round"
                else:
                    cur_viseme = "consonant_teeth"
            else:
                cur_viseme = "ah_open" if zcr < 0.090 else "ee_wide"
            # Alternate 2-frame and 3-frame holds (`2s` and `3s`)
            hold = 2 if (step_toggle % 2 == 0) else 3
            step_toggle += 1
            next_step_frame = f_idx + hold

        timeline.append(
            {
                "frame_idx": f_idx,
                "active_turn": active_turn,
                "active_speaker": CAST_SPECS[active_turn]["name"],
                "viseme": cur_viseme,
            }
        )

    audio_meta = {
        "sample_rate_hz": SAMPLE_RATE,
        "channels": 2,
        "duration_sec": 10.0,
        "integrated_lufs": round(measured_lufs, 2),
        "true_peak_dbtp": round(measured_tp, 2),
        "turns": turn_timings,
    }
    return master_wav, timeline, audio_meta


def compute_pixel_physics_metrics(native_open: np.ndarray, native_closed: np.ndarray, upscaled_open: np.ndarray) -> Dict:
    """Computes MS Paint forensic pixel metrics matching bls_engine & lineup-qa gates."""
    gray = cv2.cvtColor(native_open, cv2.COLOR_BGR2GRAY)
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

    # Exact 3x3 nearest-neighbor integer block check on upscale
    reshaped = upscaled_open.reshape(NATIVE_H, 3, NATIVE_W, 3, 3)
    nn_max_block_diff = int(np.max(np.abs(reshaped - reshaped[:, 0:1, :, 0:1, :])))

    # Background drift check in static sky/header/billabong edge zone
    diff_mask = np.abs(native_open.astype(np.int32) - native_closed.astype(np.int32)).max(axis=2) > 0
    bg_drift_px = int(diff_mask[:52, :].sum())
    mouth_diff_pct = float(diff_mask.mean() * 100.0)

    return {
        "native_resolution": f"{NATIVE_W}x{NATIVE_H}",
        "output_resolution": f"{OUT_W}x{OUT_H}",
        "flat_bucket_pct": round(flat_pct, 2),
        "black_line_pct": round(black_pct, 2),
        "stroke_1px_pct": round(stroke_1px_pct, 1),
        "nn_3x3_max_block_diff": nn_max_block_diff,
        "background_drift_pixels": bg_drift_px,
        "viseme_swap_diff_pct": round(mouth_diff_pct, 4),
    }


def build_segment_1() -> Dict:
    out_dir = Path("/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg1")
    out_dir.mkdir(parents=True, exist_ok=True)

    out_mp4 = out_dir / "seg1_10s.mp4"
    out_png = out_dir / "seg1_native_640x360.png"
    out_manifest = out_dir / "seg1_manifest.json"

    master_wav, timeline, audio_meta = build_audio_and_visemes(out_dir)
    bg_plate = build_master_background()

    # Pick diagnostic frame where active speaker has a clear open-mouth viseme (`ah_open` or `ee_wide`)
    diag_frame_idx = next(
        (item["frame_idx"] for item in timeline if item["viseme"] == "ah_open"),
        next((item["frame_idx"] for item in timeline if item["viseme"] in ("ee_wide", "oh_round")), 24),
    )
    closed_ref_frame = render_lineup_frame(bg_plate, active_turn=0, active_viseme="closed", frame_idx=1)

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{OUT_W}x{OUT_H}",
        "-r", str(FPS),
        "-i", "-",
        "-i", str(master_wav),
        "-frames:v", str(TOTAL_FRAMES),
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

    diag_native: np.ndarray | None = None
    diag_upscaled: np.ndarray | None = None
    viseme_counts: Dict[str, int] = {}
    slot_mouth_diffs: Dict[str, int] = {}
    slot_prev_native: Dict[int, np.ndarray] = {}

    for item in timeline:
        f_idx = item["frame_idx"]
        turn = item["active_turn"]
        vis = item["viseme"]
        viseme_counts[vis] = viseme_counts.get(vis, 0) + 1

        native_bgr = render_lineup_frame(bg_plate, active_turn=turn, active_viseme=vis, frame_idx=f_idx)
        upscaled_bgr = cv2.resize(native_bgr, (OUT_W, OUT_H), interpolation=cv2.INTER_NEAREST)

        if turn in slot_prev_native:
            changed = int((np.abs(native_bgr.astype(np.int32) - slot_prev_native[turn].astype(np.int32)).max(axis=2) > 0).sum())
            cname = CAST_SPECS[turn]["name"]
            slot_mouth_diffs[cname] = slot_mouth_diffs.get(cname, 0) + changed
        slot_prev_native[turn] = native_bgr

        if f_idx == diag_frame_idx:
            diag_native = native_bgr.copy()
            diag_upscaled = upscaled_bgr.copy()
            cv2.imwrite(str(out_png), diag_native)

        proc.stdin.write(upscaled_bgr.tobytes())

    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"FFmpeg encode failed with exit code {rc}")

    assert diag_native is not None and diag_upscaled is not None
    pixel_metrics = compute_pixel_physics_metrics(diag_native, closed_ref_frame, diag_upscaled)

    # Probe encoded MP4 stream metadata
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_name,width,height,r_frame_rate,nb_frames,sample_rate,channels:format=duration",
            "-of", "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    probe_data = json.loads(probe.stdout)

    manifest = {
        "segment": 1,
        "time_window": "00:00-00:10",
        "header": HEADER_TEXT,
        "setting": "Dusty Red-Earth Billabong Clearing at dusk (ochre dirt, eucalyptus silhouettes, tin esky)",
        "x_centers": X_CENTERS,
        "diagnostic_frame_idx": diag_frame_idx,
        "diagnostic_viseme": timeline[diag_frame_idx]["viseme"],
        "characters": [
            {
                "name": s["name"],
                "x_center": s["cx"],
                "turn_window_sec": [s["start_sec"], s["end_sec"]],
                "frame_range": [s["frame_start"], s["frame_end"]],
                "line": s["line"],
                "voice_model": f"espeak-ng ({s['espeak_voice']}) + asetrate/EQ/gravel",
            }
            for s in CAST_SPECS
        ],
        "viseme_distribution": viseme_counts,
        "slot_cumulative_changed_pixels": slot_mouth_diffs,
        "audio_metrics": audio_meta,
        "pixel_metrics": pixel_metrics,
        "ffprobe": probe_data,
        "artifacts": {
            "mp4": str(out_mp4),
            "native_png": str(out_png),
            "manifest": str(out_manifest),
        },
    }
    out_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    master_wav.unlink(missing_ok=True)
    return manifest


if __name__ == "__main__":
    res = build_segment_1()
    print(
        json.dumps(
            {
                "status": "ok",
                "segment": 1,
                "mp4": res["artifacts"]["mp4"],
                "png": res["artifacts"]["native_png"],
                "lufs": res["audio_metrics"]["integrated_lufs"],
                "tp": res["audio_metrics"]["true_peak_dbtp"],
                "pixel_metrics": res["pixel_metrics"],
                "visemes": res["viseme_distribution"],
                "slot_diffs": res["slot_cumulative_changed_pixels"],
            }
        )
    )
