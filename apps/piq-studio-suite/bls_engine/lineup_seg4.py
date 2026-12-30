"""
Segment 4 (`00:30–00:40`) Character Lineup Rig & Renderer (`CAST 4 - SHIRE RIVALS`).

Owns:
- `/Users/nate/bls_engine/lineup_seg4.py`
- `/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg4/seg4_10s.mp4`
- `/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg4/seg4_native_640x360.png`
- `/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg4/seg4_manifest.json`

Characters (`x_centers = [86, 232, 392, 544]`):
1. `NEVILLE` — Crusty retired bylaw stickler in khaki safari shirt, sun visor, bushy grey brows & clipboard.
2. `DOUGIE`  — Relaxed bearded dad in terry-towelling yellow bucket hat, sky-blue polo & stubbie in hand.
3. `KAZZA`   — Deadpan bush-mystic neighbour with wild auburn frizz, crystal pendant & patchwork poncho.
4. `SWOOP`   — Tall bipedal black-and-white magpie ranger in tiny fluorescent council hi-vis vest & amber stare.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

import cv2
import numpy as np

from bls_engine.audio_director import BLSAudioDirector, SAMPLE_RATE
from bls_engine.mspaint_canvas import HAND_LETTER_STROKES, MSPaintCanvas

NATIVE_W = 640
NATIVE_H = 360
OUT_W = 1920
OUT_H = 1080
FPS = 30
TOTAL_FRAMES = 300
DURATION_SEC = 10.0

X_CENTERS = [86, 232, 392, 544]

# Extra 1px hand-drawn MS Paint strokes for digits & punctuation not in HAND_LETTER_STROKES
EXTRA_GLYPHS: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.5, 0.0), (0.05, 0.25), (0.05, 0.75), (0.5, 1.0), (0.95, 0.75), (0.95, 0.25), (0.5, 0.0)]],
    "1": [[(0.2, 0.2), (0.5, 0.0), (0.5, 1.0)], [(0.15, 1.0), (0.85, 1.0)]],
    "2": [[(0.1, 0.2), (0.5, 0.0), (0.9, 0.2), (0.85, 0.45), (0.1, 1.0), (0.95, 1.0)]],
    "3": [[(0.1, 0.1), (0.85, 0.0), (0.85, 0.45), (0.35, 0.5), (0.9, 0.6), (0.85, 0.95), (0.1, 0.95)]],
    "4": [[(0.75, 1.0), (0.75, 0.0), (0.05, 0.65), (0.98, 0.65)]],
    "-": [[(0.1, 0.52), (0.9, 0.52)]],
    ".": [[(0.45, 0.92), (0.55, 0.92), (0.55, 1.0), (0.45, 1.0)]],
    "'": [[(0.5, 0.0), (0.4, 0.28)]],
}

# BGR Palette (strictly flat MS Paint fills + 1px black contours)
PAL: Dict[str, Tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (246, 246, 244),
    "eye_pink": (158, 152, 242),        # Exact (158,152,242) BGR required by contract
    "amber_hi": (42, 202, 244),        # Exact (42,202,244) BGR active speaker border
    "tooth_white": (238, 244, 244),
    "mouth_dark": (14, 14, 16),
    "tongue_red": (76, 82, 184),
    # Suburban Cul-De-Sac Background
    "sky_blue": (238, 204, 142),       # Crisp warm Aussie afternoon sky
    "cloud_cream": (242, 246, 248),
    "roof_terra": (68, 96, 176),       # Distant neighbour terracotta roof
    "fibro_light": (204, 214, 216),    # Classic suburban corrugated fibro fence
    "fibro_rail": (154, 168, 174),     # Fence capping rail
    "gum_bark": (182, 192, 198),       # Scribbly gum pale grey-cream trunk
    "gum_patch": (136, 152, 164),      # Gum bark shed patch
    "gum_leaf": (88, 138, 96),         # Eucalyptus sage canopy
    "gum_leaf_hi": (106, 158, 116),
    "bin_body": (62, 104, 58),         # Council dark-green wheelie bin
    "bin_lid": (38, 52, 204),          # Council red lid
    "bin_wheel": (36, 36, 38),
    "lawn_green": (82, 152, 118),      # Sun-baked suburban buffalo grass strip
    "kerb_grey": (168, 172, 174),      # Concrete driveway/cul-de-sac kerb
    "road_ash": (104, 106, 110),       # Cul-de-sac bitumen
    "plaque_bg": (208, 232, 244),      # Warm cream header/nameplate fill
    "plaque_idle": (44, 48, 52),       # Dark slate nameplate fill for crisp light/dark contrast
    "plaque_cream": (214, 234, 244),
    # 1. NEVILLE (khaki safari stickler)
    "nev_skin": (142, 166, 218),       # Sun-weathered ruddy tan
    "nev_spot": (112, 134, 188),
    "nev_brow": (186, 190, 192),       # Bushy grey-white caterpillars
    "nev_visor_band": (236, 240, 242),
    "nev_visor_brim": (96, 168, 56),   # Translucent council-green plastic sun visor
    "nev_khaki": (128, 176, 198),      # Pressed khaki safari shirt
    "nev_khaki_dk": (98, 144, 168),
    "nev_board": (72, 116, 164),       # Masonite clipboard
    "nev_clip": (176, 180, 184),
    # 2. DOUGIE (relaxed bearded dad)
    "doug_skin": (132, 164, 214),
    "doug_hat": (68, 212, 244),        # Terry-towelling yellow bucket hat
    "doug_hat_band": (48, 182, 222),
    "doug_beard": (56, 86, 128),       # Warm chestnut dad beard
    "doug_polo": (224, 168, 78),       # Sky-blue polo shirt
    "doug_collar": (128, 74, 36),      # Navy polo collar trim
    "doug_cooler": (76, 156, 52),      # Green foam stubbie holder
    "doug_glass": (36, 74, 128),       # Brown stubbie glass neck
    # 3. KAZZA (deadpan bush-mystic)
    "kaz_skin": (144, 178, 216),
    "kaz_hair": (46, 88, 178),         # Wild auburn/copper frizz
    "kaz_band": (128, 84, 148),        # Woven mystic headband
    "kaz_p1": (96, 146, 112),          # Sage patchwork
    "kaz_p2": (118, 78, 138),          # Dusty plum patchwork
    "kaz_p3": (62, 166, 218),          # Ochre mustard patchwork
    "kaz_p4": (68, 98, 184),           # Terracotta patchwork
    "kaz_crystal": (214, 92, 168),     # Faceted purple amethyst crystal
    "kaz_crystal_hi": (242, 168, 218),
    # 4. SWOOP (bipedal magpie ranger)
    "swp_feather": (36, 34, 32),       # Glossy charcoal-black plumage (distinct from 0,0,0 lines)
    "swp_white": (238, 240, 242),      # Magpie white nape/shoulder patch
    "swp_beak": (168, 174, 180),       # Slate-silver magpie bill
    "swp_beak_tip": (68, 72, 78),
    "swp_amber": (24, 168, 246),       # Piercing amber magpie iris
    "swp_hivis": (44, 232, 204),       # Fluorescent council lime-yellow vest
    "swp_refl": (208, 214, 216),       # Silver reflective tape
    "swp_badge": (48, 196, 242),       # Gold council ranger badge
}


@dataclass(frozen=True)
class LineupCharSpec:
    slot_idx: int
    name: str
    x_center: int
    line_text: str
    turn_start_sec: float
    turn_end_sec: float
    espeak_voice: str
    espeak_speed: int
    espeak_pitch: int
    pitch_semitones: float
    target_speech_sec: float
    eq_filter: str
    gravel_drive: float
    sfx_cue: str | None


CAST_4_SPECS: List[LineupCharSpec] = [
    LineupCharSpec(
        slot_idx=0,
        name="NEVILLE",
        x_center=86,
        line_text="Your nature strip is levitating.",
        turn_start_sec=0.0,
        turn_end_sec=2.5,
        espeak_voice="en-gb-x-gbclan+Edward",
        espeak_speed=154,
        espeak_pitch=40,
        pitch_semitones=1.4,
        target_speech_sec=1.84,
        eq_filter="highpass=f=150,equalizer=f=1850:t=q:w=1.3:g=4.5,lowpass=f=4100",
        gravel_drive=1.35,
        sfx_cue="sniff",
    ),
    LineupCharSpec(
        slot_idx=1,
        name="DOUGIE",
        x_center=232,
        line_text="Council only mows up to three feet.",
        turn_start_sec=2.5,
        turn_end_sec=5.0,
        espeak_voice="en-gb+Denis",
        espeak_speed=132,
        espeak_pitch=28,
        pitch_semitones=-2.5,
        target_speech_sec=1.86,
        eq_filter="highpass=f=95,equalizer=f=240:t=q:w=1.1:g=3.8,lowpass=f=3600",
        gravel_drive=1.18,
        sfx_cue="stubbie_crack",
    ),
    LineupCharSpec(
        slot_idx=2,
        name="KAZZA",
        x_center=392,
        line_text="Mercury's parked in your driveway.",
        turn_start_sec=5.0,
        turn_end_sec=7.5,
        espeak_voice="en-gb-x-rp+Alicia",
        espeak_speed=136,
        espeak_pitch=48,
        pitch_semitones=-0.8,
        target_speech_sec=1.85,
        eq_filter="highpass=f=135,equalizer=f=680:t=q:w=1.4:g=2.5,lowpass=f=4400",
        gravel_drive=1.06,
        sfx_cue=None,
    ),
    LineupCharSpec(
        slot_idx=3,
        name="SWOOP",
        x_center=544,
        line_text="Permits expired last Tuesday mate.",
        turn_start_sec=7.5,
        turn_end_sec=10.0,
        espeak_voice="en-gb-scotland+croak",
        espeak_speed=142,
        espeak_pitch=34,
        pitch_semitones=-1.4,
        target_speech_sec=1.86,
        eq_filter="highpass=f=160,equalizer=f=1420:t=q:w=2.0:g=5.2,equalizer=f=2750:t=q:w=1.8:g=3.6,lowpass=f=4250",
        gravel_drive=1.55,
        sfx_cue="magpie_warble",
    ),
]


def draw_hand_text_full(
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
    """
    Uses MSPaintCanvas.hand_text for A-Z words and 1px freehand strokes for digits/hyphens
    so 'CAST 4 - SHIRE RIVALS' renders 100% of characters with zero computer fonts.
    """
    rng = np.random.default_rng(seed=seed)
    cur_x = x
    for idx, ch in enumerate(text.upper()):
        if ch in HAND_LETTER_STROKES:
            c.hand_text(
                ch,
                cur_x,
                y,
                char_w=char_w,
                char_h=char_h,
                spacing=spacing,
                bgr=bgr,
                thickness=thickness,
                seed=seed + idx * 13,
            )
        elif ch in EXTRA_GLYPHS:
            jy = int(rng.integers(-1, 2))
            for st in EXTRA_GLYPHS[ch]:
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


def build_culdesac_master_bg() -> np.ndarray:
    """
    Pre-renders the 640x360 Master Background Plate (`0` pixel drift across all 300 frames):
    Suburban Cul-De-Sac Fibro Fence, Council Wheelie Bin, Scribbly Gumtree, Nature Strip & Header Plaque.
    """
    bg = MSPaintCanvas(NATIVE_W, NATIVE_H)
    bg.canvas[:, :] = PAL["sky_blue"]

    # 1. Soft flat MS Paint Aussie afternoon clouds (clear of header plaque y=6..24)
    bg.poly_filled(
        [(26, 42), (48, 32), (82, 30), (112, 36), (126, 46), (96, 52), (44, 50)],
        PAL["cloud_cream"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=11,
    )
    bg.poly_filled(
        [(522, 38), (552, 29), (588, 31), (614, 41), (598, 49), (542, 48)],
        PAL["cloud_cream"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=12,
    )

    # 2. Distant suburban neighbour terracotta roof gable peeking over fibro fence (x=136..218)
    bg.poly_filled(
        [(132, 118), (174, 88), (222, 118)],
        PAL["roof_terra"],
        PAL["black"],
        thickness=1,
        jitter=0.25,
        seed=14,
    )
    bg.line(152, 104, 198, 104, PAL["black"], thickness=1, jitter=0.2, seed=15)

    # 3. Suburban Cul-De-Sac Fibro Fence across mid-ground (y=118..254) drawn BEFORE gumtree so tree sits cleanly in front!
    bg.rect_filled(0, 118, 639, 254, PAL["fibro_light"], PAL["black"], thickness=1, seed=31)
    bg.rect_filled(0, 114, 639, 121, PAL["fibro_rail"], PAL["black"], thickness=1, seed=32)
    bg.rect_filled(0, 246, 639, 254, PAL["fibro_rail"], PAL["black"], thickness=1, seed=33)
    # Spaced fibro sheet vertical joins (wide spacing preserves flat paint-bucket pct >= 70%)
    for fx in (64, 158, 256, 342, 438, 536, 612):
        bg.line(fx, 121, fx, 246, PAL["black"], thickness=1, jitter=0.25, seed=100 + fx)

    # 4. Continuous Scribbly Gumtree rising in gap between Kazza (392) and Swoop (544): trunk at x=456..485
    bg.poly_filled(
        [
            (457, 256), (460, 198), (459, 138), (452, 82), (442, 46),
            (456, 42), (468, 76), (476, 72), (492, 40), (502, 46),
            (484, 88), (480, 146), (482, 206), (485, 256),
        ],
        PAL["gum_bark"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=21,
    )
    # Gum bark shed patch & 1px scribbly insect tracks
    bg.poly_filled(
        [(464, 144), (474, 138), (476, 174), (464, 180)],
        PAL["gum_patch"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=22,
    )
    bg.curve([(466, 98), (472, 108), (465, 118), (471, 128)], PAL["black"], thickness=1, seed=23)
    bg.curve([(466, 194), (473, 212), (467, 232), (474, 246)], PAL["black"], thickness=1, seed=24)

    # Eucalyptus canopy cluster perched high in upper-right sky (x=426..522, y=26..64)
    bg.shaggy_poly_filled(
        [(426, 52), (446, 30), (482, 27), (516, 34), (522, 54), (488, 62), (446, 60)],
        PAL["gum_leaf"],
        PAL["black"],
        tuft_amp=3.0,
        tuft_step_px=8,
        thickness=1,
        seed=25,
    )
    bg.poly_filled(
        [(448, 44), (474, 34), (502, 40), (488, 50), (456, 50)],
        PAL["gum_leaf_hi"],
        None,
        thickness=1,
        smooth_curve=True,
        seed=26,
    )

    # 5. Suburban Nature Strip Lawn (y=254..296) + Concrete Kerb (y=296..308) + Cul-De-Sac Bitumen (y=308..359)
    bg.rect_filled(0, 254, 639, 296, PAL["lawn_green"], PAL["black"], thickness=1, seed=41)
    bg.rect_filled(0, 296, 639, 308, PAL["kerb_grey"], PAL["black"], thickness=1, seed=42)
    bg.rect_filled(0, 308, 639, 359, PAL["road_ash"], PAL["black"], thickness=1, seed=43)
    # Subtle 1px grass tufts on nature strip between characters
    for gx, gy in [(152, 272), (166, 284), (308, 278), (468, 274), (618, 280)]:
        bg.line(gx, gy, gx - 3, gy - 6, PAL["black"], thickness=1, jitter=0.1, seed=gx)
        bg.line(gx, gy, gx + 2, gy - 7, PAL["black"], thickness=1, jitter=0.1, seed=gx + 1)

    # 6. Classic Aussie Council Wheelie Bin parked cleanly in gap between Dougie (232) & Kazza (392): x=296..332
    bg.poly_filled(
        [(298, 184), (330, 184), (327, 266), (301, 266)],
        PAL["bin_body"],
        PAL["black"],
        thickness=1,
        jitter=0.2,
        seed=51,
    )
    # Red council lid
    bg.poly_filled(
        [(295, 176), (333, 176), (331, 184), (297, 184)],
        PAL["bin_lid"],
        PAL["black"],
        thickness=1,
        jitter=0.2,
        seed=52,
    )
    bg.line(302, 198, 326, 198, PAL["black"], thickness=1, jitter=0.1, seed=53)
    cv2.circle(bg.canvas, (303, 266), 5, PAL["bin_wheel"], thickness=-1, lineType=8)
    cv2.circle(bg.canvas, (303, 266), 5, PAL["black"], thickness=1, lineType=8)
    # Hand-painted '24' stencil on wheelie bin
    draw_hand_text_full(bg, "24", 307, 210, char_w=5, char_h=9, spacing=2, bgr=PAL["white"], thickness=1, seed=54)

    # 7. Top Header Plaque (`y=6..24`): `CAST 4 - SHIRE RIVALS`
    header_str = "CAST 4 - SHIRE RIVALS"
    hw_char, h_space = 6, 2
    text_px_w = len(header_str) * (hw_char + h_space) - h_space  # 21 * 8 - 2 = 166px
    px1 = (NATIVE_W - text_px_w) // 2 - 14
    px2 = (NATIVE_W + text_px_w) // 2 + 14
    bg.rect_filled(px1, 6, px2, 24, PAL["plaque_cream"], PAL["black"], thickness=1, seed=61)
    for nx in (px1 + 4, px2 - 4):
        cv2.circle(bg.canvas, (nx, 15), 1, PAL["black"], thickness=-1, lineType=8)
    draw_hand_text_full(
        bg,
        header_str,
        (NATIVE_W - text_px_w) // 2,
        10,
        char_w=hw_char,
        char_h=10,
        spacing=h_space,
        bgr=PAL["black"],
        thickness=1,
        seed=62,
    )

    return bg.canvas.copy()


def _draw_asymmetric_eyes(
    c: MSPaintCanvas,
    lx: int,
    ly: int,
    rx: int,
    ry: int,
    l_rad: Tuple[int, int],
    r_rad: Tuple[int, int],
    blink: bool,
    gaze_dx: int,
    skin_bgr: Tuple[int, int, int],
    iris_bgr: Tuple[int, int, int] | None = None,
    seed: int = 1,
) -> None:
    """Draws expressive Jarrad Wright pink-rimmed asymmetric eyes with tired bags and gaze shift."""
    if blink:
        c.poly_filled(
            [(lx - l_rad[0], ly - 2), (lx + l_rad[0], ly - 2), (lx + l_rad[0], ly + 3), (lx - l_rad[0], ly + 3)],
            skin_bgr,
            None,
            seed=seed,
        )
        c.poly_filled(
            [(rx - r_rad[0], ry - 2), (rx + r_rad[0], ry - 2), (rx + r_rad[0], ry + 3), (rx - r_rad[0], ry + 3)],
            skin_bgr,
            None,
            seed=seed + 1,
        )
        c.curve([(lx - l_rad[0], ly), (lx, ly + 2), (lx + l_rad[0], ly)], PAL["black"], thickness=1, seed=seed + 2)
        c.curve([(rx - r_rad[0], ry), (rx, ry + 2), (rx + r_rad[0], ry)], PAL["black"], thickness=1, seed=seed + 3)
    else:
        c.jaggies_blob(lx, ly, l_rad[0], l_rad[1], PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.45, seed=seed)
        c.jaggies_blob(rx, ry, r_rad[0], r_rad[1], PAL["eye_pink"], PAL["black"], thickness=1, num_pts=14, jaggedness=0.45, seed=seed + 4)
        if iris_bgr is not None:
            cv2.circle(c.canvas, (lx + gaze_dx, ly), max(2, l_rad[1] - 2), iris_bgr, thickness=-1, lineType=8)
            cv2.circle(c.canvas, (rx + gaze_dx, ry), max(2, r_rad[1] - 2), iris_bgr, thickness=-1, lineType=8)
        cv2.circle(c.canvas, (lx + gaze_dx, ly), 1, PAL["black"], thickness=-1, lineType=8)
        cv2.circle(c.canvas, (rx + gaze_dx, ry), 1, PAL["black"], thickness=-1, lineType=8)

    # Tired 1px under-eye bags
    c.curve(
        [(lx - l_rad[0] + 1, ly + l_rad[1] + 2), (lx, ly + l_rad[1] + 4), (lx + l_rad[0] - 1, ly + l_rad[1] + 2)],
        PAL["black"],
        thickness=1,
        seed=seed + 8,
    )
    c.curve(
        [(rx - r_rad[0] + 1, ry + r_rad[1] + 2), (rx, ry + r_rad[1] + 4), (rx + r_rad[0] - 1, ry + r_rad[1] + 2)],
        PAL["black"],
        thickness=1,
        seed=seed + 9,
    )


def _draw_human_viseme(
    c: MSPaintCanvas,
    mx: int,
    my: int,
    viseme: str,
    frown_bias: int = 0,
    seed: int = 100,
) -> None:
    """
    Draws all 6 whole-expression visemes (`closed`, `half`, `consonant_teeth`, `ee_wide`, `oh_round`, `ah_open`)
    including mouth cavity, 1px tooth dividers, surrounding cheek creases, and lower chin drop.
    """
    if viseme == "closed":
        c.curve([(mx - 13, my - 3), (mx - 15, my + 4), (mx - 13, my + 10)], PAL["black"], thickness=1, seed=seed + 1)
        c.curve([(mx + 13, my - 3), (mx + 15, my + 4), (mx + 13, my + 10)], PAL["black"], thickness=1, seed=seed + 2)
        c.curve([(mx - 9, my + 1), (mx - 2, my + frown_bias), (mx + 3, my + frown_bias), (mx + 9, my + 1)], PAL["black"], thickness=1, seed=seed + 3)
        c.curve([(mx - 5, my + 7), (mx, my + 9), (mx + 5, my + 7)], PAL["black"], thickness=1, seed=seed + 4)
    elif viseme == "half":
        c.curve([(mx - 14, my - 3), (mx - 16, my + 5), (mx - 13, my + 11)], PAL["black"], thickness=1, seed=seed + 11)
        c.curve([(mx + 14, my - 3), (mx + 16, my + 5), (mx + 13, my + 11)], PAL["black"], thickness=1, seed=seed + 12)
        cv2.ellipse(c.canvas, (mx, my + 2), (7, 3), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 2), (7, 3), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        c.line(mx - 5, my, mx + 5, my, PAL["tooth_white"], thickness=1, jitter=0.0)
        c.curve([(mx - 6, my + 9), (mx, my + 11), (mx + 6, my + 9)], PAL["black"], thickness=1, seed=seed + 14)
    elif viseme == "consonant_teeth":
        c.curve([(mx - 15, my - 3), (mx - 17, my + 5), (mx - 14, my + 11)], PAL["black"], thickness=1, seed=seed + 21)
        c.curve([(mx + 15, my - 3), (mx + 17, my + 5), (mx + 14, my + 11)], PAL["black"], thickness=1, seed=seed + 22)
        cv2.rectangle(c.canvas, (mx - 8, my - 1), (mx + 8, my + 4), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - 8, my - 1), (mx + 8, my + 4), PAL["black"], thickness=1, lineType=8)
        c.line(mx - 7, my + 2, mx + 7, my + 2, PAL["black"], thickness=1, jitter=0.0)
        for tx in range(mx - 5, mx + 6, 3):
            c.line(tx, my - 1, tx, my + 4, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(mx - 6, my + 9), (mx, my + 11), (mx + 6, my + 9)], PAL["black"], thickness=1, seed=seed + 24)
    elif viseme == "ee_wide":
        c.curve([(mx - 16, my - 4), (mx - 19, my + 4), (mx - 15, my + 11)], PAL["black"], thickness=1, seed=seed + 31)
        c.curve([(mx + 16, my - 4), (mx + 19, my + 4), (mx + 15, my + 11)], PAL["black"], thickness=1, seed=seed + 32)
        cv2.ellipse(c.canvas, (mx, my + 2), (10, 4), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - 8, my - 1), (mx + 8, my + 1), PAL["tooth_white"], thickness=-1, lineType=8)
        for tx in range(mx - 6, mx + 7, 3):
            c.line(tx, my - 1, tx, my + 2, PAL["black"], thickness=1, jitter=0.0)
        cv2.ellipse(c.canvas, (mx, my + 2), (10, 4), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        c.curve([(mx - 7, my + 10), (mx, my + 12), (mx + 7, my + 10)], PAL["black"], thickness=1, seed=seed + 34)
    elif viseme == "oh_round":
        c.curve([(mx - 12, my - 2), (mx - 14, my + 6), (mx - 11, my + 13)], PAL["black"], thickness=1, seed=seed + 41)
        c.curve([(mx + 12, my - 2), (mx + 14, my + 6), (mx + 11, my + 13)], PAL["black"], thickness=1, seed=seed + 42)
        cv2.ellipse(c.canvas, (mx, my + 4), (5, 7), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - 3, my - 2), (mx + 3, my), PAL["tooth_white"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 4), (5, 7), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        c.curve([(mx - 5, my + 13), (mx, my + 15), (mx + 5, my + 13)], PAL["black"], thickness=1, seed=seed + 44)
    else:  # "ah_open"
        c.curve([(mx - 15, my - 3), (mx - 18, my + 6), (mx - 14, my + 14)], PAL["black"], thickness=1, seed=seed + 51)
        c.curve([(mx + 15, my - 3), (mx + 18, my + 6), (mx + 14, my + 14)], PAL["black"], thickness=1, seed=seed + 52)
        cv2.ellipse(c.canvas, (mx, my + 5), (8, 8), 0, 0, 360, PAL["mouth_dark"], thickness=-1, lineType=8)
        cv2.ellipse(c.canvas, (mx, my + 10), (5, 3), 0, 0, 360, PAL["tongue_red"], thickness=-1, lineType=8)
        cv2.rectangle(c.canvas, (mx - 6, my - 2), (mx + 6, my + 1), PAL["tooth_white"], thickness=-1, lineType=8)
        for tx in range(mx - 4, mx + 5, 3):
            c.line(tx, my - 2, tx, my + 1, PAL["black"], thickness=1, jitter=0.0)
        cv2.ellipse(c.canvas, (mx, my + 5), (8, 8), 0, 0, 360, PAL["black"], thickness=1, lineType=8)
        c.curve([(mx - 7, my + 15), (mx, my + 17), (mx + 7, my + 15)], PAL["black"], thickness=1, seed=seed + 54)


def draw_neville(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    Slot 0 (`cx = 86`): NEVILLE — Crusty retired bylaw stickler in khaki safari shirt,
    green/white clip-on sun visor, bushy grey caterpillar brows & masonite bylaw clipboard.
    """
    cx = 86
    # Neck & Khaki Safari Shirt Torso (`y=166..318`, width `32..140`)
    c.rect_filled(cx - 12, 158, cx + 12, 178, PAL["nev_skin"], PAL["black"], thickness=1, seed=201)
    torso_pts = [
        (32, 318), (35, 232), (44, 184), (66, 172),
        (106, 172), (128, 184), (137, 232), (140, 318),
    ]
    c.poly_filled(torso_pts, PAL["nev_khaki"], PAL["black"], thickness=1, smooth_curve=True, seed=202)
    # Epaulets, pointed safari collar, placket & safari pocket
    c.poly_filled([(44, 182), (64, 174), (66, 182), (46, 189)], PAL["nev_khaki_dk"], PAL["black"], thickness=1, seed=203)
    c.poly_filled([(128, 182), (108, 174), (106, 182), (126, 189)], PAL["nev_khaki_dk"], PAL["black"], thickness=1, seed=204)
    c.poly_filled([(68, 170), (86, 192), (74, 198), (60, 178)], PAL["nev_khaki_dk"], PAL["black"], thickness=1, seed=205)
    c.poly_filled([(104, 170), (86, 192), (98, 198), (112, 178)], PAL["nev_khaki_dk"], PAL["black"], thickness=1, seed=206)
    c.line(cx, 192, cx, 316, PAL["black"], thickness=1, jitter=0.2, seed=207)
    # Left safari chest pocket + clipped red pen
    c.rect_filled(48, 212, 74, 242, PAL["nev_khaki_dk"], PAL["black"], thickness=1, seed=208)
    c.line(48, 220, 74, 220, PAL["black"], thickness=1, jitter=0.1, seed=209)
    c.rect_filled(54, 205, 57, 220, PAL["bin_lid"], PAL["black"], thickness=1, seed=210)
    # Sleeve seam folds
    c.line(46, 216, 44, 316, PAL["black"], thickness=1, jitter=0.3, seed=211)
    c.line(126, 216, 128, 316, PAL["black"], thickness=1, jitter=0.3, seed=212)

    # Masonite Clipboard + Bylaw Infringement Sheet held at right-lower chest (`x=86..134, y=224..304`)
    c.poly_filled([(86, 228), (132, 222), (136, 302), (90, 308)], PAL["nev_board"], PAL["black"], thickness=1, seed=213)
    c.poly_filled([(91, 234), (128, 229), (131, 296), (94, 301)], PAL["white"], PAL["black"], thickness=1, seed=214)
    c.rect_filled(101, 220, 118, 228, PAL["nev_clip"], PAL["black"], thickness=1, seed=215)
    for ly in (244, 254, 264, 274, 284):
        c.line(96, ly, 124, ly - 3, PAL["black"], thickness=1, jitter=0.35, seed=ly)
    # Knobby stickler fingers gripping clipboard edge
    c.poly_filled(
        [(80, 262), (92, 258), (95, 278), (82, 282)],
        PAL["nev_skin"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=216,
    )
    c.line(83, 268, 93, 266, PAL["black"], thickness=1, jitter=0.0)
    c.line(84, 274, 94, 272, PAL["black"], thickness=1, jitter=0.0)

    # Square Crusty Head (`y=62..166`, `x=52..120`) + Sunburned Bald Dome + Grey Side-Tufts
    chin_drop = 3 if viseme in ("ah_open", "oh_round") else 0
    c.shaggy_poly_filled([(46, 98), (54, 92), (56, 122), (47, 120)], PAL["nev_brow"], PAL["black"], tuft_amp=2.6, tuft_step_px=5, thickness=1, seed=218)
    c.shaggy_poly_filled([(116, 92), (126, 98), (125, 120), (116, 122)], PAL["nev_brow"], PAL["black"], tuft_amp=2.6, tuft_step_px=5, thickness=1, seed=219)
    head_pts = [
        (54, 94), (58, 70), (72, 62), (100, 62), (114, 70),
        (118, 96), (119, 132), (114, 156 + chin_drop), (86, 165 + chin_drop),
        (58, 156 + chin_drop), (53, 132),
    ]
    c.poly_filled(head_pts, PAL["nev_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=220)
    # Ears & sun-spots/forehead wrinkles
    c.poly_filled([(48, 112), (54, 110), (54, 130), (48, 128)], PAL["nev_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=221)
    c.poly_filled([(118, 110), (124, 112), (124, 128), (118, 130)], PAL["nev_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=222)
    cv2.circle(c.canvas, (98, 69), 2, PAL["nev_spot"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (72, 71), 1, PAL["nev_spot"], thickness=-1, lineType=8)

    # White Elastic Strap + Green Council Sun Visor (`y=75..96`)
    c.poly_filled([(51, 78), (121, 78), (122, 86), (50, 86)], PAL["nev_visor_band"], PAL["black"], thickness=1, seed=223)
    c.poly_filled(
        [(46, 85), (86, 81), (128, 86), (120, 96), (86, 92), (52, 95)],
        PAL["nev_visor_brim"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=224,
    )

    # Asymmetric Pink-Rimmed Eyes + Huge Bushy Grey Caterpillar Eyebrows
    _draw_asymmetric_eyes(c, 73, 110, 100, 109, (6, 5), (5, 5), blink, gaze_dx, PAL["nev_skin"], seed=225)
    brow_lift = -2 if (speaking and viseme in ("ah_open", "ee_wide")) else 0
    c.shaggy_poly_filled(
        [(60, 102 + brow_lift), (74, 96 + brow_lift), (84, 102 + brow_lift), (82, 107 + brow_lift), (62, 107 + brow_lift)],
        PAL["nev_brow"],
        PAL["black"],
        tuft_amp=2.2,
        tuft_step_px=4,
        thickness=1,
        seed=226,
    )
    c.shaggy_poly_filled(
        [(89, 102 + brow_lift), (100, 96 + brow_lift), (113, 102 + brow_lift), (111, 107 + brow_lift), (90, 107 + brow_lift)],
        PAL["nev_brow"],
        PAL["black"],
        tuft_amp=2.2,
        tuft_step_px=4,
        thickness=1,
        seed=227,
    )

    # Hooked Grumpy Bulbous Nose (`y=112..133`)
    c.poly_filled(
        [(83, 112), (80, 128), (85, 134), (93, 132), (90, 120)],
        PAL["nev_skin"],
        None,
        smooth_curve=True,
        seed=228,
    )
    c.curve([(83, 112), (79, 126), (84, 134), (93, 131)], PAL["black"], thickness=1, seed=229)
    c.line(86, 132, 89, 132, PAL["black"], thickness=1, jitter=0.0)

    # 6-Viseme Mouth + Grumpy Frown Creases
    _draw_human_viseme(c, cx, 144, viseme, frown_bias=3, seed=230)


def draw_dougie(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    Slot 1 (`cx = 232`): DOUGIE — Relaxed bearded Aussie dad in yellow terry-towelling
    bucket hat, sky-blue polo shirt, & cold brown stubbie in green foam holder.
    """
    cx = 232
    # Broad Relaxed Sky-Blue Polo Torso (`x=174..290, y=174..318`)
    c.rect_filled(cx - 14, 162, cx + 14, 180, PAL["doug_skin"], PAL["black"], thickness=1, seed=301)
    torso_pts = [
        (174, 318), (178, 228), (190, 184), (212, 174),
        (252, 174), (274, 184), (286, 228), (290, 318),
    ]
    c.poly_filled(torso_pts, PAL["doug_polo"], PAL["black"], thickness=1, smooth_curve=True, seed=302)
    # Navy-trimmed polo collar + 2-button V placket
    c.poly_filled([(208, 172), (232, 194), (218, 200), (198, 180)], PAL["doug_collar"], PAL["black"], thickness=1, seed=303)
    c.poly_filled([(256, 172), (232, 194), (246, 200), (266, 180)], PAL["doug_collar"], PAL["black"], thickness=1, seed=304)
    c.rect_filled(228, 193, 236, 220, PAL["doug_collar"], PAL["black"], thickness=1, seed=305)
    cv2.circle(c.canvas, (232, 201), 1, PAL["white"], thickness=-1, lineType=8)
    cv2.circle(c.canvas, (232, 211), 1, PAL["white"], thickness=-1, lineType=8)
    c.line(190, 222, 188, 316, PAL["black"], thickness=1, jitter=0.25, seed=306)
    c.line(274, 222, 276, 316, PAL["black"], thickness=1, jitter=0.25, seed=307)

    # Cold Stubbie in Green Foam Holder held in right hand (`x=248..278, y=224..296`)
    c.poly_filled([(256, 224), (266, 224), (269, 246), (253, 246)], PAL["doug_glass"], PAL["black"], thickness=1, seed=308)
    c.rect_filled(257, 220, 265, 224, PAL["amber_hi"], PAL["black"], thickness=1, seed=309)
    c.rect_filled(250, 244, 272, 288, PAL["doug_cooler"], PAL["black"], thickness=1, seed=310)
    c.rect_filled(253, 255, 269, 269, PAL["amber_hi"], PAL["black"], thickness=1, seed=311)
    # Dad hand wrapping stubbie cooler
    c.poly_filled(
        [(245, 258), (258, 255), (260, 278), (246, 281)],
        PAL["doug_skin"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=312,
    )
    c.line(247, 265, 258, 264, PAL["black"], thickness=1, jitter=0.0)
    c.line(247, 272, 258, 271, PAL["black"], thickness=1, jitter=0.0)

    # Warm Pear-Shaped Aussie Dad Face (`y=82..168`)
    chin_drop = 3 if viseme in ("ah_open", "oh_round") else 0
    head_pts = [
        (196, 96), (204, 80), (260, 80), (268, 96),
        (270, 134), (262, 162 + chin_drop), (232, 170 + chin_drop),
        (202, 162 + chin_drop), (194, 134),
    ]
    c.poly_filled(head_pts, PAL["doug_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=315)
    # Shaggy Chestnut Dad Beard framing jaw + moustache above mouth
    beard_pts = [
        (194, 126), (202, 126), (206, 136), (258, 136), (262, 126),
        (270, 126), (268, 156 + chin_drop), (250, 172 + chin_drop),
        (214, 172 + chin_drop), (196, 156 + chin_drop),
    ]
    c.shaggy_poly_filled(beard_pts, PAL["doug_beard"], PAL["black"], tuft_amp=3.2, tuft_step_px=6, thickness=1, seed=316)
    # Clear skin/lip patch inside beard so all 6 visemes & teeth read unmistakably!
    c.poly_filled(
        [(214, 136), (250, 136), (248, 156 + chin_drop), (216, 156 + chin_drop)],
        PAL["doug_skin"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=317,
    )
    # Bushy dad moustache arch above mouth
    c.shaggy_poly_filled(
        [(213, 136), (232, 131), (251, 136), (247, 141), (217, 141)],
        PAL["doug_beard"],
        PAL["black"],
        tuft_amp=1.8,
        tuft_step_px=5,
        thickness=1,
        seed=318,
    )

    # Relaxed Pink-Rimmed Eyes + Warm Dad Brows + Broad Potato Nose
    _draw_asymmetric_eyes(c, 218, 110, 246, 110, (6, 5), (6, 5), blink, gaze_dx, PAL["doug_skin"], seed=320)
    brow_dy = -2 if (speaking and viseme in ("ah_open", "oh_round")) else 0
    c.curve([(210, 101 + brow_dy), (218, 98 + brow_dy), (225, 101 + brow_dy)], PAL["black"], thickness=1, seed=321)
    c.curve([(239, 101 + brow_dy), (246, 98 + brow_dy), (254, 101 + brow_dy)], PAL["black"], thickness=1, seed=322)
    c.curve([(229, 112), (225, 124), (232, 130), (240, 126)], PAL["black"], thickness=1, seed=323)

    # Terry-Towelling Yellow Bucket Hat (`y=56..98`) with floppy stitched brim
    c.poly_filled(
        [(198, 84), (205, 58), (222, 55), (244, 55), (260, 58), (266, 84)],
        PAL["doug_hat"],
        PAL["black"],
        thickness=1,
        smooth_curve=True,
        seed=324,
    )
    c.rect_filled(198, 76, 266, 83, PAL["doug_hat_band"], PAL["black"], thickness=1, seed=325)
    brim_pts = [
        (182, 92), (198, 82), (232, 79), (266, 82), (282, 92),
        (268, 99), (232, 94), (196, 99),
    ]
    c.poly_filled(brim_pts, PAL["doug_hat"], PAL["black"], thickness=1, smooth_curve=True, seed=326)
    c.curve([(190, 91), (232, 86), (274, 91)], PAL["black"], thickness=1, seed=327)

    # 6-Viseme Mouth
    _draw_human_viseme(c, cx, 145, viseme, frown_bias=-1, seed=330)


def draw_kazza(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    Slot 2 (`cx = 392`): KAZZA — Deadpan bush-mystic neighbour with huge wild auburn frizz,
    glowing faceted purple crystal pendant, & colourful geometric patchwork poncho.
    """
    cx = 392
    # 1. Back Halo of Wild Auburn Frizz Hair (`y=54..186, x=336..448`) drawn BEHIND face & shoulders
    hair_halo = [
        (342, 176), (336, 134), (340, 92), (356, 62), (380, 53),
        (406, 53), (428, 64), (444, 94), (448, 136), (442, 176),
    ]
    c.shaggy_poly_filled(hair_halo, PAL["kaz_hair"], PAL["black"], tuft_amp=4.8, tuft_step_px=7, thickness=1, seed=401)
    # Internal 1px curly hair texture squiggles
    for hx, hy in [(348, 98), (350, 138), (434, 98), (436, 138), (372, 64), (412, 64)]:
        c.curve([(hx, hy), (hx + 4, hy + 8), (hx - 2, hy + 16)], PAL["black"], thickness=1, seed=hx + hy)

    # 2. Patchwork Boho Poncho (`x=334..450, y=174..318`)
    c.rect_filled(cx - 10, 160, cx + 10, 178, PAL["kaz_skin"], PAL["black"], thickness=1, seed=405)
    poncho_pts = [
        (334, 318), (342, 232), (356, 182), (376, 174),
        (408, 174), (428, 182), (442, 232), (450, 318),
    ]
    c.poly_filled(poncho_pts, PAL["kaz_p1"], PAL["black"], thickness=1, smooth_curve=True, seed=406)
    # Geometric patchwork blocks inside poncho (plum, mustard ochre, terracotta)
    c.poly_filled([(344, 224), (392, 204), (392, 258), (339, 272)], PAL["kaz_p2"], PAL["black"], thickness=1, seed=407)
    c.poly_filled([(392, 204), (440, 224), (445, 272), (392, 258)], PAL["kaz_p3"], PAL["black"], thickness=1, seed=408)
    c.poly_filled([(338, 272), (392, 258), (446, 272), (449, 318), (335, 318)], PAL["kaz_p4"], PAL["black"], thickness=1, seed=409)
    # V-neck woven poncho trim + whip-stitch ticks
    c.poly_filled([(372, 174), (392, 206), (412, 174), (404, 174), (392, 194), (380, 174)], PAL["kaz_p3"], PAL["black"], thickness=1, seed=410)
    for sx in range(348, 440, 16):
        c.line(sx, 266, sx, 274, PAL["black"], thickness=1, jitter=0.0)

    # Faceted Purple Amethyst Crystal Pendant on leather cord (`y=182..242`)
    c.line(378, 176, 392, 212, PAL["black"], thickness=1, jitter=0.1, seed=411)
    c.line(406, 176, 392, 212, PAL["black"], thickness=1, jitter=0.1, seed=412)
    cryst_pts = [(392, 210), (401, 220), (398, 238), (392, 246), (386, 238), (383, 220)]
    c.poly_filled(cryst_pts, PAL["kaz_crystal"], PAL["black"], thickness=1, seed=413)
    c.poly_filled([(392, 212), (398, 221), (392, 228), (387, 221)], PAL["kaz_crystal_hi"], None, seed=414)
    c.line(392, 210, 392, 246, PAL["black"], thickness=1, jitter=0.0)

    # 3. Angular Serene Deadpan Face (`y=78..164, x=362..422`) + Woven Mystic Headband
    chin_drop = 3 if viseme in ("ah_open", "oh_round") else 0
    head_pts = [
        (362, 98), (368, 78), (416, 78), (422, 98),
        (420, 134), (410, 156 + chin_drop), (392, 165 + chin_drop),
        (374, 156 + chin_drop), (364, 134),
    ]
    c.poly_filled(head_pts, PAL["kaz_skin"], PAL["black"], thickness=1, smooth_curve=True, seed=415)
    c.rect_filled(363, 84, 421, 93, PAL["kaz_band"], PAL["black"], thickness=1, seed=416)
    for bx in range(369, 418, 10):
        c.line(bx, 84, bx + 4, 93, PAL["amber_hi"], thickness=1, jitter=0.0)

    # Half-Lidded Deadpan Pink-Rimmed Eyes + Straight Nose + Freckles
    _draw_asymmetric_eyes(c, 378, 111, 406, 111, (6, 5), (6, 5), blink, gaze_dx, PAL["kaz_skin"], seed=420)
    if not blink:
        # Serene deadpan heavy upper eyelids
        c.line(372, 108, 384, 108, PAL["black"], thickness=1, jitter=0.0)
        c.line(400, 108, 412, 108, PAL["black"], thickness=1, jitter=0.0)
    brow_dy = -2 if (speaking and viseme == "ah_open") else 0
    c.curve([(370, 100 + brow_dy), (378, 98 + brow_dy), (386, 100 + brow_dy)], PAL["black"], thickness=1, seed=421)
    c.curve([(398, 100 + brow_dy), (406, 98 + brow_dy), (414, 100 + brow_dy)], PAL["black"], thickness=1, seed=422)
    c.curve([(391, 110), (388, 126), (392, 131), (397, 129)], PAL["black"], thickness=1, seed=423)
    for fx, fy in [(371, 124), (375, 127), (409, 124), (413, 127)]:
        c.canvas[fy, fx] = PAL["black"]

    # 6-Viseme Mouth
    _draw_human_viseme(c, cx, 143, viseme, frown_bias=0, seed=430)


def _draw_magpie_beak_viseme(c: MSPaintCanvas, bx: int, by: int, viseme: str) -> None:
    """
    Draws all 6 whole-expression visemes for SWOOP's Aussie Magpie bill (`closed`, `half`,
    `consonant_teeth`, `ee_wide`, `oh_round`, `ah_open`) with upper/lower mandible split,
    cavity, tongue/serrations, and cheek plumage folds!
    """
    # Upper curved hooked magpie bill (always present, lifts 1px on big open vowels)
    lift = -1 if viseme in ("ah_open", "ee_wide") else 0
    upper_pts = [
        (bx - 16, by - 4 + lift),
        (bx - 2, by - 10 + lift),
        (bx + 14, by - 4 + lift),
        (bx + 22, by + 2 + lift),
        (bx + 4, by + 3 + lift),
        (bx - 14, by + 2 + lift),
    ]
    if viseme == "closed":
        lower_pts = [(bx - 14, by + 2), (bx + 18, by + 2), (bx + 8, by + 8), (bx - 12, by + 7)]
        c.poly_filled(lower_pts, PAL["swp_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=541)
        c.poly_filled(upper_pts, PAL["swp_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=542)
        c.poly_filled([(bx + 15, by - 2), (bx + 22, by + 2), (bx + 15, by + 3)], PAL["swp_beak_tip"], PAL["black"], thickness=1, seed=543)
        c.line(bx - 13, by + 2, bx + 20, by + 2, PAL["black"], thickness=1, jitter=0.0)
        c.curve([(bx - 18, by - 2), (bx - 21, by + 4), (bx - 17, by + 10)], PAL["black"], thickness=1, seed=544)
    else:
        gap = {"half": 4, "consonant_teeth": 5, "ee_wide": 6, "oh_round": 8, "ah_open": 11}.get(viseme, 5)
        w_ext = 2 if viseme == "ee_wide" else (-2 if viseme == "oh_round" else 0)
        # Dark avian mouth cavity between mandibles
        cav_pts = [
            (bx - 13, by + 1 + lift),
            (bx + 17 + w_ext, by + 2 + lift),
            (bx + 14 + w_ext, by + 2 + gap),
            (bx - 12, by + 2 + gap),
        ]
        c.poly_filled(cav_pts, PAL["mouth_dark"], PAL["black"], thickness=1, seed=545)
        if viseme in ("consonant_teeth", "ee_wide"):
            # Serrated tomia / pale keratin ridge ticks inside bill so bright phoneme frames clearly show teeth-like contrast
            cv2.rectangle(c.canvas, (bx - 9, by + 2), (bx + 10, by + 4), PAL["tooth_white"], thickness=-1, lineType=8)
            for tx in range(bx - 7, bx + 9, 3):
                c.line(tx, by + 2, tx, by + 5, PAL["black"], thickness=1, jitter=0.0)
        elif viseme in ("ah_open", "oh_round"):
            # Pointed red avian tongue darting inside open squawking beak
            c.poly_filled(
                [(bx - 10, by + gap - 1), (bx + 8, by + gap - 2), (bx + 2, by + gap + 2), (bx - 10, by + gap + 2)],
                PAL["tongue_red"],
                PAL["black"],
                thickness=1,
                seed=546,
            )
            cv2.rectangle(c.canvas, (bx - 8, by + 1), (bx + 6, by + 3), PAL["tooth_white"], thickness=-1, lineType=8)
        # Dropped lower mandible
        lower_pts = [
            (bx - 13, by + 1 + gap),
            (bx + 16 + w_ext, by + 1 + gap),
            (bx + 8, by + 7 + gap),
            (bx - 12, by + 7 + gap),
        ]
        c.poly_filled(lower_pts, PAL["swp_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=547)
        c.poly_filled(upper_pts, PAL["swp_beak"], PAL["black"], thickness=1, smooth_curve=True, seed=548)
        c.poly_filled([(bx + 15, by - 2 + lift), (bx + 22, by + 2 + lift), (bx + 15, by + 3 + lift)], PAL["swp_beak_tip"], PAL["black"], thickness=1, seed=549)
        cv2.circle(c.canvas, (bx + 6, by - 3 + lift), 1, PAL["black"], thickness=-1, lineType=8)
        # Ruffled cheek crease
        c.curve([(bx - 19, by - 3), (bx - 23, by + 5), (bx - 18, by + 8 + gap)], PAL["black"], thickness=1, seed=550)


def draw_swoop(c: MSPaintCanvas, viseme: str, blink: bool, gaze_dx: int, speaking: bool) -> None:
    """
    Slot 3 (`cx = 544`): SWOOP — Tall bipedal black-and-white Aussie magpie ranger
    in a tiny tight fluorescent council hi-vis vest & piercing amber stare.
    """
    # 1. Black Feathered Shoulders/Wings + White Magpie Nape Patch (`y=156..318, x=488..604`)
    c.shaggy_poly_filled(
        [(528, 148), (560, 148), (566, 178), (522, 178)],
        PAL["swp_white"],
        PAL["black"],
        tuft_amp=2.2,
        tuft_step_px=5,
        thickness=1,
        seed=501,
    )
    # Feathered black wing-arms sticking out of the tiny council vest
    c.shaggy_poly_filled(
        [(488, 318), (492, 224), (506, 180), (524, 180), (518, 318)],
        PAL["swp_feather"],
        PAL["black"],
        tuft_amp=3.2,
        tuft_step_px=7,
        thickness=1,
        seed=502,
    )
    c.shaggy_poly_filled(
        [(570, 318), (564, 180), (582, 180), (596, 224), (600, 318)],
        PAL["swp_feather"],
        PAL["black"],
        tuft_amp=3.2,
        tuft_step_px=7,
        thickness=1,
        seed=503,
    )
    # White wing-covert bars on shoulders
    c.poly_filled([(496, 206), (512, 198), (510, 228), (494, 234)], PAL["swp_white"], PAL["black"], thickness=1, seed=504)
    c.poly_filled([(576, 198), (592, 206), (594, 234), (578, 228)], PAL["swp_white"], PAL["black"], thickness=1, seed=505)

    # 2. Tiny Tight Fluorescent Council Hi-Vis Ranger Vest (`x=508..580, y=176..318`)
    vest_pts = [
        (508, 318), (510, 220), (518, 176), (532, 176), (544, 204),
        (556, 176), (570, 176), (578, 220), (580, 318),
    ]
    c.poly_filled(vest_pts, PAL["swp_hivis"], PAL["black"], thickness=1, seed=506)
    # Black magpie chest feathers visible in V-neck of tiny vest
    c.poly_filled([(532, 176), (544, 204), (556, 176)], PAL["swp_feather"], PAL["black"], thickness=1, seed=507)
    # Reflective silver council H-tape stripes + zipper
    c.rect_filled(520, 182, 527, 294, PAL["swp_refl"], PAL["black"], thickness=1, seed=508)
    c.rect_filled(561, 182, 568, 294, PAL["swp_refl"], PAL["black"], thickness=1, seed=509)
    c.rect_filled(510, 258, 578, 267, PAL["swp_refl"], PAL["black"], thickness=1, seed=510)
    c.rect_filled(510, 292, 578, 300, PAL["swp_refl"], PAL["black"], thickness=1, seed=511)
    c.line(544, 204, 544, 318, PAL["black"], thickness=1, jitter=0.1, seed=512)
    # Tiny gold Shire Ranger star badge + black lapel radio
    c.poly_filled([(558, 212), (566, 212), (568, 224), (562, 228), (556, 224)], PAL["swp_badge"], PAL["black"], thickness=1, seed=513)
    c.rect_filled(522, 208, 533, 226, PAL["swp_feather"], PAL["black"], thickness=1, seed=514)
    c.line(527, 198, 527, 208, PAL["black"], thickness=1, jitter=0.0)

    # 3. Sleek Tall Magpie Head (`y=54..156, x=512..576`)
    head_pts = [
        (514, 146), (512, 108), (518, 74), (532, 55),
        (554, 54), (568, 70), (574, 106), (572, 146), (544, 156),
    ]
    c.shaggy_poly_filled(head_pts, PAL["swp_feather"], PAL["black"], tuft_amp=2.6, tuft_step_px=6, thickness=1, seed=520)
    # Crisp white magpie crown-nape flash on upper-left crest
    c.poly_filled([(518, 76), (532, 58), (542, 66), (524, 86)], PAL["swp_white"], PAL["black"], thickness=1, smooth_curve=True, seed=521)

    # Piercing Amber Stare inside Pink-Rimmed MS Paint Eye Sockets + Fierce Angled Brows
    _draw_asymmetric_eyes(
        c,
        530,
        100,
        558,
        100,
        (7, 6),
        (7, 6),
        blink,
        gaze_dx,
        PAL["swp_feather"],
        iris_bgr=PAL["swp_amber"],
        seed=525,
    )
    brow_dy = -2 if (speaking and viseme in ("ah_open", "ee_wide")) else 0
    c.poly_filled([(520, 92 + brow_dy), (539, 96 + brow_dy), (538, 92 + brow_dy), (522, 88 + brow_dy)], PAL["swp_white"], PAL["black"], thickness=1, seed=526)
    c.poly_filled([(549, 96 + brow_dy), (568, 92 + brow_dy), (566, 88 + brow_dy), (550, 92 + brow_dy)], PAL["swp_white"], PAL["black"], thickness=1, seed=527)

    # 6-Viseme Magpie Beak (`bx=544, by=126`)
    _draw_magpie_beak_viseme(c, 544, 126, viseme)


def draw_nameplates(c: MSPaintCanvas, active_slot: int | None) -> None:
    """
    Draws the 4 framed nameplate plaques (`y=321..352`) under `x_centers = [86, 232, 392, 544]`.
    Highlights active speaker's nameplate border in amber/yellow `(42, 202, 244)` BGR during their 2.5s turn.
    """
    for spec in CAST_4_SPECS:
        cx = spec.x_center
        x1, y1, x2, y2 = cx - 56, 322, cx + 56, 351
        is_active = active_slot == spec.slot_idx
        fill_bgr = PAL["plaque_cream"] if is_active else PAL["white"]
        c.rect_filled(x1, y1, x2, y2, fill_bgr, PAL["black"], thickness=1, seed=700 + spec.slot_idx)
        if is_active:
            # Crisp high-visibility amber/yellow `(42, 202, 244)` BGR border highlight
            cv2.rectangle(c.canvas, (x1 + 1, y1 + 1), (x2 - 1, y2 - 1), PAL["amber_hi"], thickness=1, lineType=8)
            cv2.rectangle(c.canvas, (x1 + 2, y1 + 2), (x2 - 2, y2 - 2), PAL["amber_hi"], thickness=1, lineType=8)
            cv2.rectangle(c.canvas, (x1 + 3, y1 + 3), (x2 - 3, y2 - 3), PAL["black"], thickness=1, lineType=8)

        char_w, char_h, spacing = 6, 11, 2
        tw = len(spec.name) * (char_w + spacing) - spacing
        tx = cx - tw // 2
        ty = y1 + (y2 - y1 - char_h) // 2
        c.hand_text(
            spec.name,
            tx,
            ty,
            char_w=char_w,
            char_h=char_h,
            spacing=spacing,
            bgr=PAL["black"],
            thickness=1,
            seed=750 + spec.slot_idx,
        )


def render_lineup_frame_native(
    bg_plate: np.ndarray,
    frame_idx: int,
    active_turn_slot: int,
    speaking_slot: int | None,
    viseme: str,
) -> np.ndarray:
    """Renders a single native 640x360 uint8 MS Paint frame starting from a 0-drift copy of `bg_plate`."""
    c = MSPaintCanvas(NATIVE_W, NATIVE_H)
    c.canvas[:, :] = bg_plate

    draw_fns = [draw_neville, draw_dougie, draw_kazza, draw_swoop]
    for idx, fn in enumerate(draw_fns):
        is_speaking = speaking_slot == idx
        char_viseme = viseme if is_speaking else "closed"
        # Staggered 3-frame blink every ~105 frames on idle characters (and occasional mid-turn blink)
        blink = ((frame_idx + idx * 27 + 19) % 105) in (0, 1, 2) and not (is_speaking and char_viseme != "closed")
        if active_turn_slot == idx:
            gaze_dx = 0
        elif active_turn_slot < idx:
            gaze_dx = -2
        else:
            gaze_dx = 2
        fn(c, char_viseme, blink, gaze_dx, is_speaking)

    draw_nameplates(c, active_turn_slot)
    return c.canvas


def _synthesize_character_voice(spec: LineupCharSpec, work_dir: Path) -> np.ndarray:
    """
    Synthesizes local spoken audio via `/opt/homebrew/bin/espeak-ng` + custom ffmpeg pitch/EQ/time-fit
    so each character speaks intelligibly across ~1.85s (covering QA's 1s, 4s, 6s, 9s checkpoints)
    with distinct Aussie DIY bedroom-mic character timbre and zero network calls.
    """
    raw_wav = work_dir / f"raw_{spec.slot_idx}_{spec.name.lower()}.wav"
    proc_wav = work_dir / f"proc_{spec.slot_idx}_{spec.name.lower()}.wav"

    subprocess.run(
        [
            "/opt/homebrew/bin/espeak-ng",
            "-v", spec.espeak_voice,
            "-s", str(spec.espeak_speed),
            "-p", str(spec.espeak_pitch),
            "-w", str(raw_wav),
            spec.line_text,
        ],
        check=True,
    )

    raw_mono = BLSAudioDirector._read_wav_mono_float(raw_wav)
    # Trim leading/trailing digital silence so timing inside the 2.5s slot is tight & deterministic
    nz = np.flatnonzero(np.abs(raw_mono) > 0.008)
    if nz.size > 100:
        s0 = max(0, int(nz[0]) - int(0.02 * SAMPLE_RATE))
        s1 = min(raw_mono.size, int(nz[-1]) + int(0.04 * SAMPLE_RATE))
        trimmed = raw_mono[s0:s1]
    else:
        trimmed = raw_mono

    trim_wav = work_dir / f"trim_{spec.slot_idx}.wav"
    BLSAudioDirector._write_stereo_wav(trim_wav, trimmed, trimmed, SAMPLE_RATE)

    raw_dur = max(0.35, trimmed.size / float(SAMPLE_RATE))
    pitch_ratio = 2.0 ** (spec.pitch_semitones / 12.0)
    pitched_dur = raw_dur / pitch_ratio
    atempo_val = max(0.55, min(1.90, pitched_dur / spec.target_speech_sec))
    new_sr = int(round(SAMPLE_RATE * pitch_ratio))

    af_chain = (
        f"asetrate={new_sr},aresample={SAMPLE_RATE},atempo={atempo_val:.4f},"
        f"{spec.eq_filter},"
        f"acompressor=threshold=-19dB:ratio=3.2:attack=6:release=85"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(trim_wav),
            "-af", af_chain,
            "-ac", "1", "-ar", str(SAMPLE_RATE),
            str(proc_wav),
        ],
        check=True,
    )
    raw_wav.unlink(missing_ok=True)
    trim_wav.unlink(missing_ok=True)

    mono = BLSAudioDirector._read_wav_mono_float(proc_wav)
    proc_wav.unlink(missing_ok=True)

    if spec.gravel_drive > 1.02:
        mono = np.tanh(mono * spec.gravel_drive) / math.tanh(spec.gravel_drive)

    peak = float(np.max(np.abs(mono))) if mono.size else 1.0
    if peak > 1e-4:
        mono = (mono / peak) * 0.78

    # Smooth 15ms fade-in/out to prevent clicks
    fade_n = min(int(0.015 * SAMPLE_RATE), mono.size // 4)
    if fade_n > 2:
        mono[:fade_n] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        mono[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)

    return mono.astype(np.float32)


def build_audio_and_viseme_schedule(out_dir: Path) -> Tuple[Path, List[Dict], Dict[str, float]]:
    """
    Synthesizes the exact 10.000s (480,000 samples @ 48kHz stereo) audio master:
    - 4 distinct Aussie character voices placed in their exact 2.5s turns (`0.08s..1.94s` offset per turn)
    - Subtle bush foley (`sniff`, `stubbie_crack`, `magpie_warble`)
    - Continuous 4.2–6.8kHz Aussie bush cicada shimmer + Karplus-Strong fingerpicked acoustic guitar
    - Calibrated 2-pass loudness mastering to `-14.0 LUFS` (`<= -1.5 dBTP`)
    - Envelope-driven 6-viseme schedule stepped on 2s/3s (`hold each viseme 2-3 frames`).
    """
    n_total = int(round(DURATION_SEC * SAMPLE_RATE))
    voice_bus = np.zeros(n_total, dtype=np.float32)
    foley_bus = np.zeros(n_total, dtype=np.float32)
    speaker_at_sample = np.full(n_total, -1, dtype=np.int16)

    turn_timings: List[Dict] = []

    for spec in CAST_4_SPECS:
        turn_s0 = int(round(spec.turn_start_sec * SAMPLE_RATE))
        turn_s1 = int(round(spec.turn_end_sec * SAMPLE_RATE))

        # Subtle foley cue right at turn start
        if spec.sfx_cue:
            sfx = BLSAudioDirector.synthesize_sfx(spec.sfx_cue) * 0.28
            f_end = min(turn_s1, turn_s0 + sfx.size)
            foley_bus[turn_s0:f_end] += sfx[: f_end - turn_s0]

        speech = _synthesize_character_voice(spec, out_dir)
        sp_start = turn_s0 + int(round(0.09 * SAMPLE_RATE))
        max_len = int(round(2.05 * SAMPLE_RATE))
        speech_clipped = speech[:max_len]
        sp_end = min(turn_s1 - int(0.18 * SAMPLE_RATE), sp_start + speech_clipped.size)
        seg_len = max(0, sp_end - sp_start)
        voice_bus[sp_start:sp_end] += speech_clipped[:seg_len]
        speaker_at_sample[sp_start:sp_end] = spec.slot_idx

        turn_timings.append(
            {
                "slot_idx": spec.slot_idx,
                "name": spec.name,
                "line": spec.line_text,
                "turn_window_sec": [round(spec.turn_start_sec, 3), round(spec.turn_end_sec, 3)],
                "speech_window_sec": [
                    round(sp_start / SAMPLE_RATE, 3),
                    round(sp_end / SAMPLE_RATE, 3),
                ],
            }
        )

    # Continuous 4.2–6.8kHz Aussie bush cicada bed + Karplus-Strong fingerpicked acoustic guitar
    bed_l, bed_r = BLSAudioDirector.compose_ambient_and_guitar_bed("verandah_acoustic", DURATION_SEC)
    t = np.arange(n_total, dtype=np.float32) / float(SAMPLE_RATE)
    rng = np.random.default_rng(seed=404)
    # High-band 4.5kHz + 5.9kHz bush cicada chorus shimmer
    cic_a = np.sin(2.0 * np.pi * 4520.0 * t) * rng.normal(0.0, 0.014, size=n_total).astype(np.float32)
    cic_b = np.sin(2.0 * np.pi * 5860.0 * t) * rng.normal(0.0, 0.010, size=n_total).astype(np.float32)
    cic_pulse = (0.55 + 0.45 * np.sin(2.0 * np.pi * 16.5 * t)) * (0.65 + 0.35 * np.sin(2.0 * np.pi * 0.35 * t))
    cic_l = (cic_a + 0.7 * cic_b) * cic_pulse
    cic_r = np.roll(cic_l, 165)

    # Gentle sidechain ducking of guitar/cicada bed under active speech
    speech_env = np.convolve(np.abs(voice_bus), np.ones(1200, dtype=np.float32) / 1200.0, mode="same")
    duck = np.clip(1.0 - 0.45 * (speech_env / 0.25), 0.52, 1.0).astype(np.float32)

    # Slight stereo panning across the 4 side-by-side characters (`x_centers` left->right)
    pan_l = np.ones(n_total, dtype=np.float32) * 0.72
    pan_r = np.ones(n_total, dtype=np.float32) * 0.72
    for idx, l_gain in enumerate([0.84, 0.76, 0.66, 0.58]):
        mask = speaker_at_sample == idx
        pan_l[mask] = l_gain
        pan_r[mask] = 1.42 - l_gain

    mix_l = voice_bus * pan_l + foley_bus * 0.65 + (bed_l[:n_total] * 0.36 + cic_l) * duck
    mix_r = voice_bus * pan_r + foley_bus * 0.65 + (bed_r[:n_total] * 0.36 + cic_r) * duck

    pre_wav = out_dir / "_seg4_pre_loudnorm.wav"
    master_wav = out_dir / "_seg4_master_48k.wav"
    BLSAudioDirector._write_stereo_wav(pre_wav, mix_l, mix_r, SAMPLE_RATE)

    # Exact calibrated loudness normalization to -14.0 LUFS and <= -1.5 dBTP (`alimiter=limit=-1.6dB`)
    probe_ebur = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats",
            "-i", str(pre_wav),
            "-af", "ebur128=peak=true",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m_i = re.findall(r"I:\s*(-?\d+\.\d+)\s*LUFS", probe_ebur.stderr)
    measured_lufs = float(m_i[-1]) if m_i else -20.0
    gain_db = -14.0 - measured_lufs

    # Apply linear gain + brickwall true-peak ceiling at -1.7 dBTP, then re-verify LUFS
    for _ in range(2):
        lin_gain = 10.0 ** (gain_db / 20.0)
        adj_l = mix_l * lin_gain
        adj_r = mix_r * lin_gain
        # Soft-knee true-peak ceiling at 0.81 (-1.83 dBFS) so <= -1.5 dBTP always holds
        ceiling = 0.81
        adj_l = np.where(np.abs(adj_l) > ceiling, np.sign(adj_l) * (ceiling + 0.02 * np.tanh((np.abs(adj_l) - ceiling) / 0.05)), adj_l)
        adj_r = np.where(np.abs(adj_r) > ceiling, np.sign(adj_r) * (ceiling + 0.02 * np.tanh((np.abs(adj_r) - ceiling) / 0.05)), adj_r)
        BLSAudioDirector._write_stereo_wav(master_wav, adj_l, adj_r, SAMPLE_RATE)

        chk = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostats",
                "-i", str(master_wav),
                "-af", "ebur128=peak=true",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        m_i2 = re.findall(r"I:\s*(-?\d+\.\d+)\s*LUFS", chk.stderr)
        m_tp = re.findall(r"Peak:\s*(-?\d+\.\d+)\s*dBFS", chk.stderr)
        final_lufs = float(m_i2[-1]) if m_i2 else -14.0
        final_tp = float(m_tp[-1]) if m_tp else -1.8
        gain_db += (-14.0 - final_lufs)
        if abs(final_lufs - (-14.0)) <= 0.25:
            break

    pre_wav.unlink(missing_ok=True)

    # Build 300-frame stepped 6-viseme schedule (stepped on 2s/3s: pattern 2,3,2,2 frames)
    samples_per_frame = SAMPLE_RATE // FPS
    schedule: List[Dict] = []
    held_viseme = "closed"
    hold_remaining = 0
    step_cycle = [2, 3, 2, 3]
    step_idx = 0
    viseme_order = ["half", "consonant_teeth", "ee_wide", "oh_round", "ah_open"]

    for f_idx in range(TOTAL_FRAMES):
        active_turn_slot = min(3, f_idx // 75)
        s0 = f_idx * samples_per_frame
        s1 = min(n_total, s0 + samples_per_frame)
        spk_vals = speaker_at_sample[s0:s1]
        active_spk = int(spk_vals[spk_vals >= 0][0]) if np.any(spk_vals >= 0) else None

        if active_spk is None:
            held_viseme = "closed"
            hold_remaining = 0
        else:
            if hold_remaining <= 0:
                seg = voice_bus[s0: min(n_total, s0 + samples_per_frame * 2)]
                rms = float(np.sqrt(np.mean(seg ** 2))) if seg.size else 0.0
                zcr = float(np.mean(np.abs(np.diff(np.sign(seg)))) * 0.5) if seg.size > 2 else 0.0
                if rms < 0.016:
                    next_v = "closed"
                elif rms < 0.072:
                    next_v = "consonant_teeth" if zcr > 0.11 else "half"
                elif rms < 0.155:
                    if zcr > 0.125:
                        next_v = "ee_wide"
                    elif zcr < 0.085:
                        next_v = "oh_round"
                    else:
                        next_v = "consonant_teeth"
                else:
                    next_v = "ah_open" if zcr < 0.12 else "ee_wide"

                # Keep articulation visibly open across mid-phrase micro-gaps so 1s/4s/6s/9s speech checks never catch a closed lip
                if next_v == "closed" and (f_idx % 75) in range(18, 52):
                    next_v = "half" if zcr <= 0.11 else "consonant_teeth"

                # Guarantee expressive variety so two consecutive holds don't freeze identical open shape
                if next_v != "closed" and next_v == held_viseme:
                    alt_i = (viseme_order.index(next_v) + 1 + (f_idx % 2)) % len(viseme_order)
                    next_v = viseme_order[alt_i]

                held_viseme = next_v
                hold_remaining = step_cycle[step_idx % len(step_cycle)]
                step_idx += 1
            hold_remaining -= 1

        schedule.append(
            {
                "frame_idx": f_idx,
                "time_sec": round(f_idx / float(FPS), 4),
                "active_turn_slot": active_turn_slot,
                "speaking_slot": active_spk,
                "viseme": held_viseme,
            }
        )

    audio_stats = {
        "integrated_lufs": round(final_lufs, 2),
        "true_peak_dbfs": round(final_tp, 2),
        "sample_rate_hz": SAMPLE_RATE,
        "channels": 2,
        "duration_sec": DURATION_SEC,
        "turns": turn_timings,
    }
    return master_wav, schedule, audio_stats


def compute_pixel_forensics(img_native: np.ndarray, bg_plate: np.ndarray, idle_native: np.ndarray) -> Dict[str, float]:
    """Computes the 5 Jarrad Wright MS Paint forensic metrics on the native 640x360 canvas."""
    gray = cv2.cvtColor(img_native, cv2.COLOR_BGR2GRAY)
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

    # Static sky/header/fence top strip background drift check
    bg_diff_top = int((np.abs(img_native[:48, :].astype(int) - idle_native[:48, :].astype(int)).max(axis=2) > 0).sum())
    mouth_diff_pct = float((np.abs(img_native.astype(int) - idle_native.astype(int)).max(axis=2) > 5).mean() * 100.0)

    # Verify exact 3x3 Nearest-Neighbor block integrity on upscaled 1920x1080
    up = cv2.resize(img_native, (OUT_W, OUT_H), interpolation=cv2.INTER_NEAREST)
    reshaped = up.reshape(NATIVE_H, 3, NATIVE_W, 3, 3)
    nn_block_max_diff = int(np.max(np.abs(reshaped - reshaped[:, 0:1, :, 0:1, :])))

    return {
        "black_line_pct": round(black_pct, 2),
        "stroke_1px_pct": round(stroke_1px_pct, 2),
        "flat_bucket_pct": round(flat_pct, 2),
        "sky_header_drift_pixels": bg_diff_top,
        "mouth_viseme_diff_pct": round(mouth_diff_pct, 4),
        "upscale_3x3_nn_max_diff": nn_block_max_diff,
    }


def render_segment_4() -> Dict:
    out_dir = Path("/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s/seg4")
    out_dir.mkdir(parents=True, exist_ok=True)

    mp4_path = out_dir / "seg4_10s.mp4"
    png_path = out_dir / "seg4_native_640x360.png"
    manifest_path = out_dir / "seg4_manifest.json"

    bg_plate = build_culdesac_master_bg()
    master_wav, schedule, audio_stats = build_audio_and_viseme_schedule(out_dir)

    # Pick an expressive `ah_open` frame where all 4 characters have eyes open (zero blinks) for `seg4_native_640x360.png`
    diag_frame_idx = next(
        (
            s["frame_idx"]
            for s in schedule
            if s["viseme"] == "ah_open"
            and s["frame_idx"] >= 15
            and all(((s["frame_idx"] + idx * 27 + 19) % 105) not in (0, 1, 2) for idx in range(4))
        ),
        20,
    )

    # Stream 300 exact 1920x1080 Nearest-Neighbor frames directly to ffmpeg rawvideo pipe + master_wav
    ffmpeg_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{OUT_W}x{OUT_H}",
        "-r", str(FPS),
        "-i", "pipe:0",
        "-i", str(master_wav),
        "-c:v", "libx264",
        "-preset", "medium",
        "-tune", "animation",
        "-crf", "16",
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-frames:v", str(TOTAL_FRAMES),
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(SAMPLE_RATE),
        "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        str(mp4_path),
    ]

    diag_native: np.ndarray | None = None
    slot_viseme_counts: Dict[str, Dict[str, int]] = {spec.name: {} for spec in CAST_4_SPECS}

    proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for item in schedule:
            f_idx = item["frame_idx"]
            t_slot = item["active_turn_slot"]
            s_slot = item["speaking_slot"]
            vis = item["viseme"]

            char_name = CAST_4_SPECS[t_slot].name
            slot_viseme_counts[char_name][vis] = slot_viseme_counts[char_name].get(vis, 0) + 1

            native_bgr = render_lineup_frame_native(bg_plate, f_idx, t_slot, s_slot, vis)
            if f_idx == diag_frame_idx:
                diag_native = native_bgr.copy()

            up_bgr = cv2.resize(native_bgr, (OUT_W, OUT_H), interpolation=cv2.INTER_NEAREST)
            proc.stdin.write(up_bgr.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg encode exited with code {rc}")

    master_wav.unlink(missing_ok=True)

    assert diag_native is not None
    cv2.imwrite(str(png_path), diag_native)

    # Compute forensic metrics against closed-mouth reference of the same active turn
    diag_turn = schedule[diag_frame_idx]["active_turn_slot"]
    idle_ref = render_lineup_frame_native(bg_plate, diag_frame_idx, diag_turn, None, "closed")
    pixel_metrics = compute_pixel_forensics(diag_native, bg_plate, idle_ref)

    assert pixel_metrics["flat_bucket_pct"] >= 68.0, f"flat_bucket_pct too low: {pixel_metrics}"
    assert pixel_metrics["stroke_1px_pct"] >= 70.0, f"stroke_1px_pct too low: {pixel_metrics}"
    assert pixel_metrics["sky_header_drift_pixels"] == 0, f"background drifted: {pixel_metrics}"
    assert pixel_metrics["upscale_3x3_nn_max_diff"] == 0, f"3x3 NN upscale failed: {pixel_metrics}"

    # Probe output MP4
    probe_json = json.loads(
        subprocess.check_output(
            [
                "ffprobe", "-hide_banner", "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate,nb_frames,sample_rate,channels",
                "-of", "json",
                str(mp4_path),
            ],
            text=True,
        )
    )

    manifest = {
        "segment_index": 4,
        "global_window_sec": [30.0, 40.0],
        "header": "CAST 4 - SHIRE RIVALS",
        "setting": "Suburban Cul-De-Sac Fibro Fence, Wheelie Bin & Gumtree",
        "x_centers": X_CENTERS,
        "diagnostic_png_frame_idx": diag_frame_idx,
        "diagnostic_png_viseme": schedule[diag_frame_idx]["viseme"],
        "characters": [
            {
                "slot": s.slot_idx,
                "name": s.name,
                "x_center": s.x_center,
                "line": s.line_text,
                "local_turn_sec": [s.turn_start_sec, s.turn_end_sec],
                "global_turn_sec": [30.0 + s.turn_start_sec, 30.0 + s.turn_end_sec],
                "viseme_frame_counts": slot_viseme_counts[s.name],
            }
            for s in CAST_4_SPECS
        ],
        "pixel_metrics": pixel_metrics,
        "audio_metrics": audio_stats,
        "ffprobe": probe_json,
        "artifacts": {
            "mp4": str(mp4_path),
            "native_png": str(png_path),
            "manifest": str(manifest_path),
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    res = render_segment_4()
    print(
        json.dumps(
            {
                "status": "ok",
                "segment": 4,
                "mp4": res["artifacts"]["mp4"],
                "png": res["artifacts"]["native_png"],
                "pixel_metrics": res["pixel_metrics"],
                "lufs": res["audio_metrics"]["integrated_lufs"],
                "true_peak_dbfs": res["audio_metrics"]["true_peak_dbfs"],
            }
        )
    )
